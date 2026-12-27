"""Tests for Ops Console APIs, Brand Config (G2), Human Takeover, Metrics & TMS Sync."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.agent import RescueAgent
from backend.db import get_db, init_db
from backend.main import create_app
from backend.seed import seed_default_brands
from backend.session_keys import clear_session_key_cache
from backend.tests.test_agent_and_eval import ScriptedExtractor, _make_tms_mock
from backend.tms_client import PerKeyRateLimiter, TMSClient


def _build_test_app(tmp_path: Path):
    clear_session_key_cache()
    db_file = tmp_path / "ops_test.db"
    eng = create_engine(f"sqlite:///{db_file}", connect_args={"check_same_thread": False}, future=True)
    init_db(target_engine=eng)
    TestingSession = sessionmaker(bind=eng, autocommit=False, autoflush=False, expire_on_commit=False)
    with TestingSession() as db:
        seed_default_brands(db)

    def override_get_db():
        with TestingSession() as s:
            yield s

    tms, recorded = _make_tms_mock(awb="DLVOPS01", reason_code="CUSTOMER_NOT_REACHABLE", brand="Wakefit")
    app = create_app()
    app.dependency_overrides[get_db] = override_get_db
    app.state.rescue_agent = RescueAgent(
        tms_client=tms,
        extractor=ScriptedExtractor([]),
        today_fn=lambda: date(2026, 12, 26),
    )
    return app, eng, TestingSession, recorded


def test_ops_shipments_takeover_reply_remind_and_metrics(tmp_path: Path) -> None:
    app, eng, _, _ = _build_test_app(tmp_path)
    with TestClient(app) as client:
        # Start conversation via simulator endpoint
        started = client.post(
            "/api/ops/conversations/start",
            json={"awb": "DLVOPS01", "tms_api_key": "ops-key-1"},
        )
        assert started.status_code == 200
        conv_id = started.json()["conversation_id"]

        # List with filters
        listed = client.get("/api/ops/shipments", params={"search": "DLVOPS", "status": "COLLECTING"})
        assert listed.status_code == 200
        assert listed.json()["total"] == 1

        # Manual reply rejected while AI owns chat
        denied = client.post(f"/api/ops/shipments/{conv_id}/agent-reply", json={"text": "Hi"})
        assert denied.status_code == 409

        # Reminder works once, then escalates on second attempt
        r1 = client.post(f"/api/ops/shipments/{conv_id}/remind")
        assert r1.status_code == 200
        assert len(r1.json()["messages"]) == 1
        assert r1.json()["reminder_sent"] is True

        # Human Takeover
        tk = client.post(f"/api/ops/shipments/{conv_id}/takeover", json={"agent_name": "Fatima"})
        assert tk.status_code == 200
        assert tk.json()["control_mode"] == "HUMAN"

        # Manual reply + prepaid TMS write-back succeeds in HUMAN mode
        rep = client.post(
            f"/api/ops/shipments/{conv_id}/agent-reply",
            json={"text": "Sending your UPI link now!", "agent_name": "Fatima", "action": {"type": "prepaid"}},
        )
        assert rep.status_code == 200
        assert rep.json()["write_status"] == "written"
        assert rep.json()["state"] == "WRITTEN"

        # Detail includes unmasked transcript & timeline events
        detail = client.get(f"/api/ops/shipments/{conv_id}")
        assert detail.status_code == 200
        etypes = {e["event_type"] for e in detail.json()["timeline_events"]}
        assert {"NDR_RECEIVED", "REMINDER_SENT", "HUMAN_TAKEOVER", "HUMAN_REPLY_SENT", "TMS_WRITE_SUCCESS"}.issubset(etypes)

        # Metrics reflect 1 rescued shipment -> ₹175 saved
        metrics = client.get("/api/ops/metrics").json()
        assert metrics["contacted"] == 1
        assert metrics["rescued_count"] == 1
        assert metrics["rescued_pct"] == 100.0
        assert metrics["estimated_inr_saved"] == 175

    eng.dispose()


def test_brand_config_list_and_update(tmp_path: Path) -> None:
    app, eng, _, _ = _build_test_app(tmp_path)
    with TestClient(app) as client:
        brands = client.get("/api/ops/brands").json()["items"]
        assert len(brands) == 10
        wakefit = next(b for b in brands if b["brand_name"] == "Wakefit")

        updated = client.put(
            f"/api/ops/brands/{wakefit['id']}",
            json={
                "tone": "crisp_professional",
                "allow_prepaid_switch": False,
                "supported_languages": ["en", "ta"],
                "max_reminders": 0,
            },
        )
        assert updated.status_code == 200
        body = updated.json()
        assert body["tone"] == "crisp_professional"
        assert body["allow_prepaid_switch"] is False
        assert body["supported_languages"] == ["en", "ta"]
        assert body["max_reminders"] == 0

    eng.dispose()


def test_sync_ndr_paginates_and_dedupes(tmp_path: Path) -> None:
    app, eng, _, _ = _build_test_app(tmp_path)

    def handler(request: httpx.Request) -> httpx.Response:
        page = request.url.params.get("page", "1")
        ev = {
            "ndr_id": f"NDR{page}",
            "awb": f"DLVSYNC{page}",
            "brand": "Plum",
            "reason_code": "ADDRESS_ISSUE",
            "attempt_no": 1,
            "attempted_at": "2026-12-26T06:00:00Z",
            "payment_mode": "COD",
            "cod_amount": 599,
            "customer": {"name": "Sync User", "phone": "9000000001", "preferred_language": "hi"},
            "address": {"line1": "12, Park Rd", "city": "Lucknow", "pincode": "226010"},
            "items": [],
        }
        return httpx.Response(
            200,
            json={"data": [ev], "page": int(page), "per_page": 1, "total": 2, "next_page": 2 if page == "1" else None},
        )

    sync_client = TMSClient(
        base_url="https://tms.test",
        rate_limiter=PerKeyRateLimiter(max_rpm=100, clock_fn=lambda: 0.0, sleep_fn=lambda _s: None),
        transport=httpx.MockTransport(handler),
    )
    app.state.rescue_agent.tms_client = sync_client

    with TestClient(app) as client:
        first = client.post("/api/ops/sync-ndr", json={"tms_api_key": "sync-k", "max_pages": 2, "per_page": 1})
        assert first.status_code == 200
        assert first.json() == {"fetched": 2, "imported": 2, "skipped": 0}

        second = client.post("/api/ops/sync-ndr", json={"tms_api_key": "sync-k", "max_pages": 2, "per_page": 1})
        assert second.status_code == 200
        assert second.json() == {"fetched": 2, "imported": 0, "skipped": 2}

    eng.dispose()
