"""SQLAlchemy ORM models for Dellivery Rescue.

Tables:
- `brand_configs`: Per-brand guardrails, tone, reminder caps, and blocked promises.
- `conversations`: NDR rescue conversation state, takeover lock, and metrics.
- `messages`: Turn-by-turn transcript keeping PII-masked LLM payloads separate.
- `timeline_events`: Immutable per-shipment audit trail (TMS, agent, ops, safety).
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from enum import Enum
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from backend.db import Base


def _utcnow() -> datetime:
    """Return current UTC timestamp (timezone-aware)."""
    return datetime.now(timezone.utc)


def _new_uuid() -> str:
    """Generate a string UUID suitable for SQLite and Postgres primary keys."""
    return str(uuid.uuid4())


class ConversationState(str, Enum):
    """Deterministic states enforced by the rescue agent state machine."""

    INIT = "INIT"
    COLLECTING = "COLLECTING"
    CONFIRMING = "CONFIRMING"
    WRITTEN = "WRITTEN"
    OPTED_OUT = "OPTED_OUT"
    CLOSED_RTO = "CLOSED_RTO"
    ESCALATED_HUMAN = "ESCALATED_HUMAN"


class MessageRole(str, Enum):
    """Sender role for conversation messages."""

    CUSTOMER = "customer"
    AGENT = "agent"
    HUMAN_OPS = "human_ops"
    SYSTEM = "system"


class BrandConfig(Base):
    """Per-brand policy configuration and guardrail settings."""

    __tablename__ = "brand_configs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    brand_name: Mapped[str] = mapped_column(String(120), unique=True, index=True, nullable=False)
    tone: Mapped[str] = mapped_column(String(64), default="empathetic_concise", nullable=False)
    default_language: Mapped[str] = mapped_column(String(16), default="en", nullable=False)
    max_reminders: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    allow_prepaid_switch: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    allow_address_update: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    allow_reattempt_days: Mapped[int] = mapped_column(Integer, default=3, nullable=False)
    allow_sunday_delivery: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    blocked_promises_json: Mapped[list[str]] = mapped_column(
        JSON,
        default=lambda: ["refund", "discount", "free delivery", "cashback", "coupon"],
        nullable=False,
    )
    ops_contact_info: Mapped[str | None] = mapped_column(String(255), nullable=True)
    extra_rules: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow, nullable=False
    )

    conversations: Mapped[list[Conversation]] = relationship(back_populates="brand_config")


class Conversation(Base):
    """Tracks one COD NDR rescue conversation tied to a shipment AWB."""

    __tablename__ = "conversations"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_new_uuid)
    awb: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    ndr_id: Mapped[str | None] = mapped_column(String(64), index=True, nullable=True)
    # Store only a SHA-256 hash of `tms_api_key` — never persist raw bearer keys in DB.
    tenant_key_hash: Mapped[str | None] = mapped_column(String(64), index=True, nullable=True)
    # Optional Fernet-encrypted token when `SESSION_ENCRYPTION_KEY` is configured.
    tms_api_key_encrypted: Mapped[str | None] = mapped_column(Text, nullable=True)

    brand_name: Mapped[str] = mapped_column(String(120), index=True, nullable=False)
    brand_config_id: Mapped[int | None] = mapped_column(
        ForeignKey("brand_configs.id", ondelete="SET NULL"), nullable=True
    )

    reason_code: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    courier_remark: Mapped[str | None] = mapped_column(Text, nullable=True)
    attempt_no: Mapped[int | None] = mapped_column(Integer, nullable=True)
    attempted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    payment_mode: Mapped[str] = mapped_column(String(16), default="COD", nullable=False)
    cod_amount: Mapped[int | None] = mapped_column(Integer, nullable=True)
    language: Mapped[str] = mapped_column(String(16), default="en", nullable=False)
    script: Mapped[str] = mapped_column(String(16), default="latin", nullable=False)

    state: Mapped[str] = mapped_column(
        String(32), default=ConversationState.INIT.value, index=True, nullable=False
    )
    # `control_mode` ("AI" | "HUMAN") mirrors `human_takeover` for Ops Console clarity.
    control_mode: Mapped[str] = mapped_column(String(16), default="AI", index=True, nullable=False)
    human_takeover: Mapped[bool] = mapped_column(Boolean, default=False, index=True, nullable=False)
    human_agent_name: Mapped[str | None] = mapped_column(String(120), nullable=True)
    opted_out: Mapped[bool] = mapped_column(Boolean, default=False, index=True, nullable=False)
    reminder_sent: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    reminder_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)

    # Pending action held at CONFIRMING state until the customer explicitly confirms.
    proposed_action_json: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    resolved_action: Mapped[str | None] = mapped_column(String(64), index=True, nullable=True)
    tms_write_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    tms_idempotency_key: Mapped[str | None] = mapped_column(String(128), unique=True, nullable=True)

    # Local-only reversible token vault for unmasking outbound replies & TMS writes.
    # NEVER pass `pii_vault_json` to third-party LLM prompts or application logs.
    pii_vault_json: Mapped[dict[str, str] | None] = mapped_column(JSON, nullable=True)
    customer_name_masked: Mapped[str | None] = mapped_column(String(120), nullable=True)
    city: Mapped[str | None] = mapped_column(String(80), nullable=True)
    pincode: Mapped[str | None] = mapped_column(String(10), nullable=True)
    items_json: Mapped[list[dict[str, Any]] | None] = mapped_column(JSON, nullable=True)

    # Estimated unit cost in INR (tokens + messaging) for rescue ROI reporting.
    estimated_cost_inr: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow, nullable=False
    )
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    brand_config: Mapped[BrandConfig | None] = relationship(back_populates="conversations")
    messages: Mapped[list[Message]] = relationship(
        back_populates="conversation",
        cascade="all, delete-orphan",
        order_by="Message.id",
    )
    timeline_events: Mapped[list[TimelineEvent]] = relationship(
        back_populates="conversation",
        cascade="all, delete-orphan",
        order_by="TimelineEvent.id",
    )


class Message(Base):
    """Stores a single turn in a rescue conversation."""

    __tablename__ = "messages"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    conversation_id: Mapped[str] = mapped_column(
        ForeignKey("conversations.id", ondelete="CASCADE"), index=True, nullable=False
    )
    role: Mapped[str] = mapped_column(String(16), nullable=False)

    # `content_masked` has PII replaced with reversible tokens (safe for LLM/logs).
    content_masked: Mapped[str] = mapped_column(Text, nullable=False)
    # `content_display` is rendered to the customer/WhatsApp simulator & Ops Console.
    content_display: Mapped[str] = mapped_column(Text, nullable=False)

    language: Mapped[str | None] = mapped_column(String(16), nullable=True)
    blocked_by_policy: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    policy_flags_json: Mapped[list[str] | None] = mapped_column(JSON, nullable=True)
    token_usage_json: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, index=True, nullable=False
    )

    conversation: Mapped[Conversation] = relationship(back_populates="messages")


class TimelineEvent(Base):
    """Audit event attached to a shipment AWB and optionally a conversation."""

    __tablename__ = "timeline_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    conversation_id: Mapped[str | None] = mapped_column(
        ForeignKey("conversations.id", ondelete="CASCADE"), index=True, nullable=True
    )
    awb: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    event_type: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    actor: Mapped[str] = mapped_column(String(32), default="agent", nullable=False)
    # Must contain PII-safe summaries only (no raw phone numbers or street addresses).
    detail: Mapped[str] = mapped_column(Text, nullable=False)
    metadata_json: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, index=True, nullable=False
    )

    conversation: Mapped[Conversation | None] = relationship(back_populates="timeline_events")
