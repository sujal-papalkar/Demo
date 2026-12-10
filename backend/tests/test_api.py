from fastapi.testclient import TestClient

from nl2sql.execution.executor import QueryResult
from nl2sql.llm.base import FakeLLM
from nl2sql.pipeline.orchestrator import NL2SQLPipeline


def test_api_auth_scope_and_chat(monkeypatch, settings, catalog, retriever):
    import nl2sql.api.app as api

    seen = []

    class Exec:
        def run(self, sql, max_rows):
            seen.append(sql)
            return QueryResult(["count"], [[7]], False, 1.0)

        def explain_cost(self, sql):
            return 1.0

    llm = FakeLLM({"select": lambda p: {"tables": ["public.patient_master"], "ambiguity": ""},
                   "generate": lambda p: {"status": "ok", "sql": "SELECT COUNT(*) FROM public.patient_master p",
                                          "explanation": "", "assumptions": [], "clarifying_question": "",
                                          "options": []}})
    monkeypatch.setattr(api, "build_pipeline",
                        lambda s, execute=True: NL2SQLPipeline(settings, catalog, retriever, llm, Exec()))
    monkeypatch.setenv("NL2SQL_GATEWAY_TOKEN", "secret-token")
    with TestClient(api.app) as client:
        assert client.get("/health").json()["tables"] == len(catalog)
        r = client.post("/v1/chat", json={"question": "how many patients?"},
                        headers={"X-Gateway-Token": "wrong", "X-User-Id": "1"})
        assert r.status_code == 401
        r = client.post("/v1/chat", json={"question": "how many patients?"},
                        headers={"X-Gateway-Token": "secret-token", "X-User-Id": "1", "X-Clinic-Ids": "4,5"})
        body = r.json()
        assert r.status_code == 200 and body["status"] == "ok" and body["rows"] == [[7]]
        assert "IN (4, 5)" in seen[-1]
        # no scope and not admin -> fails closed (no rows visible)
        client.post("/v1/chat", json={"question": "how many patients in total?"},
                    headers={"X-Gateway-Token": "secret-token", "X-User-Id": "2"})
        assert "FALSE" in seen[-1].upper()


def test_api_me_reports_scope(monkeypatch, settings, catalog, retriever):
    import nl2sql.api.app as api
    monkeypatch.setattr(api, "build_pipeline",
                        lambda s, execute=True: NL2SQLPipeline(s, catalog, retriever, FakeLLM({}), None))
    monkeypatch.setenv("NL2SQL_GATEWAY_TOKEN", "t")
    with TestClient(api.app) as client:
        me = client.get("/v1/me", headers={"X-Gateway-Token": "t", "X-User-Id": "9",
                                           "X-User-Roles": "doctor", "X-Clinic-Ids": "3"}).json()
        assert me == {"user_id": "9", "roles": ["doctor"], "clinic_ids": [3], "hospital_ids": None,
                      "can_see_pii": False, "can_use": True, "execution": False}
        me = client.get("/v1/me", headers={"X-Gateway-Token": "t", "X-User-Id": "9"}).json()
        assert me["clinic_ids"] == []          # no scope, not admin -> fails closed


def test_stream_sends_steps_then_the_table_then_the_same_answer_as_chat(monkeypatch, settings, catalog, retriever):
    import json
    import nl2sql.api.app as api

    class Exec:
        def run(self, sql, max_rows):
            return QueryResult(["city", "patients"], [["Pune", 9], ["Mumbai", 6]], False, 1.0)

        def explain_cost(self, sql):
            return 1.0

    llm = FakeLLM({"select": lambda p: {"tables": ["public.patient_master"], "ambiguity": ""},
                   "generate": lambda p: {"status": "ok", "sql": "SELECT p.id, COUNT(*) FROM public.patient_master p "
                                                                 "GROUP BY p.id",
                                          "explanation": "", "assumptions": [], "clarifying_question": "",
                                          "options": []},
                   "answer": lambda p: {"answer": "Pune has 9 and Mumbai 6."}})
    monkeypatch.setattr(api, "build_pipeline",
                        lambda s, execute=True: NL2SQLPipeline(settings, catalog, retriever, llm, Exec()))
    monkeypatch.setenv("NL2SQL_GATEWAY_TOKEN", "t")
    h = {"X-Gateway-Token": "t", "X-User-Id": "1", "X-User-Roles": "admin"}
    with TestClient(api.app) as client:
        assert client.post("/v1/chat/stream", json={"question": "patients per city"},
                           headers={**h, "X-Gateway-Token": "wrong"}).status_code == 401
        r = client.post("/v1/chat/stream", json={"question": "patients per city", "session_id": "s1"}, headers=h)
        assert r.status_code == 200 and r.headers["content-type"].startswith("application/x-ndjson")
        events = [json.loads(line) for line in r.text.splitlines() if line.strip()]
        kinds = [e["type"] for e in events]
        assert kinds[-1] == "done" and kinds.count("result") == 1
        steps = [e["step"] for e in events if e["type"] == "step"]
        assert steps[:2] == ["retrieve", "select"] and steps[-1] == "answer"
        result = next(e["data"] for e in events if e["type"] == "result")
        assert result["rows"] == [["Pune", 9], ["Mumbai", 6]] and result["answer"] == ""
        assert kinds.index("result") < len(kinds) - 2                  # the table comes before the summary
        done = events[-1]["data"]
        plain = client.post("/v1/chat", json={"question": "patients per city", "session_id": "s2"}, headers=h).json()
        skip = {"request_id", "timings_ms", "usage", "session_id", "cached", "attempts"}   # 2nd ask hits the cache
        assert {k: v for k, v in done.items() if k not in skip} == {k: v for k, v in plain.items() if k not in skip}
        assert done["answer"] == "Pune has 9 and Mumbai 6." and done["session_id"] == "s1"


def test_events_are_optional_and_a_broken_listener_does_not_break_the_answer(settings, catalog, retriever):
    from nl2sql.safety.policy import UserContext

    class Exec:
        def run(self, sql, max_rows):
            return QueryResult(["count"], [[7]], False, 1.0)

        def explain_cost(self, sql):
            return 1.0

    llm = FakeLLM({"select": lambda p: {"tables": ["public.patient_master"], "ambiguity": ""},
                   "generate": lambda p: {"status": "ok", "sql": "SELECT COUNT(*) FROM public.patient_master p",
                                          "explanation": "", "assumptions": [], "clarifying_question": "",
                                          "options": []}})
    pipe = NL2SQLPipeline(settings, catalog, retriever, llm, Exec())
    admin = UserContext("a", roles=frozenset({"admin"}))

    def broken(kind, data):
        raise RuntimeError("listener bug")

    assert pipe.ask("how many patients?", admin, "x", on_event=broken).rows == [[7]]
    assert pipe.ask("how many patients?", admin, "y").rows == [[7]]
