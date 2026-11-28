"""REST: start a run, read a run."""

from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException, Request
from pydantic import ValidationError

from app import db
from app.auth import current_user
from app.intake.intake import parse_request
from app.models import MealSpec, NLRunRequest

router = APIRouter(prefix="/api/runs")


@router.post("")
async def create_run(request: Request, body: dict[str, Any] = Body(...), user: str = Depends(current_user)) -> dict:
    """Body is a MealSpec, or {"text": "...", "store_id"?, "store_name"?} to describe it in words (one LLM call)."""
    state = request.app.state
    try:
        if "text" in body:
            spec = await parse_request(NLRunRequest.model_validate(body).text, state.deps.make_llm())
            if body.get("store_id"):       # the store is picked on the form, not described in words
                spec = spec.model_copy(update={"store_id": str(body["store_id"]),
                                               "store_name": str(body.get("store_name") or "")})
        else:
            spec = MealSpec.model_validate(body)
    except ValidationError as e:
        raise HTTPException(422, detail=e.errors(include_url=False, include_context=False)) from e
    spec = spec.model_copy(update={"user_id": user})     # who the run is for comes from the sign-in, never the body
    run_id = await db.create_run(spec.user_id, spec.model_dump())
    state.runner.start(run_id, spec)
    return {"run_id": run_id, "status": "running", "ws_url": f"/api/runs/{run_id}/events"}


@router.get("/{run_id}")
async def get_run(request: Request, run_id: str, user: str = Depends(current_user)) -> dict:
    run = await db.get_run(run_id)
    if run is None or run["user_id"] != user:        # someone else's run looks the same as no run
        raise HTTPException(404, "run not found")
    run["open_hitl_event"] = await db.get_open_hitl_event(run_id)
    run["last_seq"] = request.app.state.registry.get(run_id).bus.seq
    run["llm_usage"] = await db.llm_usage(run_id)
    return run
