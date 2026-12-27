"""Ops Console (M5), Brand Config (G2), Simulator, and TMS Sync API routes."""

from __future__ import annotations

import os
import statistics
from datetime import datetime, timezone
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from backend.agent import RescueAgent
from backend.db import get_db
from backend.models import (
    BrandConfig,
    Conversation,
    ConversationState,
    Message,
    MessageRole,
    TimelineEvent,
)
from backend.safety import PIIVault
from backend.seed import DEFAULT_SUPPORTED_LANGUAGES
from backend.session_keys import load_session_key, store_session_key
from backend.tms_client import (
    TMSClient,
    TMSClientError,
    TMSRetryExhaustedError,
    hash_api_key,
)

router = APIRouter(prefix="/api/ops", tags=["ops"])

# Midpoint of ₹150–₹200 two-way RTO freight cost from client brief.
RTO_SAVINGS_PER_RESCUE_INR = 175


def _get_agent(request: Request) -> RescueAgent:
    agent = getattr(request.app.state, "rescue_agent", None)
    if agent is None:
        agent = RescueAgent()
        request.app.state.rescue_agent = agent
    return agent


def _iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.isoformat()


def _serialize_brand(b: BrandConfig) -> dict[str, Any]:
    rules = dict(b.extra_rules or {})
    supported_languages = rules.get("supported_languages") or list(DEFAULT_SUPPORTED_LANGUAGES)
    return {
        "id": b.id,
        "brand_name": b.brand_name,
        "tone": b.tone,
        "default_language": b.default_language,
        "supported_languages": supported_languages,
        "allowed_actions": {
            "switch_to_prepaid": b.allow_prepaid_switch,
            "update_address": b.allow_address_update,
            "reschedule": True,
            "rto": True,
        },
        "allow_prepaid_switch": b.allow_prepaid_switch,
        "allow_address_update": b.allow_address_update,
        "allow_reattempt_days": b.allow_reattempt_days,
        "allow_sunday_delivery": b.allow_sunday_delivery,
        "max_reminders": b.max_reminders,
        "blocked_promises": b.blocked_promises_json,
        "ops_contact_info": b.ops_contact_info,
        "active": b.active,
        "updated_at": _iso(b.updated_at),
    }


def _unmask_proposal(proposal: dict[str, Any] | None, vault_data: dict[str, str] | None) -> dict[str, Any] | None:
    if not proposal:
        return None
    out = dict(proposal)
    if "line1_masked" in out:
        vault = PIIVault.from_dict(vault_data)
        out["line1"] = vault.unmask(str(out["line1_masked"]))
    return out


# ---------------------------------------------------------------------------
# Request schemas
# ---------------------------------------------------------------------------


class TakeoverRequest(BaseModel):
    control_mode: Literal["AI", "HUMAN"] | None = None
    agent_name: str | None = "Ops Agent"


class ManualWriteAction(BaseModel):
    type: Literal["reattempt", "address_update", "prepaid", "rto"]
    date: str | None = None
    slot: Literal["morning", "afternoon", "evening"] | None = None
    line1: str | None = None
    landmark: str | None = None
    city: str | None = None
    pincode: str | None = None
    reason: str | None = "customer_refused"


class AgentReplyRequest(BaseModel):
    text: str = Field(min_length=1)
    agent_name: str | None = "Ops Agent"
    action: ManualWriteAction | None = None


class BrandUpdateRequest(BaseModel):
    tone: str | None = None
    default_language: str | None = None
    supported_languages: list[str] | None = None
    allow_prepaid_switch: bool | None = None
    allow_address_update: bool | None = None
    allow_reattempt_days: int | None = Field(default=None, ge=0, le=7)
    allow_sunday_delivery: bool | None = None
    max_reminders: int | None = Field(default=None, ge=0, le=5)
    blocked_promises: list[str] | None = None
    ops_contact_info: str | None = None
    active: bool | None = None


class SyncNDRRequest(BaseModel):
    tms_api_key: str | None = None
    max_pages: int = Field(default=1, ge=1, le=40)
    per_page: int = Field(default=50, ge=1, le=100)


class StartSimConversationRequest(BaseModel):
    awb: str = Field(min_length=1)
    tms_api_key: str | None = None


class PostSimMessageRequest(BaseModel):
    text: str = Field(min_length=1)


# ---------------------------------------------------------------------------
# Shipments & conversations
# ---------------------------------------------------------------------------


@router.get("/shipments")
def list_shipments(
    status_filter: str | None = Query(default=None, alias="status"),
    failure_reason: str | None = Query(default=None),
    language: str | None = Query(default=None),
    control_mode: str | None = Query(default=None),
    search: str | None = Query(default=None),
    limit: int = Query(default=200, ge=1, le=500),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """List NDR rescue conversations with optional filtering and AWB search."""
    stmt = select(Conversation)
    if status_filter:
        stmt = stmt.where(Conversation.state == status_filter.upper())
    if failure_reason:
        stmt = stmt.where(Conversation.reason_code == failure_reason.upper())
    if language:
        stmt = stmt.where(Conversation.language == language.lower())
    if control_mode:
        stmt = stmt.where(Conversation.control_mode == control_mode.upper())
    if search:
        term = f"%{search.strip()}%"
        stmt = stmt.where(Conversation.awb.ilike(term) | Conversation.brand_name.ilike(term))

    convs = db.execute(stmt.order_by(Conversation.updated_at.desc()).limit(limit)).scalars().all()

    items: list[dict[str, Any]] = []
    for c in convs:
        msg_count = db.execute(select(func.count(Message.id)).where(Message.conversation_id == c.id)).scalar_one()
        last_msg = db.execute(
            select(Message.content_display)
            .where(Message.conversation_id == c.id)
            .order_by(Message.id.desc())
            .limit(1)
        ).scalar_one_or_none()
        items.append(
            {
                "conversation_id": c.id,
                "awb": c.awb,
                "ndr_id": c.ndr_id,
                "brand_name": c.brand_name,
                "reason_code": c.reason_code,
                "courier_remark": c.courier_remark,
                "language": c.language,
                "script": c.script,
                "state": c.state,
                "control_mode": c.control_mode,
                "human_takeover": c.human_takeover,
                "opted_out": c.opted_out,
                "reminder_sent": c.reminder_sent,
                "resolved_action": c.resolved_action,
                "tms_write_status": c.tms_write_status,
                "payment_mode": c.payment_mode,
                "cod_amount": c.cod_amount,
                "city": c.city,
                "pincode": c.pincode,
                "estimated_cost_inr": round(c.estimated_cost_inr or 0.0, 4),
                "message_count": int(msg_count),
                "last_message": last_msg,
                "created_at": _iso(c.created_at),
                "updated_at": _iso(c.updated_at),
                "resolved_at": _iso(c.resolved_at),
            }
        )

    return {"items": items, "total": len(items)}


@router.get("/shipments/{conversation_id}")
def get_shipment_detail(conversation_id: str, db: Session = Depends(get_db)) -> dict[str, Any]:
    """Return shipment summary, full unmasked transcript, and chronological timeline."""
    conv = db.get(Conversation, conversation_id)
    if conv is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Conversation not found")

    msgs = (
        db.execute(select(Message).where(Message.conversation_id == conv.id).order_by(Message.id))
        .scalars()
        .all()
    )
    events = (
        db.execute(select(TimelineEvent).where(TimelineEvent.conversation_id == conv.id).order_by(TimelineEvent.id))
        .scalars()
        .all()
    )

    return {
        "conversation_id": conv.id,
        "awb": conv.awb,
        "ndr_id": conv.ndr_id,
        "brand_name": conv.brand_name,
        "reason_code": conv.reason_code,
        "courier_remark": conv.courier_remark,
        "attempt_no": conv.attempt_no,
        "attempted_at": _iso(conv.attempted_at),
        "payment_mode": conv.payment_mode,
        "cod_amount": conv.cod_amount,
        "language": conv.language,
        "script": conv.script,
        "state": conv.state,
        "control_mode": conv.control_mode,
        "human_takeover": conv.human_takeover,
        "human_agent_name": conv.human_agent_name,
        "opted_out": conv.opted_out,
        "reminder_sent": conv.reminder_sent,
        "reminder_count": conv.reminder_count,
        "proposed_action": _unmask_proposal(conv.proposed_action_json, conv.pii_vault_json),
        "resolved_action": conv.resolved_action,
        "tms_write_status": conv.tms_write_status,
        "tms_idempotency_key": conv.tms_idempotency_key,
        "customer_name_masked": conv.customer_name_masked,
        "city": conv.city,
        "pincode": conv.pincode,
        "items": conv.items_json or [],
        "estimated_cost_inr": round(conv.estimated_cost_inr or 0.0, 4),
        "created_at": _iso(conv.created_at),
        "updated_at": _iso(conv.updated_at),
        "resolved_at": _iso(conv.resolved_at),
        "messages": [
            {
                "id": m.id,
                "role": m.role,
                "text": m.content_display,
                "content_masked": m.content_masked,
                "language": m.language,
                "blocked_by_policy": m.blocked_by_policy,
                "policy_flags": m.policy_flags_json or [],
                "token_usage": m.token_usage_json,
                "created_at": _iso(m.created_at),
            }
            for m in msgs
        ],
        "timeline_events": [
            {
                "id": e.id,
                "event_type": e.event_type,
                "actor": e.actor,
                "detail": e.detail,
                "metadata": e.metadata_json,
                "created_at": _iso(e.created_at),
            }
            for e in events
        ],
    }


@router.post("/shipments/{conversation_id}/takeover")
def toggle_takeover(
    conversation_id: str,
    payload: TakeoverRequest | None = None,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Toggle or set `control_mode` between AI and HUMAN and audit it."""
    conv = db.get(Conversation, conversation_id)
    if conv is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Conversation not found")

    requested = payload.control_mode if payload else None
    new_mode = requested if requested in {"AI", "HUMAN"} else ("AI" if conv.control_mode == "HUMAN" else "HUMAN")
    agent_name = (payload.agent_name if payload and payload.agent_name else None) or "Ops Agent"

    conv.control_mode = new_mode
    conv.human_takeover = new_mode == "HUMAN"
    conv.human_agent_name = agent_name if new_mode == "HUMAN" else None

    event_type = "HUMAN_TAKEOVER" if new_mode == "HUMAN" else "AI_RESUMED"
    detail = f"{agent_name} took control of conversation" if new_mode == "HUMAN" else f"Handed conversation back to AI agent"
    db.add(
        TimelineEvent(
            conversation_id=conv.id,
            awb=conv.awb,
            event_type=event_type,
            actor="human_ops",
            detail=detail,
            metadata_json={"agent_name": agent_name, "control_mode": new_mode},
        )
    )
    db.commit()
    return {
        "conversation_id": conv.id,
        "control_mode": conv.control_mode,
        "human_takeover": conv.human_takeover,
        "human_agent_name": conv.human_agent_name,
    }


@router.post("/shipments/{conversation_id}/agent-reply")
def post_agent_reply(
    conversation_id: str,
    payload: AgentReplyRequest,
    request: Request,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Send a manual reply during HUMAN takeover (and optional TMS write-back)."""
    conv = db.get(Conversation, conversation_id)
    if conv is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Conversation not found")
    if conv.control_mode != "HUMAN" and not conv.human_takeover:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Conversation is in AI mode. Click Human Takeover first before replying.",
        )
    if conv.opted_out or conv.state == ConversationState.OPTED_OUT.value:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Customer has opted out (STOP); sending further messages is blocked.",
        )

    vault = PIIVault.from_dict(conv.pii_vault_json)
    masked = vault.mask(payload.text)
    conv.pii_vault_json = vault.to_dict()

    agent_name = payload.agent_name or conv.human_agent_name or "Ops Agent"
    db.add(
        Message(
            conversation_id=conv.id,
            role=MessageRole.HUMAN_OPS.value,
            content_masked=masked,
            content_display=payload.text,
            language=conv.language,
        )
    )
    db.add(
        TimelineEvent(
            conversation_id=conv.id,
            awb=conv.awb,
            event_type="HUMAN_REPLY_SENT",
            actor="human_ops",
            detail=f"{agent_name}: {masked[:220]}",
        )
    )

    write_status: str | None = None
    if payload.action is not None:
        agent = _get_agent(request)
        tenant_key = load_session_key(conv.id, conv.tms_api_key_encrypted)
        if not tenant_key:
            db.add(
                TimelineEvent(
                    conversation_id=conv.id,
                    awb=conv.awb,
                    event_type="TMS_WRITE_FAILED",
                    actor="human_ops",
                    detail="Manual TMS write skipped: no TMS API key attached to session",
                )
            )
            write_status = "missing_key"
        else:
            try:
                act = payload.action
                if act.type == "reattempt" and act.date and act.slot:
                    res = agent.tms_client.schedule_reattempt(conv.awb, delivery_date=act.date, slot=act.slot, note="Manual ops takeover", api_key=tenant_key)
                    conv.state = ConversationState.WRITTEN.value
                elif act.type == "address_update" and act.line1 and act.pincode:
                    res = agent.tms_client.update_address(conv.awb, line1=act.line1, landmark=act.landmark or "", city=act.city or conv.city or "", pincode=act.pincode, api_key=tenant_key)
                    conv.state = ConversationState.WRITTEN.value
                    conv.pincode = act.pincode
                elif act.type == "prepaid":
                    res = agent.tms_client.switch_to_prepaid(conv.awb, api_key=tenant_key)
                    conv.payment_mode = res.payment_mode or "PREPAID_PENDING"
                    conv.state = ConversationState.WRITTEN.value
                elif act.type == "rto":
                    res = agent.tms_client.confirm_rto(conv.awb, reason=act.reason or "ops_confirmed_rto", api_key=tenant_key)
                    conv.state = ConversationState.CLOSED_RTO.value
                else:
                    raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Incomplete manual TMS action fields")

                conv.resolved_action = act.type
                conv.tms_write_status = "written"
                conv.tms_idempotency_key = res.idempotency_key
                conv.resolved_at = datetime.now(timezone.utc)
                write_status = "written"
                db.add(
                    TimelineEvent(
                        conversation_id=conv.id,
                        awb=conv.awb,
                        event_type="TMS_WRITE_SUCCESS",
                        actor="human_ops",
                        detail=f"Manual write-back succeeded: {act.type} (awb={conv.awb})",
                    )
                )
            except (TMSClientError, TMSRetryExhaustedError) as exc:
                write_status = "failed"
                db.add(
                    TimelineEvent(
                        conversation_id=conv.id,
                        awb=conv.awb,
                        event_type="TMS_WRITE_FAILED",
                        actor="tms",
                        detail=f"Manual write-back failed: {type(exc).__name__}",
                    )
                )

    db.commit()
    return {"ok": True, "state": conv.state, "write_status": write_status}


@router.post("/shipments/{conversation_id}/remind")
def trigger_reminder(
    conversation_id: str,
    request: Request,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Trigger the single allowed reminder on no-reply."""
    agent = _get_agent(request)
    try:
        result = agent.send_reminder(db, conversation_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    conv = db.get(Conversation, conversation_id)
    return {
        "conversation_id": conversation_id,
        "messages": result["messages"],
        "reminder_sent": conv.reminder_sent if conv else False,
        "state": conv.state if conv else None,
    }


# ---------------------------------------------------------------------------
# Metrics
# ---------------------------------------------------------------------------


@router.get("/metrics")
def get_metrics(db: Session = Depends(get_db)) -> dict[str, Any]:
    """Compute live NDR rescue KPIs and ROI metrics."""
    convs = db.execute(select(Conversation)).scalars().all()
    total_shipments = len(convs)

    # Count shipments contacted (at least one outbound agent/human message).
    contacted_ids = set(
        db.execute(
            select(Message.conversation_id)
            .where(Message.role.in_([MessageRole.AGENT.value, MessageRole.HUMAN_OPS.value]))
            .distinct()
        )
        .scalars()
        .all()
    )
    contacted = len(contacted_ids)

    rescued_convs = [
        c
        for c in convs
        if c.state == ConversationState.WRITTEN.value
        and c.resolved_action in {"reattempt", "address_update", "prepaid"}
    ]
    rescued_count = len(rescued_convs)
    rto_count = sum(1 for c in convs if c.state == ConversationState.CLOSED_RTO.value)
    opted_out_count = sum(1 for c in convs if c.state == ConversationState.OPTED_OUT.value or c.opted_out)
    escalated_count = sum(1 for c in convs if c.state == ConversationState.ESCALATED_HUMAN.value)
    resolved = sum(
        1
        for c in convs
        if c.state
        in {
            ConversationState.WRITTEN.value,
            ConversationState.CLOSED_RTO.value,
            ConversationState.OPTED_OUT.value,
        }
    )

    durations: list[float] = []
    for c in convs:
        if c.resolved_at and c.created_at:
            r = c.resolved_at if c.resolved_at.tzinfo else c.resolved_at.replace(tzinfo=timezone.utc)
            s = c.created_at if c.created_at.tzinfo else c.created_at.replace(tzinfo=timezone.utc)
            delta = (r - s).total_seconds()
            if delta >= 0:
                durations.append(delta)

    median_sec = round(statistics.median(durations), 1) if durations else 0.0
    total_cost_inr = round(sum((c.estimated_cost_inr or 0.0) for c in convs), 4)
    cost_per_rescued = round(total_cost_inr / rescued_count, 4) if rescued_count > 0 else 0.0
    rescued_pct = round((rescued_count / contacted) * 100.0, 1) if contacted > 0 else 0.0

    return {
        "total_shipments": total_shipments,
        "contacted": contacted,
        "resolved": resolved,
        "rescued_count": rescued_count,
        "rescued_pct": rescued_pct,
        "rto_count": rto_count,
        "opted_out_count": opted_out_count,
        "escalated_count": escalated_count,
        "median_time_to_resolve_sec": median_sec,
        "estimated_inr_saved": rescued_count * RTO_SAVINGS_PER_RESCUE_INR,
        "total_cost_inr": total_cost_inr,
        "cost_per_rescued_inr": cost_per_rescued,
    }


# ---------------------------------------------------------------------------
# Brand Config (G2)
# ---------------------------------------------------------------------------


@router.get("/brands")
def list_brands(db: Session = Depends(get_db)) -> dict[str, Any]:
    brands = db.execute(select(BrandConfig).order_by(BrandConfig.brand_name)).scalars().all()
    return {"items": [_serialize_brand(b) for b in brands]}


@router.put("/brands/{brand_id}")
def update_brand(brand_id: int, payload: BrandUpdateRequest, db: Session = Depends(get_db)) -> dict[str, Any]:
    brand = db.get(BrandConfig, brand_id)
    if brand is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Brand config not found")

    if payload.tone is not None:
        brand.tone = payload.tone.strip()
    if payload.default_language is not None:
        brand.default_language = payload.default_language.strip().lower()
    if payload.allow_prepaid_switch is not None:
        brand.allow_prepaid_switch = payload.allow_prepaid_switch
    if payload.allow_address_update is not None:
        brand.allow_address_update = payload.allow_address_update
    if payload.allow_reattempt_days is not None:
        brand.allow_reattempt_days = payload.allow_reattempt_days
    if payload.allow_sunday_delivery is not None:
        brand.allow_sunday_delivery = payload.allow_sunday_delivery
    if payload.max_reminders is not None:
        brand.max_reminders = payload.max_reminders
    if payload.blocked_promises is not None:
        brand.blocked_promises_json = [p.strip().lower() for p in payload.blocked_promises if p.strip()]
    if payload.ops_contact_info is not None:
        brand.ops_contact_info = payload.ops_contact_info.strip()
    if payload.active is not None:
        brand.active = payload.active
    if payload.supported_languages is not None:
        rules = dict(brand.extra_rules or {})
        rules["supported_languages"] = [lang.strip().lower() for lang in payload.supported_languages if lang.strip()]
        brand.extra_rules = rules

    db.commit()
    db.refresh(brand)
    return _serialize_brand(brand)


# ---------------------------------------------------------------------------
# TMS NDR Sync
# ---------------------------------------------------------------------------


@router.post("/sync-ndr")
def sync_ndr_from_tms(
    request: Request,
    payload: SyncNDRRequest | None = None,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Poll the paginated TMS NDR feed and import new open NDRs idempotently."""
    api_key = ((payload.tms_api_key if payload else None) or os.getenv("TMS_API_KEY") or "").strip()
    if not api_key:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="TMS_API_KEY is not configured. Set it in .env or provide tms_api_key.",
        )

    max_pages = payload.max_pages if payload else 1
    per_page = payload.per_page if payload else 50
    agent = _get_agent(request)
    client: TMSClient = agent.tms_client

    try:
        events = client.list_ndr_events(
            status="open",
            per_page=per_page,
            max_pages=max_pages,
            api_key=api_key,
        )
    except TMSClientError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    except TMSRetryExhaustedError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc

    existing_awbs = set(db.execute(select(Conversation.awb)).scalars().all())
    imported = 0
    skipped = 0

    for ev in events:
        if ev.awb in existing_awbs:
            skipped += 1
            continue
        brand_cfg = db.execute(select(BrandConfig).where(BrandConfig.brand_name == ev.brand)).scalar_one_or_none()
        lang = (ev.customer.preferred_language if ev.customer else None) or (brand_cfg.default_language if brand_cfg else "en") or "en"
        script = "tamil" if lang == "ta" else ("devanagari" if lang == "hi" else "latin")

        vault = PIIVault()
        name_masked = vault.register("NAME", ev.customer.name) if ev.customer and ev.customer.name else None
        if ev.customer and ev.customer.phone:
            vault.register("PHONE", ev.customer.phone)
        if ev.address and ev.address.line1:
            vault.register("ADDR", ev.address.line1)

        attempted_at: datetime | None = None
        if ev.attempted_at:
            try:
                attempted_at = datetime.fromisoformat(ev.attempted_at.replace("Z", "+00:00"))
            except ValueError:
                attempted_at = None

        conv = Conversation(
            awb=ev.awb,
            ndr_id=ev.ndr_id,
            tenant_key_hash=hash_api_key(api_key),
            brand_name=ev.brand,
            brand_config_id=brand_cfg.id if brand_cfg else None,
            reason_code=ev.reason_code,
            courier_remark=ev.courier_remark,
            attempt_no=ev.attempt_no,
            attempted_at=attempted_at,
            payment_mode=ev.payment_mode,
            cod_amount=ev.cod_amount,
            language=lang,
            script=script,
            state=ConversationState.INIT.value,
            control_mode="AI",
            pii_vault_json=vault.to_dict(),
            customer_name_masked=name_masked,
            city=ev.address.city if ev.address else None,
            pincode=ev.address.pincode if ev.address else None,
            items_json=[item.model_dump() for item in ev.items],
        )
        db.add(conv)
        db.flush()
        conv.tms_api_key_encrypted = store_session_key(conv.id, api_key)
        db.add(
            TimelineEvent(
                conversation_id=conv.id,
                awb=ev.awb,
                event_type="NDR_RECEIVED",
                actor="tms",
                detail=f"Synced from TMS feed ({ev.reason_code}, brand={ev.brand})",
                metadata_json={"ndr_id": ev.ndr_id, "attempt_no": ev.attempt_no},
            )
        )
        existing_awbs.add(ev.awb)
        imported += 1

    db.commit()
    return {"fetched": len(events), "imported": imported, "skipped": skipped}


# ---------------------------------------------------------------------------
# Simulator chat endpoints (always available even when ENABLE_EVAL_HOOKS=false)
# ---------------------------------------------------------------------------


@router.post("/conversations/start")
def start_sim_conversation(
    payload: StartSimConversationRequest,
    request: Request,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Start a live simulator conversation for an AWB using caller key or TMS_API_KEY."""
    api_key = (payload.tms_api_key or os.getenv("TMS_API_KEY") or "").strip()
    if not api_key:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Provide a TMS API key or set TMS_API_KEY in .env to start a live chat.",
        )
    agent = _get_agent(request)
    try:
        return agent.start_conversation(db, awb=payload.awb.strip(), tms_api_key=api_key)
    except TMSClientError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    except TMSRetryExhaustedError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc


@router.post("/conversations/{conversation_id}/messages")
def post_sim_message(
    conversation_id: str,
    payload: PostSimMessageRequest,
    request: Request,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Send a customer message in the WhatsApp-style simulator."""
    agent = _get_agent(request)
    try:
        return agent.handle_customer_message(db, conversation_id=conversation_id, text=payload.text)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
