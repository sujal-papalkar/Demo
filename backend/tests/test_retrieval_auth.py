"""Parallel search, the rerank stage and the session login mode."""
import httpx
import pytest
from fastapi.testclient import TestClient

from nl2sql.llm.base import FakeLLM
from nl2sql.pipeline.orchestrator import NL2SQLPipeline
from nl2sql.retrieval.embeddings import TableReranker
from nl2sql.retrieval.retriever import Candidate, SchemaRetriever

Q = "how many patients had a visit with high blood pressure"


def _order(cands):
    return [(c.fqn, round(c.score, 9)) for c in cands]


def test_parallel_and_sequential_search_agree(settings, catalog, retriever):
    seq_cfg = settings.retrieval.model_copy(update={"parallel_search": False})
    par_cfg = settings.retrieval.model_copy(update={"parallel_search": True})
    seq = SchemaRetriever(catalog, seq_cfg, retriever.glossary, concepts=retriever.concepts)
    par = SchemaRetriever(catalog, par_cfg, retriever.glossary, concepts=retriever.concepts)
    a, b = seq.candidates(Q), par.candidates(Q)
    assert _order(a[0]) == _order(b[0]) and a[1] == b[1]


class _Broken:
    def embed(self, texts):
        raise RuntimeError("embedding API down")


@pytest.mark.parametrize("parallel", [True, False])
def test_failed_embedding_search_is_skipped(settings, catalog, retriever, parallel):
    from nl2sql.retrieval.embeddings import SemanticValueIndex
    idx = SemanticValueIndex.__new__(SemanticValueIndex)          # vectors present, question embed fails
    idx.embedder, idx.min_similarity, idx.relative = _Broken(), 0.47, 0.8
    idx.labels, idx.vectors = [("public.x", "name", "y")], [[1.0, 0.0]]
    cfg = settings.retrieval.model_copy(update={"parallel_search": parallel})
    r = SchemaRetriever(catalog, cfg, retriever.glossary, semantic_values=idx)
    cands, hits, _ = r.candidates(Q)
    assert cands and not [h for h in hits if h.source == "semantic"]


class _CardEmbedder:
    """The question and the card of `target` point one way; every other card is orthogonal."""
    def __init__(self, target):
        self.target = target

    def embed(self, texts):
        return [[1.0, 0.0] if (self.target in t or t.startswith("Q:")) else [0.0, 1.0] for t in texts]


def test_rerank_lifts_the_closest_table_but_keeps_fusion_order_otherwise():
    cands = [Candidate(f"s.t{i}", 1.0 / (61 + i)) for i in range(10)]
    rr = TableReranker(_CardEmbedder("s.t6"), {c.fqn: f"{c.fqn} card" for c in cands}, weight=0.3)
    out = rr.rerank([Candidate(c.fqn, c.score) for c in cands], rr.question_vector("Q: something"))
    names = [c.fqn for c in out]
    assert names.index("s.t6") < 6                                  # moved up by meaning
    rest = [n for n in names if n != "s.t6"]
    assert rest == [f"s.t{i}" for i in range(10) if i != 6]          # the others keep their order
    assert any(e.startswith("rerank#") for e in out[0].evidence)
    same = TableReranker(_CardEmbedder("s.t6"), {c.fqn: c.fqn for c in cands}, weight=0.3)
    assert [c.fqn for c in same.rerank(list(cands), None)] == [c.fqn for c in cands]   # no vector: unchanged


def test_retriever_uses_reranker(settings, catalog, retriever):
    base = retriever.candidates(Q)[0]
    target = base[min(12, len(base) - 1)].fqn
    cards = {t.fqn: f"{t.fqn} card" for t in catalog}
    rr = TableReranker(_CardEmbedder(target), cards, weight=0.5)
    rr.question_vector = lambda text: [1.0, 0.0]
    cfg = settings.retrieval.model_copy(update={"rerank": True})
    r = SchemaRetriever(catalog, cfg, retriever.glossary, concepts=retriever.concepts, reranker=rr)
    out = [c.fqn for c in r.candidates(Q)[0]]
    assert len(out) == len(base) and out.index(target) < [c.fqn for c in base].index(target)


# ------------------------------------------------------------------ session login
def test_profile_mapping():
    from nl2sql.api.app import session_user_from_profile
    m = {"SUPER_ADMIN": ["admin", "pii_viewer"], "DOCTOR": ["doctor", "pii_viewer"]}
    u = session_user_from_profile({"user": {"id": 7, "roles": ["DOCTOR"], "is_active": True,
                                            "hospital": {"id": 2, "clinics": [{"id": 5}, {"id": 3}]}}}, m)
    assert (u.user_id, u.roles, u.clinic_ids, u.hospital_ids) == ("7", frozenset({"doctor", "pii_viewer"}), (3, 5), (2,))
    u = session_user_from_profile({"id": 1, "roles": ["NURSE"]}, m)          # unmapped role, no scope
    assert u.roles == frozenset() and u.clinic_ids == ()                      # fails closed
    u = session_user_from_profile({"id": 1, "roles": ["admin"]}, {})          # never passes through
    assert u.roles == frozenset() and u.clinic_ids == ()
    u = session_user_from_profile({"user": {"id": 1, "roles": ["SUPER_ADMIN"]}}, m)
    assert u.clinic_ids is None and u.hospital_ids is None                    # admin: unrestricted
    for bad in ({"user": {"roles": ["DOCTOR"]}}, {"user": {"id": 3, "is_active": False}}, [1, 2]):
        with pytest.raises(ValueError):
            session_user_from_profile(bad, m)


def test_session_mode_checks_the_main_app_login(monkeypatch, catalog, retriever):
    import nl2sql.api.app as api
    auth = api.get_settings().auth
    monkeypatch.setattr(auth, "mode", "session")
    monkeypatch.setattr(auth, "session_url", "https://main.example/auth/me")
    monkeypatch.setattr(auth, "role_map", {"DOCTOR": ["doctor"]})
    monkeypatch.setattr(api, "build_pipeline",
                        lambda s, execute=True: NL2SQLPipeline(s, catalog, retriever, FakeLLM({}), None))
    calls = []

    def handler(req: httpx.Request):
        calls.append(req)
        if req.headers.get("cookie") != "sid=good":
            return httpx.Response(401, json={"message": "expired"})
        return httpx.Response(200, json={"user": {"id": 42, "roles": ["DOCTOR"], "clinics": [{"id": 9}]}})

    with TestClient(api.app) as client:
        api.state["http"] = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        assert client.get("/v1/me").status_code == 401                         # no login at all
        forged = client.get("/v1/me", headers={"X-User-Id": "1", "X-User-Roles": "admin"})
        assert forged.status_code == 401                                        # headers ignored here
        for _ in range(2):
            me = client.get("/v1/me", headers={"Cookie": "sid=good"}).json()
            assert (me["user_id"], me["roles"], me["clinic_ids"]) == ("42", ["doctor"], [9])
        assert sum(1 for c in calls if c.headers.get("cookie") == "sid=good") == 1   # second one cached
        assert calls[-1].url == "https://main.example/auth/me"
        assert client.get("/v1/me", headers={"Cookie": "sid=old"}).status_code == 401


def test_main_app_me_response_with_the_configured_role_map(monkeypatch, catalog, retriever):
    """The shape Rasayu_BE GET /api/v1/auth/me returns, with config/settings.yaml's role_map and
    allowed_roles: only the main app's SUPER_ADMIN may use the chatbot, and it sees every clinic."""
    import nl2sql.api.app as api
    from nl2sql.config import load_settings
    s = load_settings()
    assert s.auth.role_map == {"SUPER_ADMIN": ["admin", "pii_viewer"]} and s.auth.allowed_roles == ["admin"]
    assert s.auth.session_url.endswith("/api/v1/auth/me")

    def me(role):
        return {"message": "User profile retrieved successfully", "session_id": "x", "roles": [role],
                "permissions": [], "user": {"id": 15, "username": "u", "name": "Test User", "is_active": True,
                                            "roles": [role], "permissions": [],
                                            "hospital": {"id": 1, "hospital_name": "H",
                                                         "clinics": [{"id": 2, "hospital_id": 1}, {"id": 1, "hospital_id": 1}]}}}
    admin = api.session_user_from_profile(me("SUPER_ADMIN"), s.auth.role_map)
    assert admin.clinic_ids is None and admin.hospital_ids is None          # every clinic
    assert admin.can_see_pii(s.security.allow_pii_roles)
    doc = api.session_user_from_profile(me("JR_PHYSICIAN"), s.auth.role_map)
    assert doc.roles == frozenset() and doc.clinic_ids == (1, 2)

    auth = api.get_settings().auth
    monkeypatch.setattr(auth, "mode", "session")
    monkeypatch.setattr(auth, "session_url", "https://main.example/api/v1/auth/me")
    monkeypatch.setattr(auth, "role_map", s.auth.role_map)
    monkeypatch.setattr(auth, "allowed_roles", s.auth.allowed_roles)
    monkeypatch.setattr(api, "build_pipeline",
                        lambda s, execute=True: NL2SQLPipeline(s, catalog, retriever, FakeLLM({}), None))
    roles = {"sid=super": "SUPER_ADMIN", "sid=doc": "JR_PHYSICIAN", "sid=admin": "ADMIN"}
    handler = lambda req: httpx.Response(200, json=me(roles[req.headers["cookie"]]))
    with TestClient(api.app) as client:
        api.state["http"] = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        for cookie, status in (("sid=doc", 403), ("sid=admin", 403)):
            r = client.post("/v1/chat", json={"question": "patients per clinic"}, headers={"Cookie": cookie})
            assert r.status_code == status                                  # other roles: refused
            assert client.get("/v1/me", headers={"Cookie": cookie}).json()["can_use"] is False
        me_admin = client.get("/v1/me", headers={"Cookie": "sid=super"}).json()
        assert me_admin["can_use"] is True and me_admin["clinic_ids"] is None


def test_the_super_admin_can_read_anything_but_never_write(catalog):
    from nl2sql.config import load_settings
    from nl2sql.safety.policy import UserContext
    from nl2sql.safety.validator import SQLValidator, ValidationError
    s = load_settings()
    v = SQLValidator(catalog, s.security, s.database.schemas, s.database.default_search_path)
    sa = UserContext("2", roles=frozenset(s.auth.role_map["SUPER_ADMIN"]), clinic_ids=None, hospital_ids=None)
    writes = ["INSERT INTO public.patient_master (id) VALUES (1)", "UPDATE public.patient_master SET gender = 'x'",
              "DELETE FROM public.patient_master", "TRUNCATE public.patient_master", "DROP TABLE public.patient_master",
              "CREATE TABLE public.x (id int)", "ALTER TABLE public.patient_master ADD COLUMN x int",
              "WITH d AS (DELETE FROM public.patient_master RETURNING id) SELECT * FROM d",
              "SELECT * FROM public.patient_master FOR UPDATE", "GRANT ALL ON public.patient_master TO public",
              "SELECT set_config('default_transaction_read_only', 'off', false)",
              "COPY public.patient_master TO '/tmp/x'", "SELECT 1; DELETE FROM public.patient_master"]
    for sql in writes:
        with pytest.raises(ValidationError):
            v.validate(sql, sa)
    assert v.validate("SELECT COUNT(*) FROM public.patient_master p", sa).sql
