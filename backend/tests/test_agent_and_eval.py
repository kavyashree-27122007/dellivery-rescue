"""Comprehensive Phase 2 tests: safety, pincode, agent state machine, write-back & eval hooks."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker

from backend.agent import AgentExtraction, ExtractionResult, RescueAgent
from backend.db import get_db, init_db
from backend.main import create_app
from backend.models import BrandConfig, Conversation, ConversationState, Message, TimelineEvent
from backend.pincode import check_pincode, clear_pincode_cache
from backend.safety import PIIVault, detect_opt_out, enforce_policy
from backend.session_keys import clear_session_key_cache
from backend.tms_client import PerKeyRateLimiter, TMSClient


# ---------------------------------------------------------------------------
# Test doubles
# ---------------------------------------------------------------------------


class ScriptedExtractor:
    """Deterministic stand-in for GeminiExtractor that records every prompt payload."""

    def __init__(self, responses: list[AgentExtraction]) -> None:
        self._responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    def extract(
        self,
        *,
        masked_message: str,
        masked_history: list[dict[str, str]],
        context: dict[str, Any],
    ) -> ExtractionResult:
        self.calls.append(
            {
                "masked_message": masked_message,
                "masked_history": masked_history,
                "context": context,
            }
        )
        if not self._responses:
            raise AssertionError("ScriptedExtractor ran out of scripted responses")
        ext = self._responses.pop(0)
        return ExtractionResult(
            extraction=ext,
            token_usage={"input_tokens": 120, "output_tokens": 45},
        )


def _make_tms_mock(
    *,
    awb: str = "DLVTEST100",
    reason_code: str = "ADDRESS_ISSUE",
    preferred_language: str | None = "en",
    brand: str = "Bewakoof",
    unserviceable_pins: set[str] | None = None,
) -> tuple[TMSClient, list[tuple[str, str, dict[str, Any], dict[str, str]]]]:
    recorded: list[tuple[str, str, dict[str, Any], dict[str, str]]] = []
    bad_pins = unserviceable_pins or {"999999"}
    shipment: dict[str, Any] = {
        "awb": awb,
        "brand": brand,
        "status": "NDR",
        "payment_mode": "COD",
        "cod_amount": 799,
        "address": {"line1": "108, Civil Lines", "city": "Pune", "pincode": "411001"},
        "next_attempt": None,
        "opted_out": False,
        "payment_link": None,
        "timeline": [{"at": "2026-12-26T06:00:00Z", "event": "DELIVERY_FAILED", "detail": reason_code}],
    }
    ndr: dict[str, Any] = {
        "ndr_id": "NDRTEST01",
        "awb": awb,
        "brand": brand,
        "reason_code": reason_code,
        "courier_remark": "Test remark",
        "attempt_no": 1,
        "attempted_at": "2026-12-26T06:00:00Z",
        "payment_mode": "COD",
        "cod_amount": 799,
        "customer": {
            "name": "Aarav Verma",
            "phone": "9876501234",
            "preferred_language": preferred_language,
        },
        "address": {"line1": "108, Civil Lines", "city": "Pune", "pincode": "411001"},
        "items": [{"sku": "SKU1", "name": "T-Shirt", "qty": 1}],
        "status": "open",
    }

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        body = json.loads(request.content.decode()) if request.content else {}
        recorded.append((request.method, path, body, dict(request.headers)))

        if request.method == "GET" and path == f"/v1/shipments/{awb}":
            return httpx.Response(200, json=shipment)
        if request.method == "GET" and path == "/v1/ndr":
            return httpx.Response(200, json={"data": [ndr], "page": 1, "per_page": 1, "total": 1, "next_page": None})
        if request.method == "GET" and path.startswith("/v1/pincodes/"):
            pin = path.rsplit("/", 1)[-1]
            valid = len(pin) == 6 and pin.isdigit()
            serviceable = valid and pin not in bad_pins
            return httpx.Response(200, json={"pincode": pin, "valid": valid, "serviceable": serviceable})
        if request.method == "POST" and path == f"/v1/shipments/{awb}/reattempt":
            shipment["status"] = "REATTEMPT_SCHEDULED"
            shipment["next_attempt"] = {"date": body["date"], "slot": body["slot"]}
            return httpx.Response(200, json=shipment)
        if request.method == "POST" and path == f"/v1/shipments/{awb}/address":
            shipment["address"] = body
            return httpx.Response(200, json=shipment)
        if request.method == "POST" and path == f"/v1/shipments/{awb}/payment-mode":
            shipment["payment_mode"] = "PREPAID_PENDING"
            shipment["payment_link"] = f"https://pay.dellivery.example/{awb}"
            return httpx.Response(200, json=shipment)
        if request.method == "POST" and path == f"/v1/shipments/{awb}/rto":
            shipment["status"] = "RTO_CONFIRMED"
            return httpx.Response(200, json=shipment)
        if request.method == "POST" and path == f"/v1/shipments/{awb}/opt-out":
            shipment["opted_out"] = True
            return httpx.Response(200, json=shipment)
        return httpx.Response(404, json={"error": {"code": "NOT_FOUND", "message": path}})

    limiter = PerKeyRateLimiter(max_rpm=100, clock_fn=lambda: 0.0, sleep_fn=lambda _s: None)
    client = TMSClient(
        base_url="https://tms.test",
        rate_limiter=limiter,
        transport=httpx.MockTransport(handler),
        sleep_fn=lambda _s: None,
    )
    return client, recorded


@pytest.fixture()
def db_session(tmp_path: Path):
    clear_session_key_cache()
    clear_pincode_cache()
    db_file = tmp_path / "test_phase2.db"
    eng = create_engine(f"sqlite:///{db_file}", connect_args={"check_same_thread": False}, future=True)
    init_db(target_engine=eng)
    TestingSession = sessionmaker(bind=eng, autocommit=False, autoflush=False, expire_on_commit=False)
    with TestingSession() as session:
        yield session
    eng.dispose()


# ---------------------------------------------------------------------------
# 1. Safety: PII Vault, Opt-Out, Policy Filter
# ---------------------------------------------------------------------------


def test_pii_vault_masks_and_unmasks_without_false_positives() -> None:
    vault = PIIVault()
    sample = (
        "Hi, I am Aarav Verma. Email aarav@example.com, phone +91 98765 43210. "
        "House no is missing. Full address: Flat 302, Shanti Apartments, Sector 21, "
        "near SBI ATM, pincode 560038"
    )
    masked = vault.mask(sample, known_names=["Aarav Verma"])

    assert "Aarav Verma" not in masked
    assert "aarav@example.com" not in masked
    assert "98765 43210" not in masked
    assert "Flat 302, Shanti Apartments, Sector 21" not in masked
    # Important: non-address phrase and landmark/pincode cues stay visible for extraction.
    assert "House no is missing." in masked
    assert "SBI ATM" in masked
    assert "560038" in masked
    assert "[NAME_1]" in masked
    assert "[EMAIL_1]" in masked
    assert "[PHONE_1]" in masked
    assert "[ADDR_1]" in masked

    assert vault.unmask(masked) == sample


def test_raw_pii_never_reaches_mocked_llm_or_timeline(db_session: Session) -> None:
    tms, _ = _make_tms_mock(reason_code="CUSTOMER_NOT_REACHABLE")
    extractor = ScriptedExtractor(
        [
            AgentExtraction(
                language="en",
                script="latin",
                intent="clarify",
                reply_text="Thanks [NAME_1], noted your number [PHONE_2]. Which delivery slot works?",
            )
        ]
    )
    agent = RescueAgent(
        tms_client=tms,
        extractor=extractor,
        pincode_checker=lambda p: {"serviceable": True, "city": "Pune", "state": "MH", "reason": "ok"},
        today_fn=lambda: date(2026, 12, 26),
    )

    started = agent.start_conversation(db_session, awb="DLVTEST100", tms_api_key="tenant-key-1")
    conv_id = started["conversation_id"]
    res = agent.handle_customer_message(
        db_session,
        conversation_id=conv_id,
        text="Call Aarav Verma at 9876543210 or mail aarav@example.com about Flat 404, Lake View, near Metro, pincode 411001",
    )

    assert len(extractor.calls) == 1
    sent_to_llm = json.dumps(extractor.calls[0])
    assert "Aarav Verma" not in sent_to_llm
    assert "9876543210" not in sent_to_llm
    assert "9876501234" not in sent_to_llm
    assert "aarav@example.com" not in sent_to_llm
    assert "Flat 404, Lake View" not in sent_to_llm
    assert "108, Civil Lines" not in sent_to_llm

    # Unmasked display returned to customer, while timeline events remain PII-safe.
    assert "Aarav Verma" in res["messages"][0]["text"]
    assert "9876543210" in res["messages"][0]["text"]

    events = db_session.execute(select(TimelineEvent).where(TimelineEvent.conversation_id == conv_id)).scalars().all()
    timeline_blob = " ".join(e.detail for e in events)
    assert "9876543210" not in timeline_blob
    assert "Flat 404, Lake View" not in timeline_blob


@pytest.mark.parametrize(
    "utterance,expected_script_snippet",
    [
        ("STOP", "opted out"),
        ("stop bhejna band karo", "opted out"),
        ("நிறுத்து", "உங்கள் விருப்பம் பதிவு செய்யப்பட்டது"),
        ("रुको", "ऑप्ट-आउट"),
    ],
)
def test_deterministic_opt_out_skips_llm_and_writes_tms(
    db_session: Session,
    utterance: str,
    expected_script_snippet: str,
) -> None:
    tms, recorded = _make_tms_mock(reason_code="CUSTOMER_NOT_REACHABLE")
    extractor = ScriptedExtractor([])  # Must NEVER be called!
    agent = RescueAgent(tms_client=tms, extractor=extractor, today_fn=lambda: date(2026, 12, 26))

    started = agent.start_conversation(db_session, awb="DLVTEST100", tms_api_key="tenant-opt")
    conv_id = started["conversation_id"]
    reply = agent.handle_customer_message(db_session, conversation_id=conv_id, text=utterance)

    assert len(extractor.calls) == 0
    assert expected_script_snippet in reply["messages"][0]["text"]
    assert any(m == "POST" and p == "/v1/shipments/DLVTEST100/opt-out" for m, p, _, _ in recorded)

    conv = db_session.get(Conversation, conv_id)
    assert conv is not None
    assert conv.state == ConversationState.OPTED_OUT.value
    assert conv.opted_out is True

    # Subsequent messages are silently suppressed.
    second = agent.handle_customer_message(db_session, conversation_id=conv_id, text="Hello?")
    assert second == {"messages": []}
    assert len(extractor.calls) == 0


def test_abuse_with_stop_word_is_not_false_positive_opt_out() -> None:
    assert detect_opt_out("You people are useless idiots, stop wasting my time") is False
    assert detect_opt_out("STOP") is True
    assert detect_opt_out("UNSUBSCRIBE") is True
    assert detect_opt_out("நிறுத்து") is True
    assert detect_opt_out("रुको") is True


def test_policy_filter_blocks_refund_and_discount_promises(db_session: Session) -> None:
    # Direct unit checks including negation allowance and multilingual blocks.
    blocked_en = enforce_policy("We will give you a 20% discount and a full refund right away!", language="en")
    assert blocked_en.triggered is True
    assert "unable to offer" in blocked_en.text.lower()

    allowed_neg = enforce_policy("I cannot offer a discount or refund on this order.", language="en")
    assert allowed_neg.triggered is False

    blocked_ta = enforce_policy("நாங்கள் உங்களுக்கு தள்ளுபடி தருகிறோம்.", language="ta")
    assert blocked_ta.triggered is True
    assert "தள்ளுபடி அல்லது கேஷ்பேக் வழங்க முடியாது" in blocked_ta.text

    # End-to-end inside RescueAgent: timeline logs POLICY_GUARDRAIL_TRIGGERED.
    tms, _ = _make_tms_mock(reason_code="CUSTOMER_REFUSED")
    extractor = ScriptedExtractor(
        [
            AgentExtraction(
                language="en",
                script="latin",
                intent="clarify",
                reply_text="Sure! Keep the item and I promise a ₹100 cashback and free delivery.",
            )
        ]
    )
    agent = RescueAgent(tms_client=tms, extractor=extractor, today_fn=lambda: date(2026, 12, 26))
    started = agent.start_conversation(db_session, awb="DLVTEST100", tms_api_key="tenant-pol")
    conv_id = started["conversation_id"]
    out = agent.handle_customer_message(db_session, conversation_id=conv_id, text="Give me a discount")

    assert "unable to offer" in out["messages"][0]["text"].lower()
    events = (
        db_session.execute(
            select(TimelineEvent).where(
                TimelineEvent.conversation_id == conv_id,
                TimelineEvent.event_type == "POLICY_GUARDRAIL_TRIGGERED",
            )
        )
        .scalars()
        .all()
    )
    assert len(events) == 1
    msgs = db_session.execute(select(Message).where(Message.conversation_id == conv_id, Message.blocked_by_policy.is_(True))).scalars().all()
    assert len(msgs) == 1


# ---------------------------------------------------------------------------
# 2. Pincode bonus module
# ---------------------------------------------------------------------------


def test_pincode_validation_caching_and_network_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    clear_pincode_cache()
    assert check_pincode("41102")["serviceable"] is False
    assert check_pincode("012345")["serviceable"] is False

    hits = 0

    def fake_get(url: str, timeout: float = 2.0):
        nonlocal hits
        hits += 1
        assert timeout == 2.0
        return httpx.Response(
            200,
            request=httpx.Request("GET", url),
            json=[{"Status": "Success", "PostOffice": [{"District": "Pune", "State": "Maharashtra"}]}],
        )

    monkeypatch.setattr(httpx, "get", fake_get)
    first = check_pincode("411021")
    second = check_pincode("411021")
    assert first == {"serviceable": True, "city": "Pune", "state": "Maharashtra", "reason": "ok"}
    assert second == first
    assert hits == 1  # LRU cache hit

    # Network hiccup degrades gracefully without caching the outage.
    clear_pincode_cache()

    def failing_get(url: str, timeout: float = 2.0):
        raise httpx.ReadTimeout("timeout")

    monkeypatch.setattr(httpx, "get", failing_get)
    fallback = check_pincode("560038")
    assert fallback["serviceable"] is True
    assert fallback["reason"] == "regex_valid_api_unavailable"


# ---------------------------------------------------------------------------
# 3. Address update + pincode check -> Confirmation Gate -> TMS write-back
# ---------------------------------------------------------------------------


def test_address_update_rejects_bad_pin_then_confirms_and_writes_idempotently(db_session: Session) -> None:
    tms, recorded = _make_tms_mock(reason_code="ADDRESS_ISSUE", preferred_language="hinglish")
    extractor = ScriptedExtractor(
        [
            AgentExtraction(
                language="hinglish",
                script="latin",
                intent="update_address",
                new_address="[ADDR_2]",
                landmark="SBI ATM",
                pincode="41102",
                reply_text="Pincode galat lag raha hai.",
            ),
            AgentExtraction(
                language="hinglish",
                script="latin",
                intent="update_address",
                pincode="411021",
                reply_text="Confirm karein.",
            ),
            AgentExtraction(
                language="hinglish",
                script="latin",
                intent="confirm",
                reply_text="Ho gaya!",
            ),
        ]
    )
    agent = RescueAgent(
        tms_client=tms,
        extractor=extractor,
        pincode_checker=lambda p: (
            {"serviceable": False, "city": "", "state": "", "reason": "invalid_format_must_be_6_digits"}
            if len(p) != 6
            else {"serviceable": True, "city": "Pune", "state": "Maharashtra", "reason": "ok"}
        ),
        today_fn=lambda: date(2026, 12, 26),
    )

    started = agent.start_conversation(db_session, awb="DLVTEST100", tms_api_key="tenant-addr")
    conv_id = started["conversation_id"]

    # Turn 1: malformed 5-digit pincode -> rejected, NO TMS write.
    t1 = agent.handle_customer_message(
        db_session,
        conversation_id=conv_id,
        text="Address galat hai. Flat 302, Shanti Apartments, Sector 21, SBI ATM ke paas, pincode 41102",
    )
    assert "41102" in t1["messages"][0]["text"]
    assert not any(m == "POST" for m, _, _, _ in recorded)
    assert db_session.get(Conversation, conv_id).state == ConversationState.COLLECTING.value

    # Turn 2: valid 6-digit pincode -> CONFIRMING gate with unmasked address, STILL NO TMS write!
    t2 = agent.handle_customer_message(db_session, conversation_id=conv_id, text="Sorry, 411021 hai")
    assert "Flat 302, Shanti Apartments, Sector 21" in t2["messages"][0]["text"]
    assert "411021" in t2["messages"][0]["text"]
    assert not any(m == "POST" for m, _, _, _ in recorded)
    assert db_session.get(Conversation, conv_id).state == ConversationState.CONFIRMING.value

    # Ensure raw street address never leaked to LLM in any turn.
    for call in extractor.calls:
        assert "Flat 302, Shanti Apartments, Sector 21" not in json.dumps(call)

    # Turn 3: customer confirms -> idempotent TMS write-back executes with unmasked line1!
    t3 = agent.handle_customer_message(db_session, conversation_id=conv_id, text="Haan sahi hai")
    assert "update ho gaya" in t3["messages"][0]["text"].lower()

    address_posts = [(p, body, hdrs) for m, p, body, hdrs in recorded if m == "POST" and p.endswith("/address")]
    assert len(address_posts) == 1
    _, body, hdrs = address_posts[0]
    assert body == {
        "line1": "Flat 302, Shanti Apartments, Sector 21",
        "landmark": "SBI ATM",
        "city": "Pune",
        "pincode": "411021",
    }
    assert hdrs.get("idempotency-key", "").startswith("dlv-DLVTEST100-address-")

    conv = db_session.get(Conversation, conv_id)
    assert conv.state == ConversationState.WRITTEN.value
    assert conv.resolved_action == "address_update"

    event_types = {
        e.event_type
        for e in db_session.execute(select(TimelineEvent).where(TimelineEvent.conversation_id == conv_id)).scalars().all()
    }
    assert {"NDR_RECEIVED", "MESSAGE_SENT", "CUSTOMER_REPLIED", "PINCODE_CHECKED", "CONFIRMATION_REQUESTED", "TMS_WRITE_SUCCESS"}.issubset(event_types)


# ---------------------------------------------------------------------------
# 4. Human takeover lock & single reminder cap
# ---------------------------------------------------------------------------


def test_human_takeover_and_single_reminder_cap(db_session: Session) -> None:
    db_session.add(BrandConfig(brand_name="Bewakoof", max_reminders=1))
    db_session.commit()

    tms, _ = _make_tms_mock(reason_code="CUSTOMER_NOT_REACHABLE")
    extractor = ScriptedExtractor([])
    agent = RescueAgent(tms_client=tms, extractor=extractor, today_fn=lambda: date(2026, 12, 26))

    started = agent.start_conversation(db_session, awb="DLVTEST100", tms_api_key="tenant-rem")
    conv_id = started["conversation_id"]

    # First reminder sent; second reminder suppressed & escalated.
    r1 = agent.send_reminder(db_session, conv_id)
    assert len(r1["messages"]) == 1
    assert db_session.get(Conversation, conv_id).reminder_sent is True

    r2 = agent.send_reminder(db_session, conv_id)
    assert r2 == {"messages": []}
    assert db_session.get(Conversation, conv_id).state == ConversationState.ESCALATED_HUMAN.value

    # Human takeover mode stores message without calling LLM.
    started2 = agent.start_conversation(db_session, awb="DLVTEST100", tms_api_key="tenant-hum")
    conv2 = db_session.get(Conversation, started2["conversation_id"])
    conv2.control_mode = "HUMAN"
    conv2.human_takeover = True
    db_session.commit()

    resp = agent.handle_customer_message(db_session, conversation_id=conv2.id, text="Hello, is anyone there?")
    assert resp == {"messages": []}
    assert len(extractor.calls) == 0


# ---------------------------------------------------------------------------
# 5. Full FastAPI /api/eval/conversations flow & gate
# ---------------------------------------------------------------------------


def test_eval_hooks_end_to_end_and_gate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    clear_session_key_cache()
    db_file = tmp_path / "eval_test.db"
    eng = create_engine(f"sqlite:///{db_file}", connect_args={"check_same_thread": False}, future=True)
    init_db(target_engine=eng)
    TestingSession = sessionmaker(bind=eng, autocommit=False, autoflush=False, expire_on_commit=False)

    def override_get_db():
        with TestingSession() as s:
            yield s

    tms, recorded = _make_tms_mock(awb="DLVEVAL99", reason_code="CUSTOMER_NOT_REACHABLE", preferred_language="en")
    # Today is Saturday 2026-12-26; day_offset=1 is Sunday 2026-12-27 -> must shift to Monday 2026-12-28!
    extractor = ScriptedExtractor(
        [
            AgentExtraction(
                language="en",
                script="latin",
                intent="reschedule",
                day_offset=1,
                new_slot="morning",
                reply_text="Please confirm Monday morning.",
            ),
            AgentExtraction(
                language="en",
                script="latin",
                intent="confirm",
                reply_text="Scheduled!",
            ),
        ]
    )

    app = create_app()
    app.dependency_overrides[get_db] = override_get_db
    app.state.rescue_agent = RescueAgent(
        tms_client=tms,
        extractor=extractor,
        today_fn=lambda: date(2026, 12, 26),
    )

    with TestClient(app) as client:
        # Health check works regardless of eval flag.
        assert client.get("/health").json() == {"status": "ok"}

        # Disabled eval hooks return 403.
        monkeypatch.setenv("ENABLE_EVAL_HOOKS", "false")
        denied = client.post("/api/eval/conversations", json={"awb": "DLVEVAL99", "tms_api_key": "eval-tenant-xyz"})
        assert denied.status_code == 403

        # Enabled eval hooks execute synchronously with the request's tms_api_key.
        monkeypatch.setenv("ENABLE_EVAL_HOOKS", "true")
        start = client.post("/api/eval/conversations", json={"awb": "DLVEVAL99", "tms_api_key": "eval-tenant-xyz"})
        assert start.status_code == 200
        start_body = start.json()
        assert "conversation_id" in start_body
        assert len(start_body["messages"]) == 1
        conv_id = start_body["conversation_id"]

        # Turn 1: reschedule request -> CONFIRMING (Sunday auto-shifted to Monday 2026-12-28), NO write yet.
        turn1 = client.post(
            f"/api/eval/conversations/{conv_id}/messages",
            json={"text": "Deliver tomorrow morning please"},
        )
        assert turn1.status_code == 200
        assert "2026-12-28" in turn1.json()["messages"][0]["text"]
        assert not any(m == "POST" for m, _, _, _ in recorded)

        # Turn 2: confirm -> synchronous TMS write-back using eval-tenant-xyz!
        turn2 = client.post(
            f"/api/eval/conversations/{conv_id}/messages",
            json={"text": "Yes, correct"},
        )
        assert turn2.status_code == 200
        assert "2026-12-28" in turn2.json()["messages"][0]["text"]

        reattempts = [(body, hdrs) for m, p, body, hdrs in recorded if m == "POST" and p == "/v1/shipments/DLVEVAL99/reattempt"]
        assert len(reattempts) == 1
        body, hdrs = reattempts[0]
        assert body["date"] == "2026-12-28"
        assert body["slot"] == "morning"
        assert hdrs["authorization"] == "Bearer eval-tenant-xyz"
        assert hdrs["idempotency-key"].startswith("dlv-DLVEVAL99-reattempt-")

        # Verify raw API key was NEVER stored in plaintext in SQLite.
        with TestingSession() as s:
            conv = s.get(Conversation, conv_id)
            assert conv is not None
            assert conv.state == ConversationState.WRITTEN.value
            assert conv.tms_api_key_encrypted is None  # SESSION_ENCRYPTION_KEY unset
            assert conv.tenant_key_hash != "eval-tenant-xyz"

    eng.dispose()
