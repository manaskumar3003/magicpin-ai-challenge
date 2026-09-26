"""FastAPI app exposing the five judge-facing endpoints."""

from __future__ import annotations

import os
import time
from datetime import datetime, timezone

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from . import __version__, reply as reply_mod
from .planner import plan
from .schemas import ContextPush, ReplyRequest, TickRequest
from .store import SCOPES, Store

app = FastAPI(title="Vera Message Engine", version=__version__)
store = Store()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


@app.exception_handler(RequestValidationError)
async def malformed(_: Request, exc: RequestValidationError) -> JSONResponse:
    """The harness scores malformed input as 400, not 422."""
    return JSONResponse(status_code=400, content={
        "accepted": False, "reason": "malformed_request", "details": str(exc.errors()[:3])})


@app.get("/v1/healthz")
async def healthz() -> dict:
    return {
        "status": "ok",
        "uptime_seconds": int(time.time() - store.started_at),
        "contexts_loaded": store.counts(),
    }


@app.get("/v1/metadata")
async def metadata() -> dict:
    return {
        "team_name": os.getenv("VERA_TEAM_NAME", "Vera"),
        "team_members": [m for m in os.getenv("VERA_TEAM_MEMBERS", "").split(",") if m],
        "model": os.getenv("VERA_LLM_MODEL", "deterministic-composer"),
        "approach": ("deterministic grounded composer per trigger kind, guardrail fence on every "
                     "body, optional LLM polish that must clear the same fence"),
        "contact_email": os.getenv("VERA_CONTACT_EMAIL", ""),
        "version": __version__,
        "submitted_at": os.getenv("VERA_SUBMITTED_AT", _now()),
    }


@app.post("/v1/context")
async def push_context(body: ContextPush) -> JSONResponse:
    if body.scope not in SCOPES:
        return JSONResponse(status_code=400, content={
            "accepted": False, "reason": "invalid_scope", "details": f"unknown scope {body.scope!r}"})

    accepted, current = store.put_context(body.scope, body.context_id, body.version, body.payload)
    if not accepted:
        return JSONResponse(status_code=409, content={
            "accepted": False, "reason": "stale_version", "current_version": current})

    return JSONResponse(status_code=200, content={
        "accepted": True,
        "ack_id": f"ack_{body.context_id}_v{body.version}",
        "stored_at": _now(),
    })


@app.post("/v1/tick")
async def tick(body: TickRequest) -> dict:
    return {"actions": plan(store, body.now, body.available_triggers)}


@app.post("/v1/reply")
async def reply(body: ReplyRequest) -> dict:
    return reply_mod.respond(store, body.conversation_id, body.message,
                             merchant_id=body.merchant_id, turn_number=body.turn_number,
                             from_role=body.from_role)


@app.post("/v1/teardown")
async def teardown() -> dict:
    store.reset()
    return {"status": "ok", "wiped": True}
