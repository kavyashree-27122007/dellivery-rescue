"""Unit tests for backend/tms_client.py using httpx.MockTransport (no live network)."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from backend.db import init_db
from backend.models import BrandConfig, Conversation, ConversationState, Message, MessageRole, TimelineEvent
from backend.tms_client import (
    PerKeyRateLimiter,
    TMSClient,
    TMSClientError,
    TMSRetryExhaustedError,
    build_idempotency_key,
)


def _make_client(
    handler: Any,
    *,
    sleeps: list[float] | None = None,
    max_rpm: int = 25,
    max_retries: int = 5,
    default_api_key: str = "test-key-alpha",
) -> TMSClient:
    recorded_sleeps = sleeps if sleeps is not None else []
    limiter = PerKeyRateLimiter(
        max_rpm=max_rpm,
        clock_fn=lambda: 1000.0,
        sleep_fn=recorded_sleeps.append,
    )
    return TMSClient(
        base_url="https://tms.test",
        default_api_key=default_api_key,
        max_rpm=max_rpm,
        max_retries=max_retries,
        base_backoff_seconds=0.5,
        max_backoff_seconds=8.0,
        jitter_ratio=0.25,
        rate_limiter=limiter,
        transport=httpx.MockTransport(handler),
        sleep_fn=recorded_sleeps.append,
        rng_fn=lambda: 0.5,  # deterministic jitter
    )


def _sample_ndr(idx: int) -> dict[str, Any]:
    return {
        "ndr_id": f"NDR{idx:05d}",
        "awb": f"DLV{idx:06d}",
        "brand": "Wakefit",
        "reason_code": "CUSTOMER_NOT_REACHABLE",
        "courier_remark": "Phone switched off, no answer at door",
        "attempt_no": 1,
        "attempted_at": "2026-12-23T04:16:35.015Z",
        "payment_mode": "COD",
        "cod_amount": 499,
        "customer": {"name": "Test User", "phone": "9000000000", "preferred_language": "en"},
        "address": {"line1": "10, MG Road", "city": "Bengaluru", "pincode": "560038"},
        "items": [{"sku": "SKU1", "name": "Pillow", "qty": 1}],
    }


def _sample_shipment(
    awb: str,
    *,
    status: str = "NDR",
    next_attempt: dict[str, str] | None = None,
    address: dict[str, Any] | None = None,
    payment_mode: str = "COD",
    payment_link: str | None = None,
    opted_out: bool = False,
) -> dict[str, Any]:
    return {
        "awb": awb,
        "brand": "Wakefit",
        "status": status,
        "payment_mode": payment_mode,
        "cod_amount": 499,
        "address": address or {"line1": "10, MG Road", "city": "Bengaluru", "pincode": "560038"},
        "next_attempt": next_attempt,
        "opted_out": opted_out,
        "payment_link": payment_link,
        "timeline": [{"at": "2026-12-23T04:16:35.015Z", "event": "DELIVERY_FAILED", "detail": "CUSTOMER_NOT_REACHABLE"}],
    }


# ---------------------------------------------------------------------------
# Retry & backoff tests
# ---------------------------------------------------------------------------


def test_429_retry_after_and_500_backoff_recovery() -> None:
    calls: list[str] = []
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(f"{request.method} {request.url.path}")
        assert request.headers["Authorization"] == "Bearer test-key-alpha"
        if len(calls) == 1:
            return httpx.Response(
                429,
                headers={"Retry-After": "3"},
                json={"error": {"code": "RATE_LIMIT", "message": "Too many requests"}},
            )
        if len(calls) == 2:
            return httpx.Response(
                500,
                json={"error": {"code": "INTERNAL", "message": "Transient error"}},
            )
        return httpx.Response(200, json={"pincode": "560038", "valid": True, "serviceable": True})

    with _make_client(handler, sleeps=sleeps) as client:
        res = client.check_pincode("560038")

    assert res.valid is True
    assert res.serviceable is True
    assert len(calls) == 3
    # Attempt 0 hit 429 with Retry-After=3 -> must sleep at least 3.0s
    assert sleeps[0] >= 3.0
    # Attempt 1 hit 500 -> exponential backoff (0.5 * 2^1 = 1.0 + 0.125 jitter)
    assert sleeps[1] == pytest.approx(1.125)


def test_4xx_non_429_fails_immediately_without_retry() -> None:
    calls = 0
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            422,
            json={"error": {"code": "SUNDAY", "message": "No deliveries on Sunday"}},
        )

    with _make_client(handler, sleeps=sleeps) as client:
        with pytest.raises(TMSClientError) as exc_info:
            client.schedule_reattempt("DLV100", delivery_date="2026-12-27", slot="morning")

    assert exc_info.value.status_code == 422
    assert exc_info.value.error_code == "SUNDAY"
    assert calls == 1
    assert sleeps == []


# ---------------------------------------------------------------------------
# Pagination tests
# ---------------------------------------------------------------------------


def test_multipage_ndr_pagination_until_next_page_null() -> None:
    seen_pages: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        page = request.url.params["page"]
        seen_pages.append(page)
        assert request.url.params["per_page"] == "2"
        assert request.url.params["status"] == "open"
        if page == "1":
            return httpx.Response(
                200,
                json={"data": [_sample_ndr(1), _sample_ndr(2)], "page": 1, "per_page": 2, "total": 5, "next_page": 2},
            )
        if page == "2":
            return httpx.Response(
                200,
                json={"data": [_sample_ndr(3), _sample_ndr(4)], "page": 2, "per_page": 2, "total": 5, "next_page": 3},
            )
        return httpx.Response(
            200,
            json={"data": [_sample_ndr(5)], "page": 3, "per_page": 2, "total": 5, "next_page": None},
        )

    with _make_client(handler) as client:
        events = client.list_ndr_events(status="open", per_page=2)

    assert seen_pages == ["1", "2", "3"]
    assert [e.awb for e in events] == ["DLV000001", "DLV000002", "DLV000003", "DLV000004", "DLV000005"]


# ---------------------------------------------------------------------------
# Read-Before-Retry Idempotency tests
# ---------------------------------------------------------------------------


def test_dropped_reattempt_response_verifies_on_read_without_duplicate_write() -> None:
    awb = "DLV900001"
    post_keys: list[str] = []
    get_count = 0
    server_state: dict[str, Any] = _sample_shipment(awb)

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal get_count
        if request.method == "POST" and request.url.path == f"/v1/shipments/{awb}/reattempt":
            body = json.loads(request.content.decode())
            post_keys.append(request.headers["Idempotency-Key"])
            # Simulate server committing the write BEFORE dropping the response!
            server_state["status"] = "REATTEMPT_SCHEDULED"
            server_state["next_attempt"] = {"date": body["date"], "slot": body["slot"]}
            raise httpx.ReadTimeout("Simulated dropped response after commit")
        if request.method == "GET" and request.url.path == f"/v1/shipments/{awb}":
            get_count += 1
            return httpx.Response(200, json=server_state)
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    sleeps: list[float] = []
    with _make_client(handler, sleeps=sleeps) as client:
        res = client.schedule_reattempt(awb, delivery_date="2026-12-28", slot="morning", note="Call before arriving")

    expected_key = build_idempotency_key(
        awb, "reattempt", {"date": "2026-12-28", "slot": "morning", "note": "Call before arriving"}
    )
    assert len(post_keys) == 1  # NO duplicate POST sent!
    assert post_keys[0] == expected_key
    assert get_count == 1  # Verified via GET /v1/shipments/{awb}
    assert res.status == "REATTEMPT_SCHEDULED"
    assert res.next_attempt is not None
    assert res.next_attempt.date == "2026-12-28"
    assert res.next_attempt.slot == "morning"
    assert res.deduped_via_read is True
    assert sleeps == []


def test_500_on_write_retries_only_when_read_shows_mutation_not_applied() -> None:
    awb = "DLV900002"
    post_keys: list[str] = []
    get_count = 0
    server_state: dict[str, Any] = _sample_shipment(awb)

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal get_count
        if request.method == "POST" and request.url.path == f"/v1/shipments/{awb}/reattempt":
            post_keys.append(request.headers["Idempotency-Key"])
            if len(post_keys) == 1:
                # Server crashed BEFORE mutating state.
                return httpx.Response(503, json={"error": {"code": "UNAVAILABLE", "message": "Service flaky"}})
            server_state["status"] = "REATTEMPT_SCHEDULED"
            server_state["next_attempt"] = {"date": "2026-12-29", "slot": "evening"}
            return httpx.Response(200, json=server_state)
        if request.method == "GET" and request.url.path == f"/v1/shipments/{awb}":
            get_count += 1
            return httpx.Response(200, json=server_state)
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    sleeps: list[float] = []
    with _make_client(handler, sleeps=sleeps) as client:
        res = client.schedule_reattempt(awb, delivery_date="2026-12-29", slot="evening")

    assert len(post_keys) == 2
    assert post_keys[0] == post_keys[1]  # Same deterministic Idempotency-Key on retry
    assert get_count == 1
    assert res.deduped_via_read is False
    assert res.status == "REATTEMPT_SCHEDULED"
    assert len(sleeps) == 1


def test_dropped_address_prepaid_rto_optout_writes_dedupe_on_read() -> None:
    def make_handler(server_state: dict[str, Any], counts: dict[str, int]) -> Any:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "POST":
                counts["posts"] += 1
                path = request.url.path
                body = json.loads(request.content.decode()) if request.content else {}
                if path.endswith("/address"):
                    server_state["address"] = body
                elif path.endswith("/payment-mode"):
                    server_state["payment_mode"] = "PREPAID_PENDING"
                    server_state["payment_link"] = f"https://pay.dellivery.example/{server_state['awb']}"
                elif path.endswith("/rto"):
                    server_state["status"] = "RTO_CONFIRMED"
                elif path.endswith("/opt-out"):
                    server_state["opted_out"] = True
                raise httpx.ReadTimeout("Dropped after commit")
            counts["gets"] += 1
            return httpx.Response(200, json=server_state)

        return handler

    cases = [
        ("address", lambda c, a: c.update_address(a, line1="Flat 302", landmark="SBI ATM", city="Pune", pincode="411021")),
        ("prepaid", lambda c, a: c.switch_to_prepaid(a)),
        ("rto", lambda c, a: c.confirm_rto(a, reason="customer_refused")),
        ("opt_out", lambda c, a: c.opt_out(a)),
    ]
    for label, action_fn in cases:
        awb = f"DLV-{label.upper()}"
        state = _sample_shipment(awb)
        counts = {"posts": 0, "gets": 0}
        with _make_client(make_handler(state, counts)) as client:
            res = action_fn(client, awb)
        assert counts == {"posts": 1, "gets": 1}, f"{label} sent duplicate POST: {counts}"
        assert res.deduped_via_read is True


# ---------------------------------------------------------------------------
# Multi-tenant isolation & per-key rate limiter tests
# ---------------------------------------------------------------------------


def test_dynamic_api_key_and_per_key_rate_limiter_isolation() -> None:
    now = [0.0]
    sleeps: list[float] = []

    def advance_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        now[0] += seconds

    limiter = PerKeyRateLimiter(max_rpm=2, window_seconds=60.0, clock_fn=lambda: now[0], sleep_fn=advance_sleep)
    seen_auth: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_auth.append(request.headers["Authorization"])
        return httpx.Response(200, json={"pincode": "400013", "valid": True, "serviceable": True})

    with TMSClient(
        base_url="https://tms.test",
        default_api_key="key-A",
        rate_limiter=limiter,
        transport=httpx.MockTransport(handler),
    ) as client:
        client.check_pincode("400013")  # key-A #1 at t=0
        client.check_pincode("400013")  # key-A #2 at t=0
        client.check_pincode("400013", api_key="key-B")  # key-B #1 at t=0 -> no sleep!
        assert sleeps == []
        client.check_pincode("400013")  # key-A #3 -> must wait full 60s window!

    assert sleeps == [pytest.approx(60.0)]
    assert seen_auth == ["Bearer key-A", "Bearer key-A", "Bearer key-B", "Bearer key-A"]


def test_exhausted_500_raises_retry_exhausted_error() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(502, json={"error": {"code": "BAD_GATEWAY", "message": "Down"}})

    with _make_client(handler, max_retries=2) as client:
        with pytest.raises(TMSRetryExhaustedError) as exc_info:
            client.get_shipment("DLV404")

    assert exc_info.value.last_status_code == 502
    assert calls == 3


# ---------------------------------------------------------------------------
# Database model smoke test (SQLite in-memory)
# ---------------------------------------------------------------------------


def test_sqlite_schema_init_and_relationships() -> None:
    eng = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, future=True)
    init_db(target_engine=eng)

    with Session(eng) as db:
        brand = BrandConfig(brand_name="Wakefit", max_reminders=1)
        db.add(brand)
        db.flush()

        conv = Conversation(
            awb="DLV000123",
            brand_name="Wakefit",
            brand_config_id=brand.id,
            reason_code="CUSTOMER_NOT_REACHABLE",
            state=ConversationState.INIT.value,
        )
        db.add(conv)
        db.flush()

        db.add(
            Message(
                conversation_id=conv.id,
                role=MessageRole.CUSTOMER.value,
                content_masked="Call me at [PHONE_1] tomorrow morning",
                content_display="Call me at 9876543210 tomorrow morning",
            )
        )
        db.add(
            TimelineEvent(
                conversation_id=conv.id,
                awb=conv.awb,
                event_type="CONVERSATION_STARTED",
                actor="agent",
                detail="Initial outreach queued",
            )
        )
        db.commit()

        loaded = db.get(Conversation, conv.id)
        assert loaded is not None
        assert len(loaded.messages) == 1
        assert len(loaded.timeline_events) == 1
        assert loaded.brand_config is not None
        assert loaded.brand_config.brand_name == "Wakefit"
        assert "refund" in loaded.brand_config.blocked_promises_json
