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
                      "can_see_pii": False, "execution": False}
        me = client.get("/v1/me", headers={"X-Gateway-Token": "t", "X-User-Id": "9"}).json()
        assert me["clinic_ids"] == []          # no scope, not admin -> fails closed
