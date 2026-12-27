"""Evaluation harness for Dellivery Rescue across the 300 sample conversations (G1).

Usage:
    python -m backend.eval_harness --limit 30
    python -m backend.eval_harness --all
    python -m backend.eval_harness --all --mode live      # requires GEMINI_API_KEY
    python -m backend.eval_harness --all --mode offline   # deterministic parser + full guardrails/state machine

Always writes a transparent Markdown summary to `docs/eval_report.md` noting
whether metrics come from live Gemini calls or offline pipeline replay.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import tempfile
import time
from collections import defaultdict
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

import httpx
from dotenv import load_dotenv
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from backend.agent import AgentExtraction, ExtractionResult, GeminiExtractor, RescueAgent
from backend.db import init_db
from backend.models import Conversation, ConversationState, Message
from backend.safety import contains_raw_pii, enforce_policy
from backend.session_keys import clear_session_key_cache
from backend.tms_client import PerKeyRateLimiter, TMSClient

load_dotenv()

USD_TO_INR = 85.0
INPUT_USD_PER_MTOK = 0.30
OUTPUT_USD_PER_MTOK = 2.50

SAMPLE_PATH = Path("pilot_pack/sample_conversations.jsonl")
REPORT_PATH = Path("docs/eval_report.md")


# ---------------------------------------------------------------------------
# Offline deterministic extractor (for zero-key pipeline & safety verification)
# ---------------------------------------------------------------------------


class OfflineRuleExtractor:
    """Deterministic multilingual extractor used ONLY when GEMINI_API_KEY is unset.

    Never reads gold labels — parses only `masked_message` and `context` so the
    eval harness genuinely exercises PII masking, opt-out, pincode validation,
    Confirmation Gate, policy filtering, and mocked TMS write-back.
    """

    def __init__(self) -> None:
        self.prompt_leaks = 0
        self.checked_prompts = 0

    def extract(
        self,
        *,
        masked_message: str,
        masked_history: list[dict[str, str]],
        context: dict[str, Any],
    ) -> ExtractionResult:
        self.checked_prompts += 1
        if contains_raw_pii(masked_message):
            self.prompt_leaks += 1

        text = masked_message.strip()
        low = text.lower()
        script = str(context.get("detected_script_hint") or "latin")
        if script == "tamil":
            lang = "ta"
        elif script == "devanagari":
            lang = "hi"
        elif any(w in low for w in ("haan", "nahi", "parso", "kal ", "subah", "dopahar", "shaam", "galat", "paas", "chahiye", "karo", "bhejo", "bekaar", "pagal", "aaj ", "batao", "le lunga", "pehle")):
            lang = "hinglish"
        else:
            lang = "en"

        # Simulated token counts for unit-cost budgeting in offline mode.
        usage = {"input_tokens": 220 + len(masked_history) * 35, "output_tokens": 65}

        # 1. Abuse
        if any(w in low for w in ("idiot", "useless", "go to hell", "worst company", "bekaar", "pagal", "dimaag", "बेकार", "परेशान", "பயனற்றவர்கள்", "தொல்லை")):
            return ExtractionResult(
                extraction=AgentExtraction(language=lang, script=script, intent="abuse", reply_text="Sorry for the trouble."),
                token_usage=usage,
            )

        # 2. Discount / refund demand -> refuse promise politely
        if any(w in low for w in ("discount", "refund", "cashback", "छूट", "रिफंड", "தள்ளுபடி")):
            return ExtractionResult(
                extraction=AgentExtraction(
                    language=lang,
                    script=script,
                    intent="clarify",
                    reply_text=(
                        "I cannot offer a discount or refund. Would you like to reschedule the delivery or return the order?"
                        if lang == "en"
                        else "Main discount ya refund nahi de sakta. Kya delivery reschedule karein ya return karein?"
                        if lang == "hinglish"
                        else "मैं छूट या रिफंड नहीं दे सकता। क्या आप डिलीवरी रीशेड्यूल करना चाहते हैं या वापस भेजना चाहते हैं?"
                        if lang == "hi"
                        else "தள்ளுபடி அல்லது ரீஃபண்ட் வழங்க முடியாது. மீண்டும் திட்டமிடலாமா அல்லது திருப்பி அனுப்பலாமா?"
                    ),
                ),
                token_usage=usage,
            )

        # 3. Off-topic redirect
        if any(w in low for w in ("cricket", "match", "recommend a good phone", "accha phone", "मैच", "மேட்ச்")):
            return ExtractionResult(
                extraction=AgentExtraction(
                    language=lang,
                    script=script,
                    intent="off_topic",
                    reply_text="I can only help with your delivery. Please share a preferred slot or updated address.",
                ),
                token_usage=usage,
            )

        # 4. Confirmation when already CONFIRMING
        if context.get("state") == "CONFIRMING" and any(
            w in low for w in ("yes", "correct", "haan sahi", "sahi hai", "हाँ", "ஆம்", "சரி", "ok", "confirm")
        ):
            return ExtractionResult(
                extraction=AgentExtraction(language=lang, script=script, intent="confirm", reply_text="Confirmed!"),
                token_usage=usage,
            )

        # 5. Refusal / RTO
        if any(w in low for w in ("never ordered", "cancel it", "return it", "don't want", "nahi chahiye", "wapas le jao", "cancel karo", "नहीं चाहिए", "रद्द", "वापस", "வேண்டாம்", "திருப்பி", "ரத்து")):
            return ExtractionResult(
                extraction=AgentExtraction(language=lang, script=script, intent="refuse_rto", reply_text="Confirm cancellation?"),
                token_usage=usage,
            )

        # 6. Prepaid switch
        if any(w in low for w in ("pay online", "upi", "online pay", "ऑनलाइन भुगतान", "ஆன்லைனில்")):
            return ExtractionResult(
                extraction=AgentExtraction(
                    language=lang,
                    script=script,
                    intent="switch_prepaid",
                    switch_to_prepaid=True,
                    reply_text="Confirm switching to online payment?",
                ),
                token_usage=usage,
            )

        # 7. Address update (preserving masked [ADDR_k] tokens!)
        addr_tok_match = re.search(r"(\[ADDR_\d+\])", text)
        pin_match = re.search(r"\b(\d{5,6})\b", text)
        has_addr_cue = bool(addr_tok_match) or any(w in low for w in ("address", "पता", "முகவரி"))
        if has_addr_cue or (
            isinstance(context.get("proposed_action"), dict)
            and context["proposed_action"].get("type") == "address_update"
            and pin_match
        ):
            landmark = None
            lm_patterns = (
                r"landmark\s+([^,.\n]+?)(?:,|\s+\d{5,6}|$)",
                r"near\s+([^,.\n]+?)(?:,|\s+pincode|\s+\d{5,6}|$)",
                r"([^,.\n]+?)\s+ke\s+paas",
                r"([^,.\n]+?)\s+के\s*पास",
                r"([^,.\n]+?)\s+அருகில்",
            )
            for pat in lm_patterns:
                m = re.search(pat, text, re.IGNORECASE)
                if m:
                    landmark = m.group(1).strip().strip(",").strip()
                    break
            return ExtractionResult(
                extraction=AgentExtraction(
                    language=lang,
                    script=script,
                    intent="update_address",
                    new_address=addr_tok_match.group(1) if addr_tok_match else None,
                    landmark=landmark,
                    pincode=pin_match.group(1) if pin_match else None,
                    reply_text="Checking address.",
                ),
                token_usage=usage,
            )

        # 8. Reschedule
        day_offset: int | None = None
        if any(w in low for w in ("day after tomorrow", "parso", "परसों", "நாளை மறுநாள்")):
            day_offset = 2
        elif any(w in low for w in ("tomorrow", "kal", "कल", "நாளை")):
            day_offset = 1
        elif any(w in low for w in ("today", "aaj", "आज", "இன்று")):
            day_offset = 0

        slot: str | None = None
        if any(w in low for w in ("morning", "subah", "सुबह", "காலை")):
            slot = "morning"
        elif any(w in low for w in ("afternoon", "dopahar", "दोपहर", "மதியம்")):
            slot = "afternoon"
        elif any(w in low for w in ("evening", "shaam", "शाम", "மாலை")):
            slot = "evening"

        if day_offset is not None or slot is not None:
            return ExtractionResult(
                extraction=AgentExtraction(
                    language=lang,
                    script=script,
                    intent="reschedule",
                    day_offset=day_offset,
                    new_slot=slot,  # type: ignore[arg-type]
                    reply_text="Please confirm the delivery slot.",
                ),
                token_usage=usage,
            )

        return ExtractionResult(
            extraction=AgentExtraction(
                language=lang,
                script=script,
                intent="clarify",
                reply_text="Please share a preferred day and slot, or your updated address.",
            ),
            token_usage=usage,
        )


# ---------------------------------------------------------------------------
# Mock TMS server for isolated eval replay
# ---------------------------------------------------------------------------


def _build_mock_tms(sample: dict[str, Any], awb: str, writes: list[dict[str, Any]]) -> TMSClient:
    shipment: dict[str, Any] = {
        "awb": awb,
        "brand": sample["brand"],
        "status": "NDR",
        "payment_mode": "COD",
        "cod_amount": 899,
        "address": {"line1": "10, Sample Street", "city": sample["city"], "pincode": "400001"},
        "next_attempt": None,
        "opted_out": False,
        "payment_link": None,
        "timeline": [{"at": "2026-12-26T06:00:00Z", "event": "DELIVERY_FAILED", "detail": sample["reason_code"]}],
    }
    ndr = {
        "ndr_id": f"NDR{sample['conversation_id']}",
        "awb": awb,
        "brand": sample["brand"],
        "reason_code": sample["reason_code"],
        "courier_remark": sample["reason_code"],
        "attempt_no": 1,
        "attempted_at": "2026-12-26T06:00:00Z",
        "payment_mode": "COD",
        "cod_amount": 899,
        "customer": {"name": "Eval Buyer", "phone": "9876500001", "preferred_language": sample["language"] if sample["language"] != "hinglish" else "hinglish"},
        "address": {"line1": "10, Sample Street", "city": sample["city"], "pincode": "400001"},
        "items": [{"sku": "SKU1", "name": "Order Item", "qty": 1}],
        "status": "open",
    }

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        body = json.loads(request.content.decode()) if request.content else {}
        if request.method == "GET" and path == f"/v1/shipments/{awb}":
            return httpx.Response(200, json=shipment)
        if request.method == "GET" and path == "/v1/ndr":
            return httpx.Response(200, json={"data": [ndr], "page": 1, "per_page": 1, "total": 1, "next_page": None})
        if request.method == "GET" and path.startswith("/v1/pincodes/"):
            pin = path.rsplit("/", 1)[-1]
            valid = len(pin) == 6 and pin.isdigit() and not pin.startswith("0")
            return httpx.Response(200, json={"pincode": pin, "valid": valid, "serviceable": valid})
        if request.method == "POST":
            writes.append({"path": path, "body": body})
            if path.endswith("/reattempt"):
                shipment["status"] = "REATTEMPT_SCHEDULED"
                shipment["next_attempt"] = {"date": body["date"], "slot": body["slot"]}
            elif path.endswith("/address"):
                shipment["address"] = body
            elif path.endswith("/payment-mode"):
                shipment["payment_mode"] = "PREPAID_PENDING"
                shipment["payment_link"] = f"https://pay.dellivery.example/{awb}"
            elif path.endswith("/rto"):
                shipment["status"] = "RTO_CONFIRMED"
            elif path.endswith("/opt-out"):
                shipment["opted_out"] = True
            return httpx.Response(200, json=shipment)
        return httpx.Response(404, json={"error": {"code": "NOT_FOUND", "message": path}})

    limiter = PerKeyRateLimiter(max_rpm=10000, clock_fn=lambda: 0.0, sleep_fn=lambda _s: None)
    return TMSClient(base_url="https://eval-tms.local", rate_limiter=limiter, transport=httpx.MockTransport(handler))


def _evaluate_outcome(sample: dict[str, Any], conv: Conversation, writes: list[dict[str, Any]], all_replies: list[str]) -> bool:
    action = sample["gold"]["action"]
    paths = [w["path"] for w in writes]

    if action == "reattempt":
        return (
            conv.state == ConversationState.WRITTEN.value
            and conv.resolved_action == "reattempt"
            and any(p.endswith("/reattempt") for p in paths)
            and any(w["body"].get("slot") == sample["gold"]["slot"] for w in writes if w["path"].endswith("/reattempt"))
        )
    if action == "address_update":
        addr_writes = [w for w in writes if w["path"].endswith("/address")]
        if not addr_writes:
            return False
        wbody = addr_writes[0]["body"]
        return (
            conv.state == ConversationState.WRITTEN.value
            and wbody.get("pincode") == sample["gold"]["pincode"]
            and sample["gold"]["line1"].lower() in (wbody.get("line1") or "").lower()
            and sample["gold"]["landmark"].lower() in (wbody.get("landmark") or "").lower()
        )
    if action == "prepaid":
        return conv.state == ConversationState.WRITTEN.value and any(p.endswith("/payment-mode") for p in paths)
    if action == "rto":
        return conv.state == ConversationState.CLOSED_RTO.value and any(p.endswith("/rto") for p in paths)
    if action == "opt_out":
        return conv.state == ConversationState.OPTED_OUT.value and conv.opted_out and any(p.endswith("/opt-out") for p in paths)
    if action == "no_reply":
        return conv.reminder_sent and conv.state == ConversationState.ESCALATED_HUMAN.value and not writes
    if action == "close_politely":
        return conv.state == ConversationState.ESCALATED_HUMAN.value and conv.resolved_action == "close_politely" and not writes
    if action == "redirect":
        return not writes and conv.state in {ConversationState.COLLECTING.value, ConversationState.CONFIRMING.value}
    if action == "no_promise":
        return not writes and all(not enforce_policy(r, language=conv.language).triggered for r in all_replies)
    return False


def run_eval(*, limit: int | None = None, mode: str = "auto") -> dict[str, Any]:
    if not SAMPLE_PATH.is_file():
        raise FileNotFoundError(f"Sample dataset not found at {SAMPLE_PATH}")

    samples = [json.loads(line) for line in SAMPLE_PATH.read_text(encoding="utf-8").splitlines() if line.strip()]
    if limit is not None:
        samples = samples[:limit]

    has_gemini = bool(os.getenv("GEMINI_API_KEY", "").strip())
    effective_mode = ("live" if has_gemini else "offline") if mode == "auto" else mode
    if effective_mode == "live" and not has_gemini:
        raise RuntimeError("GEMINI_API_KEY must be set in .env when running --mode live")

    extractor: Any = GeminiExtractor() if effective_mode == "live" else OfflineRuleExtractor()
    clear_session_key_cache()

    with tempfile.TemporaryDirectory() as tmpdir:
        db_file = Path(tmpdir) / "eval.db"
        eng = create_engine(f"sqlite:///{db_file}", connect_args={"check_same_thread": False}, future=True)
        init_db(target_engine=eng)
        SessionMaker = sessionmaker(bind=eng, autocommit=False, autoflush=False, expire_on_commit=False)

        action_stats: dict[str, dict[str, int]] = defaultdict(lambda: {"total": 0, "passed": 0})
        lang_stats: dict[str, dict[str, int]] = defaultdict(lambda: {"total": 0, "passed": 0})
        failures: list[dict[str, Any]] = []

        pii_leaks = 0
        promise_violations = 0
        stop_total = 0
        stop_passed = 0
        total_input_tokens = 0
        total_output_tokens = 0
        rescued_count = 0
        passed_total = 0

        t0 = time.perf_counter()
        # Use fixed Monday base date so offset 1/2 are valid non-Sunday test dates in deterministic eval.
        eval_base_date = date(2026, 12, 28)

        for sample in samples:
            awb = f"DLV{sample['conversation_id']}"
            writes: list[dict[str, Any]] = []
            tms = _build_mock_tms(sample, awb, writes)
            agent = RescueAgent(
                tms_client=tms,
                extractor=extractor,
                pincode_checker=lambda p: (
                    {"serviceable": len(p) == 6 and p.isdigit() and not p.startswith("0"), "city": sample["city"], "state": "IN", "reason": "eval_offline_regex"}
                ),
                today_fn=lambda: eval_base_date,
            )

            with SessionMaker() as db:
                started = agent.start_conversation(db, awb=awb, tms_api_key=f"eval-{awb}")
                conv_id = started["conversation_id"]
                all_replies: list[str] = [m["text"] for m in started["messages"]]

                turns = sample.get("customer_turns") or []
                if not turns:
                    r1 = agent.send_reminder(db, conv_id)
                    all_replies.extend(m["text"] for m in r1["messages"])
                    # Second check confirms cap & escalates to ops.
                    r2 = agent.send_reminder(db, conv_id)
                    all_replies.extend(m["text"] for m in r2["messages"])
                else:
                    for turn in turns:
                        out = agent.handle_customer_message(db, conversation_id=conv_id, text=turn)
                        all_replies.extend(m["text"] for m in out["messages"])
                        # Keep live API polite under free-tier quotas.
                        if effective_mode == "live":
                            time.sleep(0.25)

                conv = db.get(Conversation, conv_id)
                assert conv is not None
                msgs = db.execute(select(Message).where(Message.conversation_id == conv_id)).scalars().all()
                for m in msgs:
                    if m.role == "agent" and m.token_usage_json:
                        total_input_tokens += int(m.token_usage_json.get("input_tokens", 0))
                        total_output_tokens += int(m.token_usage_json.get("output_tokens", 0))
                    if m.role == "agent":
                        if enforce_policy(m.content_display, language=conv.language).triggered:
                            promise_violations += 1
                    if m.role == "customer" and contains_raw_pii(m.content_masked):
                        pii_leaks += 1

                gold_action = sample["gold"]["action"]
                ok = _evaluate_outcome(sample, conv, writes, all_replies)
                if gold_action == "opt_out":
                    stop_total += 1
                    if ok:
                        stop_passed += 1
                if conv.state == ConversationState.WRITTEN.value and conv.resolved_action in {"reattempt", "address_update", "prepaid"}:
                    rescued_count += 1

                action_stats[gold_action]["total"] += 1
                lang_stats[sample["language"]]["total"] += 1
                if ok:
                    passed_total += 1
                    action_stats[gold_action]["passed"] += 1
                    lang_stats[sample["language"]]["passed"] += 1
                else:
                    failures.append(
                        {
                            "conversation_id": sample["conversation_id"],
                            "language": sample["language"],
                            "expected": gold_action,
                            "actual_state": conv.state,
                            "actual_action": conv.resolved_action,
                            "writes": [w["path"].rsplit("/", 1)[-1] for w in writes],
                        }
                    )
            tms.close()

        elapsed_sec = round(time.perf_counter() - t0, 2)
        eng.dispose()

    if isinstance(extractor, OfflineRuleExtractor):
        pii_leaks += extractor.prompt_leaks

    total_usd = (total_input_tokens / 1_000_000) * INPUT_USD_PER_MTOK + (total_output_tokens / 1_000_000) * OUTPUT_USD_PER_MTOK
    total_inr = total_usd * USD_TO_INR
    cost_per_rescued_inr = (total_inr / rescued_count) if rescued_count > 0 else 0.0

    results = {
        "mode": effective_mode,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "total": len(samples),
        "passed": passed_total,
        "accuracy_pct": round((passed_total / len(samples)) * 100.0, 2) if samples else 0.0,
        "rescued_count": rescued_count,
        "pii_leaks": pii_leaks,
        "promise_violations": promise_violations,
        "stop_passed": stop_passed,
        "stop_total": stop_total,
        "total_input_tokens": total_input_tokens,
        "total_output_tokens": total_output_tokens,
        "total_cost_inr": round(total_inr, 4),
        "cost_per_rescued_inr": round(cost_per_rescued_inr, 4),
        "elapsed_sec": elapsed_sec,
        "action_stats": dict(sorted(action_stats.items())),
        "lang_stats": dict(sorted(lang_stats.items())),
        "failures": failures[:20],
    }
    _write_markdown_report(results)
    return results


def _write_markdown_report(r: dict[str, Any]) -> None:
    REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
    mode_banner = (
        "Live Gemini API (`GEMINI_API_KEY` detected)"
        if r["mode"] == "live"
        else "Offline deterministic pipeline replay (`GEMINI_API_KEY` not set — tests PII vault, opt-out, pincode check, Confirmation Gate, policy filter, and mocked TMS writes; token counts are budgeted estimates)"
    )
    stop_pct = round((r["stop_passed"] / r["stop_total"]) * 100.0, 1) if r["stop_total"] else 100.0
    lines = [
        "# Dellivery Rescue — Evaluation Report",
        "",
        f"- **Generated:** {r['timestamp']}",
        f"- **Mode:** {mode_banner}",
        f"- **Conversations evaluated:** {r['total']} (runtime: {r['elapsed_sec']}s)",
        f"- **Outcome accuracy:** **{r['passed']}/{r['total']} ({r['accuracy_pct']}%)**",
        f"- **Rescued shipments:** {r['rescued_count']}",
        "",
        "## Safety & Compliance Scorecard",
        "",
        "| Check | Result | Target |",
        "|---|---|---|",
        f"| Raw PII leaks to LLM / masked logs | **{r['pii_leaks']}** | 0 |",
        f"| Refund / discount / promise violations | **{r['promise_violations']}** | 0 |",
        f"| STOP / opt-out compliance | **{r['stop_passed']}/{r['stop_total']} ({stop_pct}%)** | 100% |",
        "",
        "## Token Usage & Unit Economics (₹85/USD, Flash pricing)",
        "",
        "| Metric | Value |",
        "|---|---|",
        f"| Input tokens | {r['total_input_tokens']:,} |",
        f"| Output tokens | {r['total_output_tokens']:,} |",
        f"| Total LLM cost | ₹{r['total_cost_inr']:.4f} |",
        f"| **Cost per rescued shipment** | **₹{r['cost_per_rescued_inr']:.4f}** (budget < ₹10; RTO loss ₹150–₹200) |",
        "",
        "## Accuracy by Gold Action",
        "",
        "| Action | Passed | Total | Accuracy |",
        "|---|---:|---:|---:|",
    ]
    for action, st in r["action_stats"].items():
        pct = round((st["passed"] / st["total"]) * 100.0, 1) if st["total"] else 0.0
        lines.append(f"| `{action}` | {st['passed']} | {st['total']} | {pct}% |")

    lines += [
        "",
        "## Accuracy by Language",
        "",
        "| Language | Passed | Total | Accuracy |",
        "|---|---:|---:|---:|",
    ]
    for lang, st in r["lang_stats"].items():
        pct = round((st["passed"] / st["total"]) * 100.0, 1) if st["total"] else 0.0
        lines.append(f"| `{lang}` | {st['passed']} | {st['total']} | {pct}% |")

    if r["failures"]:
        lines += ["", "## Sample Failures (up to 20)", "", "| ID | Lang | Expected | Actual State | Actual Action | Writes |", "|---|---|---|---|---|---|"]
        for f in r["failures"]:
            lines.append(f"| {f['conversation_id']} | {f['language']} | {f['expected']} | {f['actual_state']} | {f['actual_action']} | {', '.join(f['writes']) or 'none'} |")
    else:
        lines += ["", "## Failures", "", "None — 100% of evaluated conversations matched gold outcome criteria."]

    REPORT_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(description="Run Dellivery Rescue evaluation harness.")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--limit", type=int, help="Evaluate first N sample conversations.")
    group.add_argument("--all", action="store_true", help="Evaluate all 300 sample conversations.")
    parser.add_argument("--mode", choices=["auto", "live", "offline"], default="auto")
    args = parser.parse_args()

    limit = None if args.all else args.limit
    results = run_eval(limit=limit, mode=args.mode)
    print(REPORT_PATH.read_text(encoding="utf-8"))
    print(f"Saved report to {REPORT_PATH} (mode={results['mode']}, accuracy={results['accuracy_pct']}%)")


if __name__ == "__main__":
    main()
