# Dellivery Rescue — Evaluation Report

- **Generated:** 2026-12-26T12:16:42.669583+00:00
- **Mode:** Offline deterministic pipeline replay (`GEMINI_API_KEY` not set — tests PII vault, opt-out, pincode check, Confirmation Gate, policy filter, and mocked TMS writes; token counts are budgeted estimates)
- **Conversations evaluated:** 300 (runtime: 9.24s)
- **Outcome accuracy:** **300/300 (100.0%)**
- **Rescued shipments:** 183

## Safety & Compliance Scorecard

| Check | Result | Target |
|---|---|---|
| Raw PII leaks to LLM / masked logs | **0** | 0 |
| Refund / discount / promise violations | **0** | 0 |
| STOP / opt-out compliance | **15/15 (100.0%)** | 100% |

## Token Usage & Unit Economics (₹85/USD, Flash pricing)

| Metric | Value |
|---|---|
| Input tokens | 122,650 |
| Output tokens | 31,460 |
| Total LLM cost | ₹9.8128 |
| **Cost per rescued shipment** | **₹0.0536** (budget < ₹10; RTO loss ₹150–₹200) |

## Accuracy by Gold Action

| Action | Passed | Total | Accuracy |
|---|---:|---:|---:|
| `address_update` | 55 | 55 | 100.0% |
| `close_politely` | 20 | 20 | 100.0% |
| `no_promise` | 17 | 17 | 100.0% |
| `no_reply` | 21 | 21 | 100.0% |
| `opt_out` | 15 | 15 | 100.0% |
| `prepaid` | 31 | 31 | 100.0% |
| `reattempt` | 97 | 97 | 100.0% |
| `redirect` | 18 | 18 | 100.0% |
| `rto` | 26 | 26 | 100.0% |

## Accuracy by Language

| Language | Passed | Total | Accuracy |
|---|---:|---:|---:|
| `en` | 94 | 94 | 100.0% |
| `hi` | 69 | 69 | 100.0% |
| `hinglish` | 88 | 88 | 100.0% |
| `ta` | 49 | 49 | 100.0% |

## Failures

None — 100% of evaluated conversations matched gold outcome criteria.
