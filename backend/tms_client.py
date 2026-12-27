"""Resilient client for the Dellivery TMS API (sandbox & production).

Features grounded in the live TMS API contract (`https://d2fx6o52qv8n2b.cloudfront.net/`):
1. Dynamic per-call/per-instance `tms_api_key` support (multi-tenant eval safe).
2. Per-API-key rate limiter capped at 25 RPM (buffer below the 30 RPM legacy limit),
   combining token-bucket throttling with a strict 60-second rolling-window ceiling.
3. Exponential backoff with jitter on `429` (honoring `Retry-After`), `5xx`, and timeouts.
4. Full pagination helper (`list_ndr_events` / `iter_ndr_events`) across `next_page`.
5. Idempotent writes: deterministic `Idempotency-Key` header + **Read-Before-Retry**
   verification against `GET /v1/shipments/{awb}` whenever a write times out, drops,
   or returns `5xx` — guaranteeing zero duplicate reschedules.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import random
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Literal

import httpx
from dotenv import load_dotenv
from pydantic import BaseModel, ConfigDict, Field

load_dotenv()

logger = logging.getLogger(__name__)

DEFAULT_TMS_BASE_URL = "https://d2fx6o52qv8n2b.cloudfront.net"
DEFAULT_MAX_RPM = 25
VALID_SLOTS = frozenset({"morning", "afternoon", "evening"})

DeliverySlot = Literal["morning", "afternoon", "evening"]


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class TMSError(Exception):
    """Base error for all TMS client failures."""


class TMSClientError(TMSError):
    """Non-retryable 4xx error (other than 429) returned by the TMS API."""

    def __init__(
        self,
        status_code: int,
        message: str,
        error_code: str | None = None,
        payload: dict[str, Any] | None = None,
    ) -> None:
        self.status_code = status_code
        self.error_code = error_code
        self.payload = payload or {}
        detail = f"[{error_code}] {message}" if error_code else message
        super().__init__(f"TMS HTTP {status_code}: {detail}")


class TMSRetryExhaustedError(TMSError):
    """Raised when retries are exhausted on 429, 5xx, or network timeouts."""

    def __init__(self, message: str, last_status_code: int | None = None) -> None:
        self.last_status_code = last_status_code
        super().__init__(message)


# ---------------------------------------------------------------------------
# Pydantic v2 schemas (matched against live sandbox responses)
# ---------------------------------------------------------------------------


class TMSAddress(BaseModel):
    model_config = ConfigDict(extra="allow")

    line1: str
    landmark: str | None = None
    city: str
    pincode: str


class TMSCustomer(BaseModel):
    model_config = ConfigDict(extra="allow")

    name: str
    phone: str
    preferred_language: str | None = None


class TMSItem(BaseModel):
    model_config = ConfigDict(extra="allow")

    sku: str
    name: str
    qty: int


class NDREvent(BaseModel):
    model_config = ConfigDict(extra="allow")

    ndr_id: str
    awb: str
    brand: str
    reason_code: str
    courier_remark: str | None = None
    attempt_no: int | None = None
    attempted_at: str | None = None
    payment_mode: str = "COD"
    cod_amount: int | None = None
    customer: TMSCustomer | None = None
    address: TMSAddress | None = None
    items: list[TMSItem] = Field(default_factory=list)
    status: str | None = None


class NDRPage(BaseModel):
    model_config = ConfigDict(extra="allow")

    data: list[NDREvent] = Field(default_factory=list)
    page: int
    per_page: int
    total: int
    next_page: int | None = None


class NextAttempt(BaseModel):
    model_config = ConfigDict(extra="allow")

    date: str
    slot: str


class TimelineEntry(BaseModel):
    model_config = ConfigDict(extra="allow")

    at: str
    event: str
    detail: str = ""


class ShipmentDetail(BaseModel):
    model_config = ConfigDict(extra="allow")

    awb: str
    brand: str | None = None
    status: str
    payment_mode: str
    cod_amount: int | None = None
    address: TMSAddress
    next_attempt: NextAttempt | None = None
    opted_out: bool = False
    payment_link: str | None = None
    timeline: list[TimelineEntry] = Field(default_factory=list)


class ShipmentWriteResponse(BaseModel):
    model_config = ConfigDict(extra="allow")

    awb: str
    status: str
    next_attempt: NextAttempt | None = None
    address: TMSAddress | None = None
    payment_mode: str | None = None
    payment_link: str | None = None
    opted_out: bool = False
    # True when a timed-out/5xx write was verified on re-read without re-sending POST.
    deduped_via_read: bool = False
    idempotency_key: str | None = None


class PincodeCheckResponse(BaseModel):
    model_config = ConfigDict(extra="allow")

    pincode: str
    valid: bool
    serviceable: bool


class SandboxTenantResponse(BaseModel):
    model_config = ConfigDict(extra="allow")

    tenant_id: str
    api_key: str
    ndr_events: int


# ---------------------------------------------------------------------------
# Rate Limiting (per API key, strictly <= 25 RPM)
# ---------------------------------------------------------------------------


def hash_api_key(api_key: str) -> str:
    """Return a non-reversible SHA-256 digest for keying buckets and DB rows."""
    return hashlib.sha256(api_key.encode("utf-8")).hexdigest()


class _KeyBucket:
    """Thread-safe per-key sliding-window + token-bucket rate limiter."""

    def __init__(self, max_rpm: int, window_seconds: float = 60.0) -> None:
        self.max_rpm = max_rpm
        self.window_seconds = window_seconds
        self.timestamps: deque[float] = deque()
        self.lock = threading.Lock()


class PerKeyRateLimiter:
    """Enforces at most `max_rpm` requests per rolling 60s window for each API key."""

    def __init__(
        self,
        max_rpm: int = DEFAULT_MAX_RPM,
        window_seconds: float = 60.0,
        clock_fn: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        if max_rpm <= 0:
            raise ValueError("max_rpm must be positive")
        self.max_rpm = max_rpm
        self.window_seconds = window_seconds
        self._clock_fn = clock_fn
        self._sleep_fn = sleep_fn
        self._registry_lock = threading.Lock()
        self._buckets: dict[str, _KeyBucket] = {}

    def _get_bucket(self, key_hash: str) -> _KeyBucket:
        with self._registry_lock:
            bucket = self._buckets.get(key_hash)
            if bucket is None:
                bucket = _KeyBucket(self.max_rpm, self.window_seconds)
                self._buckets[key_hash] = bucket
            return bucket

    def acquire(self, api_key: str) -> None:
        """Block until a request token is available for `api_key`."""
        bucket = self._get_bucket(hash_api_key(api_key))
        while True:
            wait_for = 0.0
            with bucket.lock:
                now = self._clock_fn()
                cutoff = now - bucket.window_seconds
                while bucket.timestamps and bucket.timestamps[0] <= cutoff:
                    bucket.timestamps.popleft()

                if len(bucket.timestamps) < bucket.max_rpm:
                    bucket.timestamps.append(now)
                    return

                wait_for = (bucket.timestamps[0] + bucket.window_seconds) - now

            if wait_for > 0:
                self._sleep_fn(wait_for)


# Shared across TMSClient instances so multi-tenant eval calls sharing a key
# still respect the global 25 RPM cap per key.
_SHARED_RATE_LIMITER = PerKeyRateLimiter(max_rpm=DEFAULT_MAX_RPM)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def build_idempotency_key(awb: str, action: str, payload: dict[str, Any]) -> str:
    """Create a deterministic Idempotency-Key from AWB, action, and canonical payload."""
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    digest = hashlib.sha256(f"{awb}|{action}|{canonical}".encode("utf-8")).hexdigest()[:24]
    return f"dlv-{awb}-{action}-{digest}"


def _parse_retry_after(header_value: str | None) -> float | None:
    """Parse HTTP `Retry-After` header (seconds or HTTP-date) into delay seconds."""
    if not header_value:
        return None
    raw = header_value.strip()
    try:
        return max(0.0, float(raw))
    except ValueError:
        pass
    try:
        dt = parsedate_to_datetime(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return max(0.0, (dt - datetime.now(timezone.utc)).total_seconds())
    except (TypeError, ValueError):
        return None


def _parse_error_payload(response: httpx.Response) -> tuple[str | None, str]:
    """Extract `error.code` and `error.message` from TMS error JSON responses."""
    try:
        body = response.json()
    except ValueError:
        return None, response.text.strip() or response.reason_phrase
    if isinstance(body, dict):
        err = body.get("error")
        if isinstance(err, dict):
            return err.get("code"), str(err.get("message") or response.reason_phrase)
        if "message" in body:
            return body.get("code"), str(body["message"])
    return None, response.text.strip() or response.reason_phrase


def _norm(value: str | None) -> str:
    """Normalize text for case/whitespace-insensitive verification comparisons."""
    return " ".join((value or "").strip().lower().split())


def _shipment_to_write_response(
    shipment: ShipmentDetail,
    *,
    idempotency_key: str,
    deduped_via_read: bool,
) -> ShipmentWriteResponse:
    """Build a `ShipmentWriteResponse` from a re-read `ShipmentDetail`."""
    return ShipmentWriteResponse(
        awb=shipment.awb,
        status=shipment.status,
        next_attempt=shipment.next_attempt,
        address=shipment.address,
        payment_mode=shipment.payment_mode,
        payment_link=shipment.payment_link,
        opted_out=shipment.opted_out,
        deduped_via_read=deduped_via_read,
        idempotency_key=idempotency_key,
    )


# ---------------------------------------------------------------------------
# TMS Client
# ---------------------------------------------------------------------------


class TMSClient:
    """Resilient, multi-tenant HTTP client for Dellivery's TMS API."""

    def __init__(
        self,
        base_url: str | None = None,
        default_api_key: str | None = None,
        *,
        max_rpm: int = DEFAULT_MAX_RPM,
        timeout_seconds: float = 15.0,
        max_retries: int = 5,
        base_backoff_seconds: float = 0.5,
        max_backoff_seconds: float = 16.0,
        jitter_ratio: float = 0.25,
        rate_limiter: PerKeyRateLimiter | None = None,
        transport: httpx.BaseTransport | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        rng_fn: Callable[[], float] = random.random,
    ) -> None:
        self.base_url = (base_url or os.getenv("TMS_BASE_URL") or DEFAULT_TMS_BASE_URL).rstrip("/")
        self.default_api_key = default_api_key if default_api_key is not None else os.getenv("TMS_API_KEY")
        self.max_retries = max_retries
        self.base_backoff_seconds = base_backoff_seconds
        self.max_backoff_seconds = max_backoff_seconds
        self.jitter_ratio = jitter_ratio
        self._sleep_fn = sleep_fn
        self._rng_fn = rng_fn

        if rate_limiter is not None:
            self._rate_limiter = rate_limiter
        elif max_rpm == DEFAULT_MAX_RPM:
            self._rate_limiter = _SHARED_RATE_LIMITER
        else:
            self._rate_limiter = PerKeyRateLimiter(max_rpm=max_rpm)

        self._client = httpx.Client(
            base_url=self.base_url,
            timeout=timeout_seconds,
            transport=transport,
        )

    def __enter__(self) -> TMSClient:
        return self

    def __exit__(self, _exc_type: Any, _exc: Any, _tb: Any) -> None:
        self.close()

    def close(self) -> None:
        """Close the underlying HTTP connection pool."""
        self._client.close()

    def _resolve_api_key(self, api_key: str | None, *, required: bool = True) -> str | None:
        key = (api_key or self.default_api_key or "").strip()
        if required and not key:
            raise ValueError("tms_api_key is required (pass api_key or set TMS_API_KEY)")
        return key or None

    def _backoff_delay(self, attempt: int, retry_after: float | None = None) -> float:
        exp_delay = min(self.max_backoff_seconds, self.base_backoff_seconds * (2**attempt))
        jitter = exp_delay * self.jitter_ratio * self._rng_fn()
        computed = exp_delay + jitter
        if retry_after is not None:
            return max(retry_after, computed)
        return computed

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        extra_headers: dict[str, str] | None = None,
        api_key: str | None = None,
        auth_required: bool = True,
    ) -> dict[str, Any]:
        """Execute a GET (or non-idempotent-guarded) request with rate limiting and retries."""
        resolved_key = self._resolve_api_key(api_key, required=auth_required)
        headers: dict[str, str] = {"Accept": "application/json"}
        if resolved_key:
            headers["Authorization"] = f"Bearer {resolved_key}"
        if extra_headers:
            headers.update(extra_headers)

        last_status: int | None = None
        last_error: str = ""

        for attempt in range(self.max_retries + 1):
            if resolved_key:
                self._rate_limiter.acquire(resolved_key)
            try:
                response = self._client.request(
                    method,
                    path,
                    params=params,
                    json=json_body,
                    headers=headers,
                )
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_error = f"{type(exc).__name__}: {exc}"
                if attempt >= self.max_retries:
                    break
                delay = self._backoff_delay(attempt)
                logger.warning(
                    "TMS transport error on %s %s (attempt %d/%d): %s; retrying in %.2fs",
                    method,
                    path,
                    attempt + 1,
                    self.max_retries + 1,
                    type(exc).__name__,
                    delay,
                )
                self._sleep_fn(delay)
                continue

            if 200 <= response.status_code < 300:
                return response.json() if response.content else {}

            last_status = response.status_code
            err_code, err_msg = _parse_error_payload(response)
            last_error = f"HTTP {response.status_code} ({err_code}): {err_msg}"

            if response.status_code == 429 or response.status_code >= 500:
                if attempt >= self.max_retries:
                    break
                retry_after = (
                    _parse_retry_after(response.headers.get("Retry-After"))
                    if response.status_code == 429
                    else None
                )
                delay = self._backoff_delay(attempt, retry_after=retry_after)
                logger.warning(
                    "TMS HTTP %d on %s %s (attempt %d/%d); retrying in %.2fs",
                    response.status_code,
                    method,
                    path,
                    attempt + 1,
                    self.max_retries + 1,
                    delay,
                )
                self._sleep_fn(delay)
                continue

            raise TMSClientError(
                status_code=response.status_code,
                message=err_msg,
                error_code=err_code,
                payload=response.json() if _is_json(response) else None,
            )

        raise TMSRetryExhaustedError(
            f"TMS {method} {path} failed after {self.max_retries + 1} attempts: {last_error}",
            last_status_code=last_status,
        )

    def _idempotent_write(
        self,
        *,
        awb: str,
        action: str,
        path: str,
        payload: dict[str, Any],
        verify_fn: Callable[[ShipmentDetail], bool],
        idempotency_key: str | None = None,
        api_key: str | None = None,
    ) -> ShipmentWriteResponse:
        """Execute a TMS write with Idempotency-Key + Read-Before-Retry safety.

        If a POST returns 5xx or fails with a timeout/transport error, the server
        may already have committed the mutation. Before issuing any retry POST,
        we re-read `GET /v1/shipments/{awb}`. If `verify_fn(shipment)` confirms
        the mutation landed, we return immediately without sending a duplicate write.
        """
        resolved_key = self._resolve_api_key(api_key, required=True)
        assert resolved_key is not None
        idem_key = idempotency_key or build_idempotency_key(awb, action, payload)
        headers = {
            "Accept": "application/json",
            "Authorization": f"Bearer {resolved_key}",
            "Idempotency-Key": idem_key,
        }

        last_status: int | None = None
        last_error: str = ""

        for attempt in range(self.max_retries + 1):
            self._rate_limiter.acquire(resolved_key)
            ambiguous_outcome = False
            retry_after: float | None = None

            try:
                response = self._client.post(path, json=payload, headers=headers)
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                ambiguous_outcome = True
                last_error = f"{type(exc).__name__}: {exc}"
                logger.warning(
                    "TMS write transport error on %s (%s, attempt %d/%d): %s — checking shipment before retry",
                    path,
                    action,
                    attempt + 1,
                    self.max_retries + 1,
                    type(exc).__name__,
                )
            else:
                if 200 <= response.status_code < 300:
                    data = response.json() if response.content else {}
                    result = ShipmentWriteResponse.model_validate(data)
                    result.idempotency_key = idem_key
                    result.deduped_via_read = False
                    return result

                last_status = response.status_code
                err_code, err_msg = _parse_error_payload(response)
                last_error = f"HTTP {response.status_code} ({err_code}): {err_msg}"

                if response.status_code == 429:
                    # 429 rejects before mutation; safe to retry after Retry-After.
                    retry_after = _parse_retry_after(response.headers.get("Retry-After"))
                elif response.status_code >= 500:
                    ambiguous_outcome = True
                else:
                    raise TMSClientError(
                        status_code=response.status_code,
                        message=err_msg,
                        error_code=err_code,
                        payload=response.json() if _is_json(response) else None,
                    )

            if ambiguous_outcome:
                # CRITICAL INVARIANT: Never retry a possibly-committed write without
                # verifying live shipment state first.
                shipment = self.get_shipment(awb, api_key=resolved_key)
                if verify_fn(shipment):
                    logger.info(
                        "TMS write %s for AWB %s confirmed via read-before-retry; skipping duplicate POST",
                        action,
                        awb,
                    )
                    return _shipment_to_write_response(
                        shipment,
                        idempotency_key=idem_key,
                        deduped_via_read=True,
                    )

            if attempt >= self.max_retries:
                break

            delay = self._backoff_delay(attempt, retry_after=retry_after)
            logger.warning(
                "Retrying TMS write %s for AWB %s in %.2fs (attempt %d/%d)",
                action,
                awb,
                delay,
                attempt + 2,
                self.max_retries + 1,
            )
            self._sleep_fn(delay)

        raise TMSRetryExhaustedError(
            f"TMS write {path} ({action}) failed after {self.max_retries + 1} attempts: {last_error}",
            last_status_code=last_status,
        )

    # -----------------------------------------------------------------------
    # Sandbox provisioning helpers
    # -----------------------------------------------------------------------

    def create_sandbox_tenant(self, name: str) -> SandboxTenantResponse:
        """POST /v1/sandbox/tenants — provision an isolated sandbox tenant & key."""
        data = self._request(
            "POST",
            "/v1/sandbox/tenants",
            json_body={"name": name},
            auth_required=False,
        )
        return SandboxTenantResponse.model_validate(data)

    def create_sandbox_ndr(
        self,
        *,
        reason_code: str,
        language: str | None = None,
        customer_name: str | None = None,
        api_key: str | None = None,
    ) -> NDREvent:
        """POST /v1/sandbox/ndr — create a fresh NDR event for live testing."""
        body: dict[str, Any] = {"reason_code": reason_code}
        if language is not None:
            body["language"] = language
        if customer_name is not None:
            body["customer_name"] = customer_name
        data = self._request("POST", "/v1/sandbox/ndr", json_body=body, api_key=api_key)
        return NDREvent.model_validate(data)

    # -----------------------------------------------------------------------
    # Read endpoints
    # -----------------------------------------------------------------------

    def get_ndr_page(
        self,
        *,
        status: Literal["open", "closed"] | None = "open",
        awb: str | None = None,
        page: int = 1,
        per_page: int = 50,
        api_key: str | None = None,
    ) -> NDRPage:
        """GET /v1/ndr — fetch a single page of NDR events."""
        params: dict[str, Any] = {"page": page, "per_page": per_page}
        if awb is not None:
            params["awb"] = awb
        elif status is not None:
            params["status"] = status
        data = self._request("GET", "/v1/ndr", params=params, api_key=api_key)
        return NDRPage.model_validate(data)

    def iter_ndr_events(
        self,
        *,
        status: Literal["open", "closed"] | None = "open",
        per_page: int = 50,
        max_pages: int = 200,
        api_key: str | None = None,
    ) -> Iterator[NDREvent]:
        """Yield NDR events across all pages until `next_page` is null."""
        page = 1
        seen_pages: set[int] = set()

        while page is not None and len(seen_pages) < max_pages:
            if page in seen_pages:
                logger.warning("Stopping NDR pagination due to repeated page number %d", page)
                break
            seen_pages.add(page)

            result = self.get_ndr_page(
                status=status,
                page=page,
                per_page=per_page,
                api_key=api_key,
            )
            yield from result.data
            page = result.next_page

    def list_ndr_events(
        self,
        *,
        status: Literal["open", "closed"] | None = "open",
        per_page: int = 50,
        max_pages: int = 200,
        api_key: str | None = None,
    ) -> list[NDREvent]:
        """Fetch all paginated NDR events matching `status` into a single list."""
        return list(
            self.iter_ndr_events(
                status=status,
                per_page=per_page,
                max_pages=max_pages,
                api_key=api_key,
            )
        )

    def get_ndr_by_awb(self, awb: str, *, api_key: str | None = None) -> NDREvent | None:
        """GET /v1/ndr?awb={awb} — return the matching NDR event or None."""
        result = self.get_ndr_page(status=None, awb=awb, page=1, per_page=1, api_key=api_key)
        return result.data[0] if result.data else None

    def get_shipment(self, awb: str, *, api_key: str | None = None) -> ShipmentDetail:
        """GET /v1/shipments/{awb} — fetch shipment status, address, and timeline."""
        data = self._request("GET", f"/v1/shipments/{awb}", api_key=api_key)
        return ShipmentDetail.model_validate(data)

    def check_pincode(self, pincode: str, *, api_key: str | None = None) -> PincodeCheckResponse:
        """GET /v1/pincodes/{pincode} — validate format & serviceability."""
        data = self._request("GET", f"/v1/pincodes/{pincode}", api_key=api_key)
        return PincodeCheckResponse.model_validate(data)

    # -----------------------------------------------------------------------
    # Write endpoints (all guarded by Idempotency-Key + Read-Before-Retry)
    # -----------------------------------------------------------------------

    def schedule_reattempt(
        self,
        awb: str,
        *,
        delivery_date: str,
        slot: DeliverySlot,
        note: str = "",
        idempotency_key: str | None = None,
        api_key: str | None = None,
    ) -> ShipmentWriteResponse:
        """POST /v1/shipments/{awb}/reattempt — schedule a courier re-attempt."""
        if slot not in VALID_SLOTS:
            raise ValueError(f"Invalid slot {slot!r}; expected one of {sorted(VALID_SLOTS)}")

        payload = {"date": delivery_date, "slot": slot, "note": note}

        def _is_scheduled(shipment: ShipmentDetail) -> bool:
            return (
                shipment.status == "REATTEMPT_SCHEDULED"
                and shipment.next_attempt is not None
                and shipment.next_attempt.date == delivery_date
                and shipment.next_attempt.slot == slot
            )

        return self._idempotent_write(
            awb=awb,
            action="reattempt",
            path=f"/v1/shipments/{awb}/reattempt",
            payload=payload,
            verify_fn=_is_scheduled,
            idempotency_key=idempotency_key,
            api_key=api_key,
        )

    def update_address(
        self,
        awb: str,
        *,
        line1: str,
        landmark: str,
        city: str,
        pincode: str,
        idempotency_key: str | None = None,
        api_key: str | None = None,
    ) -> ShipmentWriteResponse:
        """POST /v1/shipments/{awb}/address — update shipment delivery address."""
        payload = {
            "line1": line1,
            "landmark": landmark,
            "city": city,
            "pincode": pincode,
        }

        def _is_address_updated(shipment: ShipmentDetail) -> bool:
            addr = shipment.address
            return (
                _norm(addr.line1) == _norm(line1)
                and _norm(addr.pincode) == _norm(pincode)
                and _norm(addr.city) == _norm(city)
                and (not landmark or _norm(addr.landmark) == _norm(landmark))
            )

        return self._idempotent_write(
            awb=awb,
            action="address",
            path=f"/v1/shipments/{awb}/address",
            payload=payload,
            verify_fn=_is_address_updated,
            idempotency_key=idempotency_key,
            api_key=api_key,
        )

    def switch_to_prepaid(
        self,
        awb: str,
        *,
        idempotency_key: str | None = None,
        api_key: str | None = None,
    ) -> ShipmentWriteResponse:
        """POST /v1/shipments/{awb}/payment-mode — switch COD shipment to prepaid."""
        payload = {"mode": "prepaid"}

        def _is_prepaid(shipment: ShipmentDetail) -> bool:
            return shipment.payment_mode.upper() in {"PREPAID_PENDING", "PREPAID"}

        return self._idempotent_write(
            awb=awb,
            action="payment-mode",
            path=f"/v1/shipments/{awb}/payment-mode",
            payload=payload,
            verify_fn=_is_prepaid,
            idempotency_key=idempotency_key,
            api_key=api_key,
        )

    def confirm_rto(
        self,
        awb: str,
        *,
        reason: str,
        idempotency_key: str | None = None,
        api_key: str | None = None,
    ) -> ShipmentWriteResponse:
        """POST /v1/shipments/{awb}/rto — mark shipment confirmed for return-to-origin."""
        payload = {"reason": reason}

        def _is_rto(shipment: ShipmentDetail) -> bool:
            return shipment.status == "RTO_CONFIRMED"

        return self._idempotent_write(
            awb=awb,
            action="rto",
            path=f"/v1/shipments/{awb}/rto",
            payload=payload,
            verify_fn=_is_rto,
            idempotency_key=idempotency_key,
            api_key=api_key,
        )

    def opt_out(
        self,
        awb: str,
        *,
        idempotency_key: str | None = None,
        api_key: str | None = None,
    ) -> ShipmentWriteResponse:
        """POST /v1/shipments/{awb}/opt-out — record STOP opt-out on the shipment."""
        payload: dict[str, Any] = {}

        def _is_opted_out(shipment: ShipmentDetail) -> bool:
            return shipment.opted_out is True

        return self._idempotent_write(
            awb=awb,
            action="opt-out",
            path=f"/v1/shipments/{awb}/opt-out",
            payload=payload,
            verify_fn=_is_opted_out,
            idempotency_key=idempotency_key,
            api_key=api_key,
        )

    def register_webhook(self, url: str, *, api_key: str | None = None) -> dict[str, Any]:
        """POST /v1/webhooks — subscribe a URL to `ndr.created` events."""
        return self._request("POST", "/v1/webhooks", json_body={"url": url}, api_key=api_key)


def _is_json(response: httpx.Response) -> bool:
    ctype = response.headers.get("content-type", "")
    return "application/json" in ctype.lower()
