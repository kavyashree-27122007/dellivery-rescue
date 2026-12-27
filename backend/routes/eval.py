"""Automated grading & replay evaluation hooks (gated by ENABLE_EVAL_HOOKS=true)."""

from __future__ import annotations

import os

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from backend.agent import RescueAgent
from backend.db import get_db
from backend.tms_client import TMSClientError, TMSRetryExhaustedError

router = APIRouter(prefix="/api/eval", tags=["eval"])


def _require_eval_hooks_enabled() -> None:
    if os.getenv("ENABLE_EVAL_HOOKS", "false").strip().lower() != "true":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Eval hooks are disabled (set ENABLE_EVAL_HOOKS=true to enable).",
        )


def _get_agent(request: Request) -> RescueAgent:
    agent = getattr(request.app.state, "rescue_agent", None)
    if agent is None:
        agent = RescueAgent()
        request.app.state.rescue_agent = agent
    return agent


class StartEvalConversationRequest(BaseModel):
    awb: str = Field(min_length=1)
    tms_api_key: str = Field(min_length=1)


class EvalMessageOut(BaseModel):
    text: str


class StartEvalConversationResponse(BaseModel):
    conversation_id: str
    messages: list[EvalMessageOut]


class PostEvalMessageRequest(BaseModel):
    text: str = Field(min_length=1)


class PostEvalMessageResponse(BaseModel):
    messages: list[EvalMessageOut]


@router.post(
    "/conversations",
    response_model=StartEvalConversationResponse,
    dependencies=[Depends(_require_eval_hooks_enabled)],
)
def start_eval_conversation(
    payload: StartEvalConversationRequest,
    request: Request,
    db: Session = Depends(get_db),
) -> StartEvalConversationResponse:
    """Start a rescue conversation using the caller's per-tenant `tms_api_key`."""
    agent = _get_agent(request)
    try:
        result = agent.start_conversation(
            db,
            awb=payload.awb.strip(),
            tms_api_key=payload.tms_api_key.strip(),
        )
    except TMSClientError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    except TMSRetryExhaustedError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc

    return StartEvalConversationResponse(
        conversation_id=result["conversation_id"],
        messages=[EvalMessageOut(text=m["text"]) for m in result["messages"]],
    )


@router.post(
    "/conversations/{conversation_id}/messages",
    response_model=PostEvalMessageResponse,
    dependencies=[Depends(_require_eval_hooks_enabled)],
)
def post_eval_message(
    conversation_id: str,
    payload: PostEvalMessageRequest,
    request: Request,
    db: Session = Depends(get_db),
) -> PostEvalMessageResponse:
    """Run one customer turn synchronously, including guardrails & TMS write-back."""
    agent = _get_agent(request)
    try:
        result = agent.handle_customer_message(
            db,
            conversation_id=conversation_id,
            text=payload.text,
        )
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc

    return PostEvalMessageResponse(
        messages=[EvalMessageOut(text=m["text"]) for m in result["messages"]],
    )
