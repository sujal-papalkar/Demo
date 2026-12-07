"""HTTP API.

Identity: this service sits behind the main application / API gateway, which
authenticates the user and forwards identity headers together with a shared
gateway token. The chatbot never trusts identity sent without that token, and
never derives scope from the question text.

    X-Gateway-Token: <NL2SQL_GATEWAY_TOKEN>
    X-User-Id: 42
    X-User-Roles: doctor,pii_viewer
    X-Clinic-Ids: 3,7            (omit for unrestricted, only with role admin)
    X-Hospital-Ids: 1
"""
from __future__ import annotations

import hmac
import os
import re
import uuid
from contextlib import asynccontextmanager
from typing import Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

from ..config import get_settings
from ..factory import build_pipeline
from ..observability import setup_logging
from ..safety.policy import UserContext

state: dict = {}


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    setup_logging(settings)            # also when started as `uvicorn nl2sql.api.app:app`
    state["pipeline"] = build_pipeline(settings, execute=bool(settings.database.dsn))
    yield
    ex = state["pipeline"].executor
    if ex is not None and hasattr(ex, "pool"):
        ex.pool.close()


app = FastAPI(title="NL2SQL", version="1.0", lifespan=lifespan)

_cors = get_settings().api.cors_origins
if _cors:
    app.add_middleware(
        CORSMiddleware, allow_origins=_cors, allow_methods=["GET", "POST", "DELETE"],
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


def user_context(
    x_gateway_token: str = Header(...), x_user_id: str = Header(...),
    x_user_roles: str = Header(""), x_clinic_ids: str | None = Header(None),
    x_hospital_ids: str | None = Header(None),
) -> UserContext:
    expected = os.environ.get("NL2SQL_GATEWAY_TOKEN", "")
    if not expected or not hmac.compare_digest(expected, x_gateway_token):
        raise HTTPException(401, "unauthenticated")
    roles = frozenset(r.strip() for r in x_user_roles.split(",") if r.strip())
    clinics, hospitals = _ids(x_clinic_ids), _ids(x_hospital_ids)
    if clinics is None and hospitals is None and "admin" not in roles:
        clinics = ()     # fail closed: no scope given and not admin -> no tenant data
    return UserContext(user_id=x_user_id, roles=roles, clinic_ids=clinics, hospital_ids=hospitals)


class ChatRequest(BaseModel):
    question: str = Field(min_length=2, max_length=2000)
    session_id: str | None = None


@app.post("/v1/chat")
async def chat(req: ChatRequest, request: Request, response: Response,
               user: UserContext = Depends(user_context)):
    session = f"{user.user_id}:{req.session_id or uuid.uuid4().hex}"
    rid = request.headers.get("X-Request-Id", "")          # keep a gateway's id if it is well-formed
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", rid):     # (no log injection via crafted ids)
        rid = uuid.uuid4().hex[:16]
    resp = await run_in_threadpool(state["pipeline"].ask, req.question, user, session, rid)
    out = resp.to_dict()
    out["session_id"] = session.split(":", 1)[1]
    if not get_settings().api.expose_sql:
        out["sql"] = None
    response.headers["X-Request-Id"] = resp.request_id
    return out


class FeedbackRequest(BaseModel):
    request_id: str = Field(pattern=r"^[A-Za-z0-9._-]{1,64}$")
    rating: Literal["up", "down"]
    comment: str | None = Field(default=None, max_length=1000)


@app.post("/v1/feedback")
async def feedback(req: FeedbackRequest, user: UserContext = Depends(user_context)):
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
            "execution": p.executor is not None}


@app.delete("/v1/sessions/{session_id}")
async def reset(session_id: str, user: UserContext = Depends(user_context)):
    state["pipeline"].sessions.clear(f"{user.user_id}:{session_id}")
    return {"ok": True}


@app.get("/health")
async def health():
    p = state.get("pipeline")
    return {"ok": p is not None, "catalog_version": p.catalog.version if p else None,
            "tables": len(p.catalog) if p else 0, "execution": bool(p and p.executor)}
