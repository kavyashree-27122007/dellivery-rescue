"""Idempotent startup seeding for default Dellivery pilot brand configurations."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.models import BrandConfig

DEFAULT_BRANDS: list[dict[str, object]] = [
    {"brand_name": "Wakefit", "tone": "empathetic_concise", "default_language": "en", "ops_contact_info": "support@wakefit-ops.example"},
    {"brand_name": "Plum", "tone": "warm_friendly", "default_language": "en", "ops_contact_info": "support@plum-ops.example"},
    {"brand_name": "boAt", "tone": "crisp_helpful", "default_language": "en", "ops_contact_info": "support@boat-ops.example"},
    {"brand_name": "Bewakoof", "tone": "friendly_casual", "default_language": "hinglish", "ops_contact_info": "support@bewakoof-ops.example"},
    {"brand_name": "Snitch", "tone": "crisp_helpful", "default_language": "hinglish", "ops_contact_info": "support@snitch-ops.example"},
    {"brand_name": "Mamaearth", "tone": "warm_reassuring", "default_language": "hi", "ops_contact_info": "support@mamaearth-ops.example"},
    {"brand_name": "The Souled Store", "tone": "friendly_casual", "default_language": "en", "ops_contact_info": "support@souledstore-ops.example"},
    {"brand_name": "Bombay Shaving Co", "tone": "crisp_professional", "default_language": "en", "ops_contact_info": "support@bsc-ops.example"},
    {"brand_name": "Lenskart Lite", "tone": "helpful_clear", "default_language": "en", "ops_contact_info": "support@lenskart-ops.example"},
    {"brand_name": "Sugar Cosmetics", "tone": "warm_friendly", "default_language": "en", "ops_contact_info": "support@sugar-ops.example"},
]

DEFAULT_SUPPORTED_LANGUAGES = ["en", "hi", "hinglish", "ta", "tanglish"]


def seed_default_brands(db: Session) -> int:
    """Insert missing default pilot brand configs without overwriting edits."""
    existing = set(db.execute(select(BrandConfig.brand_name)).scalars().all())
    added = 0
    for spec in DEFAULT_BRANDS:
        name = str(spec["brand_name"])
        if name in existing:
            continue
        db.add(
            BrandConfig(
                brand_name=name,
                tone=str(spec["tone"]),
                default_language=str(spec["default_language"]),
                max_reminders=1,
                allow_prepaid_switch=True,
                allow_address_update=True,
                allow_reattempt_days=3,
                allow_sunday_delivery=False,
                blocked_promises_json=["refund", "discount", "free delivery", "cashback", "coupon", "waiver"],
                ops_contact_info=str(spec["ops_contact_info"]),
                extra_rules={"supported_languages": list(DEFAULT_SUPPORTED_LANGUAGES)},
                active=True,
            )
        )
        added += 1
    if added:
        db.commit()
    return added
