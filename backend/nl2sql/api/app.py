"""HTTP API.

Identity (auth.mode in config/settings.yaml). The chatbot never derives scope from the question text.

gateway (default): this service sits behind the main application / API gateway, which
authenticates the user and forwards identity headers together with a shared gateway token.
Identity sent without that token is never trusted.

    X-Gateway-Token: <NL2SQL_GATEWAY_TOKEN>
    X-User-Id: 42
    X-User-Roles: doctor,pii_viewer
    X-Clinic-Ids: 3,7            (omit for unrestricted, only with role admin)
    X-Hospital-Ids: 1

session: the user's own login with the main application is checked on each request (cached for
auth.cache_seconds): the request's cookie / Authorization header is forwarded to auth.session_url
(the main application's "who am I" endpoint, e.g. /auth/me) and the user it returns - id, roles,
hospital, clinics - is used. X-User-* headers are ignored in this mode.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import time
import uuid
from contextlib import asynccontextmanager
from typing import Any, Literal

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from ..config import get_settings
from ..factory import build_pipeline
from ..observability import setup_logging
from ..safety.policy import UserContext

state: dict = {}
log = logging.getLogger("nl2sql.api")


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    setup_logging(settings)            # also when started as `uvicorn nl2sql.api.app:app`
    if settings.auth.mode == "session" and not settings.auth.session_url:
        raise RuntimeError("auth.mode is 'session' but auth.session_url is not set")
    state["pipeline"] = build_pipeline(settings, execute=bool(settings.database.dsn))
    watch = None
    if settings.metadata.schema_check_s > 0 and state["pipeline"].executor is not None:
        watch = asyncio.create_task(_watch_schema(settings))
    yield
    if watch is not None:
        watch.cancel()
    ex = state["pipeline"].executor
    if ex is not None and hasattr(ex, "pool"):
        ex.pool.close()
    if state.get("http") is not None:
        await state.pop("http").aclose()
    _sessions.clear()


def _reload_pipeline(settings) -> None:
    """Switch to a pipeline built from the rebuilt catalog. The LLM client, database pool, chat
    history and SQL cache carry over (cache keys include the catalog version, so old SQL is not
    reused). Requests already running finish with the pipeline they started with."""
    old = state["pipeline"]
    new = build_pipeline(settings, llm=old.llm, executor=old.executor)
    new.sessions, new.cache = old.sessions, old.cache
    state["pipeline"] = new


async def _watch_schema(settings) -> None:
    """After a migration of the main app's database, rebuild the catalog and switch to it."""
    from ..catalog.store import refresh_catalog, schema_signature
    from ..catalog.watch import SchemaWatcher
    md = settings.metadata
    watcher = SchemaWatcher(
        known=state["pipeline"].catalog.schema_signature,
        signature=lambda: schema_signature(lambda q: state["pipeline"].executor.run(q, 10).rows,
                                           settings.database.schemas),
        rebuild=lambda: refresh_catalog(settings).schema_signature,
        reload=lambda: _reload_pipeline(settings),
        auto_rebuild=md.schema_auto_rebuild)
    await asyncio.sleep(min(30, md.schema_check_s))      # let startup finish first
    while True:
        try:
            await asyncio.to_thread(watcher.check_once)
        except Exception:                                # never let the watcher die
            log.exception("schema check failed")
        await asyncio.sleep(md.schema_check_s)


app = FastAPI(title="NL2SQL", version="1.0", lifespan=lifespan)

_cors = get_settings().api.cors_origins
if _cors:
    app.add_middleware(
        CORSMiddleware, allow_origins=_cors, allow_methods=["GET", "POST", "DELETE"],
        allow_credentials=get_settings().auth.mode == "session",     # the login cookie must be sent
        allow_headers=["Content-Type", "X-Gateway-Token", "X-User-Id", "X-User-Roles",
                       "X-Clinic-Ids", "X-Hospital-Ids"],
    )


def _ids(v: str | None) -> tuple[int, ...] | None:
    if v is None or v.strip() == "":
        return None
    try:
        return tuple(int(x) for x in v.split(",") if x.strip())
    except ValueError:
        raise HTTPException(400, "invalid id list")


def _scoped(user_id: str, roles: frozenset[str], clinics, hospitals) -> UserContext:
    if clinics is None and hospitals is None and "admin" not in roles:
        clinics = ()     # fail closed: no scope given and not admin -> no tenant data
    return UserContext(user_id=user_id, roles=roles, clinic_ids=clinics, hospital_ids=hospitals)


def _gateway_user(request: Request) -> UserContext:
    h = request.headers
    expected = os.environ.get("NL2SQL_GATEWAY_TOKEN", "")
    token, user_id = h.get("x-gateway-token"), h.get("x-user-id")
    if not expected or token is None or not hmac.compare_digest(expected.encode(), token.encode()):
        raise HTTPException(401, "unauthenticated")
    if not user_id:
        raise HTTPException(401, "unauthenticated")
    roles = frozenset(r.strip() for r in h.get("x-user-roles", "").split(",") if r.strip())
    return _scoped(user_id, roles, _ids(h.get("x-clinic-ids")), _ids(h.get("x-hospital-ids")))


# ------------------------------------------------------------------ session mode
_sessions: dict[str, tuple[float, UserContext]] = {}      # credential hash -> (expiry, user)
_MAX_SESSIONS = 5000


def session_user_from_profile(body: Any, role_map: dict[str, list[str]]) -> UserContext:
    """Map the main application's user profile ({"user": {...}} or the user object itself) to a
    UserContext: id, roles (through auth.role_map; an unmapped role gives none), the hospital and
    the assigned clinics. A user mapped to the chatbot role "admin" sees every hospital and clinic.
    Raises ValueError when the profile has no user id."""
    u = body.get("user", body) if isinstance(body, dict) else None
    if not isinstance(u, dict) or u.get("id") in (None, ""):
        raise ValueError("profile without a user id")
    if u.get("is_active") is False:
        raise ValueError("inactive user")
    raw = u.get("roles") or ([u["role"]] if u.get("role") else [])
    roles: set[str] = set()
    for r in raw:
        r = str(r).strip()
        if r:
            roles.update(role_map.get(r, role_map.get(r.upper(), [])))
    hospital = u.get("hospital") if isinstance(u.get("hospital"), dict) else None
    clinic_list = u.get("clinics") or (hospital or {}).get("clinics") or []
    clinics = tuple(sorted({int(c["id"]) for c in clinic_list if isinstance(c, dict) and c.get("id") is not None}))
    hospitals = (int(hospital["id"]),) if hospital and hospital.get("id") is not None else None
    if "admin" in roles:
        clinics, hospitals = (), None                  # all access (still read-only: SELECT only)
    return _scoped(str(u["id"]), frozenset(roles), clinics or None, hospitals)


async def _session_user(request: Request) -> UserContext:
    cfg = get_settings().auth
    fwd = {k: request.headers[k] for k in (h.lower() for h in cfg.forward_headers) if k in request.headers}
    if not fwd:
        raise HTTPException(401, "unauthenticated")
    key = hashlib.sha256(repr(sorted(fwd.items())).encode()).hexdigest()
    now = time.monotonic()
    hit = _sessions.get(key)
    if hit and hit[0] > now:
        return hit[1]
    client = state.get("http")
    if client is None:
        client = state["http"] = httpx.AsyncClient(timeout=cfg.timeout_s, follow_redirects=False)
    try:
        r = await client.get(cfg.session_url, headers={**fwd, "Accept": "application/json"})
    except httpx.HTTPError as e:
        log.warning("login check failed: %s", type(e).__name__)
        raise HTTPException(503, "login service unavailable")
    if r.status_code in (401, 403):
        _sessions.pop(key, None)
        raise HTTPException(401, "unauthenticated")
    if r.status_code != 200:
        log.warning("login check returned HTTP %s", r.status_code)
        raise HTTPException(503, "login service unavailable")
    try:
        user = session_user_from_profile(r.json(), cfg.role_map)
    except ValueError:
        raise HTTPException(401, "unauthenticated")
    if cfg.cache_seconds > 0:
        if len(_sessions) >= _MAX_SESSIONS:          # drop expired entries, then the oldest
            for k in [k for k, (exp, _) in _sessions.items() if exp <= now] or list(_sessions)[:_MAX_SESSIONS // 10]:
                _sessions.pop(k, None)
        _sessions[key] = (now + cfg.cache_seconds, user)
    return user


async def user_context(request: Request) -> UserContext:
    if get_settings().auth.mode == "session":
        return await _session_user(request)
    return _gateway_user(request)


async def allowed_user(user: UserContext = Depends(user_context)) -> UserContext:
    """A signed-in user whose roles may use the chatbot (auth.allowed_roles; empty = everyone)."""
    allowed = set(get_settings().auth.allowed_roles)
    if allowed and not (user.roles & allowed):
        raise HTTPException(403, "your role cannot use the chatbot")
    return user


class ChatRequest(BaseModel):
    question: str = Field(min_length=2, max_length=2000)
    session_id: str | None = None


def _session_and_rid(req: ChatRequest, request: Request, user: UserContext) -> tuple[str, str]:
    session = f"{user.user_id}:{req.session_id or uuid.uuid4().hex}"
    rid = request.headers.get("X-Request-Id", "")          # keep a gateway's id if it is well-formed
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", rid):     # (no log injection via crafted ids)
        rid = uuid.uuid4().hex[:16]
    return session, rid


def _public(out: dict, session: str) -> dict:
    """What a client may see of a response (the same for /v1/chat and /v1/chat/stream)."""
    out["session_id"] = session.split(":", 1)[1]
    if not get_settings().api.expose_sql:
        out["sql"] = None
    return out


@app.post("/v1/chat")
async def chat(req: ChatRequest, request: Request, response: Response,
               user: UserContext = Depends(allowed_user)):
    session, rid = _session_and_rid(req, request, user)
    resp = await run_in_threadpool(state["pipeline"].ask, req.question, user, session, rid)
    out = _public(resp.to_dict(), session)
    response.headers["X-Request-Id"] = resp.request_id
    return out


@app.post("/v1/chat/stream")
async def chat_stream(req: ChatRequest, request: Request, user: UserContext = Depends(allowed_user)):
    """The same answer as /v1/chat, sent as it is produced (one JSON object per line):
    {"type": "step", "step": <stage>} as each stage starts; {"type": "result", "data": {...}} with the
    table before the written summary (answer is still empty); {"type": "done", "data": {...}} with the
    full response, identical to /v1/chat; or {"type": "error", "message": ...}."""
    session, rid = _session_and_rid(req, request, user)
    loop = asyncio.get_running_loop()
    queue: asyncio.Queue = asyncio.Queue()
    put = lambda item: loop.call_soon_threadsafe(queue.put_nowait, item)

    def on_event(kind: str, data: Any) -> None:            # runs in the pipeline's thread
        if kind == "step":
            put({"type": "step", "step": data})
        elif kind == "result":                             # copy now: the response is still changing
            put({"type": "result", "data": _public(data.to_dict(), session)})

    async def run() -> None:
        try:
            resp = await run_in_threadpool(state["pipeline"].ask, req.question, user, session, rid, on_event)
            put({"type": "done", "data": _public(resp.to_dict(), session)})
        except Exception:                                  # ask() handles its own errors; this is a guard
            log.exception("rid=%s stream failure", rid)
            put({"type": "error", "message": "Something went wrong while answering this question."})

    task = asyncio.create_task(run())

    async def lines():
        try:
            while True:
                item = await queue.get()
                yield json.dumps(item, default=str) + "\n"
                if item["type"] in ("done", "error"):
                    break
        finally:
            if not task.done():                            # client left: the answer still finishes and is logged
                task.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)

    return StreamingResponse(lines(), media_type="application/x-ndjson",
                             headers={"X-Request-Id": rid, "Cache-Control": "no-cache",
                                      "X-Accel-Buffering": "no"})


class FeedbackRequest(BaseModel):
    request_id: str = Field(pattern=r"^[A-Za-z0-9._-]{1,64}$")
    rating: Literal["up", "down"]
    comment: str | None = Field(default=None, max_length=1000)


@app.post("/v1/feedback")
async def feedback(req: FeedbackRequest, user: UserContext = Depends(allowed_user)):
    """Thumbs up/down on an answer. Stored with the caller's id; reviewers only use feedback whose
    user matches the user who asked (logs/usage-*.jsonl), see `python -m nl2sql examples review`."""
    settings = get_settings()
    tracker = getattr(state["pipeline"], "tracker", None)
    if not settings.feedback.enabled or tracker is None:
        raise HTTPException(404, "feedback is disabled")
    comment = (req.comment or "")[: settings.feedback.max_comment_chars]
    try:
        await run_in_threadpool(tracker.record_feedback, request_id=req.request_id, user_id=user.user_id,
                                rating=req.rating, comment=comment)
    except OSError:
        raise HTTPException(500, "feedback could not be stored")
    return {"ok": True}


@app.get("/v1/me")
async def me(user: UserContext = Depends(user_context)):
    """Who the API thinks the caller is, and which data they can see (for the UI header)."""
    p = state["pipeline"]
    return {"user_id": user.user_id, "roles": sorted(user.roles),
            "clinic_ids": list(user.clinic_ids) if user.clinic_ids is not None else None,
            "hospital_ids": list(user.hospital_ids) if user.hospital_ids is not None else None,
            "can_see_pii": user.can_see_pii(get_settings().security.allow_pii_roles),
            "can_use": not get_settings().auth.allowed_roles or bool(user.roles & set(get_settings().auth.allowed_roles)),
            "execution": p.executor is not None}


@app.delete("/v1/sessions/{session_id}")
async def reset(session_id: str, user: UserContext = Depends(allowed_user)):
    state["pipeline"].sessions.clear(f"{user.user_id}:{session_id}")
    return {"ok": True}


@app.get("/health")
async def health():
    p = state.get("pipeline")
    return {"ok": p is not None, "catalog_version": p.catalog.version if p else None,
            "tables": len(p.catalog) if p else 0, "execution": bool(p and p.executor)}
