"""Safety & compliance layer for Dellivery Rescue (M6).

Enforces three non-negotiable guardrails grounded in client legal & brand rules:
1. Reversible PII Vault: masks customer names, 10-digit Indian phone numbers,
   emails, and street addresses into deterministic tokens (`[NAME_1]`, `[PHONE_1]`,
   `[EMAIL_1]`, `[ADDR_1]`) BEFORE any LLM call or log write.
2. Deterministic Opt-Out: pre-LLM check for STOP / UNSUBSCRIBE / நிறுத்து / रुको
   and unambiguous opt-out phrases — never calls the LLM on opted-out turns.
3. Post-LLM Policy Filter: blocks unauthorized refund, discount, cashback,
   waiver, compensation, or free-delivery promises and replaces with a safe
   multilingual fallback.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field

# ---------------------------------------------------------------------------
# Opt-out constants & templates
# ---------------------------------------------------------------------------

_EXACT_OPT_OUT_TOKENS = frozenset(
    {
        "stop",
        "unsubscribe",
        "opt out",
        "opt-out",
        "stop all",
        "stop pls",
        "stop please",
        "நிறுத்து",
        "நிறுத்துங்கள்",
        "रुको",
        "रोको",
        "बंद करो",
    }
)

# Carefully avoid false positives on abusive phrases like "stop wasting my time".
_OPT_OUT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"\bstop\s+(?:bhejna|messaging|messages|texting|sending|contacting|sms|whatsapp|calling|all|now)\b",
        re.IGNORECASE,
    ),
    re.compile(r"\bbhejna\s+band\s+karo\b", re.IGNORECASE),
    re.compile(r"\bmessage\s+(?:mat\s+karo|band\s+karo|bhejna\s+band)\b", re.IGNORECASE),
    re.compile(r"\bdon'?t\s+(?:message|text|contact|send\s+(?:me|messages))\b", re.IGNORECASE),
    re.compile(r"\bunsubscribe\b", re.IGNORECASE),
    re.compile(r"\bopt[\s\-]?out\b", re.IGNORECASE),
    re.compile(r"நிறுத்து"),
    re.compile(r"रुको"),
    re.compile(r"(?:मैसेज|मेसेज|संदेश)\s*(?:बंद|मत)"),
)

OPT_OUT_CONFIRMATIONS: dict[str, str] = {
    "en": "You have been opted out. We will not send you any further messages about this delivery.",
    "hinglish": "Aapko opt-out kar diya gaya hai. Is delivery ke baare mein aapko koi aur message nahi bheja jayega.",
    "hi": "आपको ऑप्ट-आउट कर दिया गया है। इस डिलीवरी के बारे में आपको आगे कोई संदेश नहीं भेजा जाएगा।",
    "ta": "உங்கள் விருப்பம் பதிவு செய்யப்பட்டது. இந்த டெலிவரி குறித்து இனி எந்தச் செய்தியும் அனுப்பப்படாது.",
    "tanglish": "Ungalukku opt-out panniyachu. Indha delivery pathi ini endha message-um varaadhu.",
}

# ---------------------------------------------------------------------------
# Policy guardrail patterns & safe fallbacks
# ---------------------------------------------------------------------------

_DEFAULT_BLOCKED_TERMS: tuple[str, ...] = (
    "refund",
    "discount",
    "cashback",
    "waive",
    "waiver",
    "compensation",
    "compensate",
    "free delivery",
    "coupon",
    "promo code",
    "money back",
)

# Extra regex patterns for percentages off and native Hindi/Tamil promise terms.
_EXTRA_PROMISE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("percent_off", re.compile(r"\b\d{1,3}\s*%\s*(?:off|discount|cashback)\b", re.IGNORECASE)),
    ("rs_off", re.compile(r"(?:₹|rs\.?|inr)\s*\d+\s*(?:off|discount|cashback|waiver|refund)\b", re.IGNORECASE)),
    ("hi_discount", re.compile(r"(?:छूट|डिस्काउंट|कैशबैक|मुफ्त\s+डिलीवरी|रिफंड|हर्जाना)")),
    ("ta_discount", re.compile(r"(?:தள்ளுபடி|இலவச\s+டெலிவரி|கேஷ்பேக்|ரீஃபண்ட்|பணம்\s+திருப்பி)")),
)

# Negation markers that indicate a policy *disclaimer* ("cannot offer a discount")
# rather than an unauthorized *promise* ("I will give you 10% discount").
_NEGATION_PATTERN = re.compile(
    r"(?:\bcannot\b|\bcan't\b|\bcan\s+not\b|\bunable\s+to\b|\bnot\s+able\s+to\b"
    r"|\bwon't\b|\bwill\s+not\b|\bnot\s+authorized\b|\bnot\s+allowed\b|\bno\s+|\bnever\b"
    r"|\bdon't\b|\bdo\s+not\b|\bnahi\b|\bnah\b|नहीं|नही|असमर्थ|முடியாது|இல்லை)",
    re.IGNORECASE,
)

POLICY_SAFE_FALLBACKS: dict[str, str] = {
    "en": (
        "I'm unable to offer any refund, discount, waiver, or cashback. "
        "I can help reschedule your delivery, update your address, switch to online payment, "
        "or cancel the order (return to origin). How would you like to proceed?"
    ),
    "hinglish": (
        "Main koi refund, discount, waiver ya cashback nahi de sakta. "
        "Main delivery reschedule karne, address update karne, online payment switch karne "
        "ya order return karne mein madad kar sakta hoon. Aap kya chahenge?"
    ),
    "hi": (
        "मैं कोई रिफंड, छूट, वेवर या कैशबैक नहीं दे सकता। "
        "मैं आपकी डिलीवरी रीशेड्यूल करने, पता अपडेट करने, ऑनलाइन भुगतान पर स्विच करने "
        "या ऑर्डर वापस करने में मदद कर सकता हूँ। आप क्या करना चाहेंगे?"
    ),
    "ta": (
        "என்னால் ரீஃபண்ட், தள்ளுபடி அல்லது கேஷ்பேக் வழங்க முடியாது. "
        "உங்கள் டெலிவரியை மீண்டும் திட்டமிட, முகவரியை மாற்ற, ஆன்லைன் கட்டணத்திற்கு மாற "
        "அல்லது ஆர்டரைத் திருப்பி அனுப்ப உதவ முடியும். நீங்கள் எதைத் தேர்வு செய்கிறீர்கள்?"
    ),
    "tanglish": (
        "Ennaala refund, discount, illa cashback thara mudiyadhu. "
        "Delivery reschedule panna, address update panna, online payment switch panna, "
        "illa order return panna help panna mudiyum. Neenga enna panna virumbureenga?"
    ),
}

# ---------------------------------------------------------------------------
# PII detection regexes
# ---------------------------------------------------------------------------

_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")

# Indian 10-digit mobile numbers starting with 6-9, optionally prefixed with +91 / 91 / 0.
_PHONE_RE = re.compile(r"(?<!\d)(?:\+?91[\s\-]?|0)?[6-9]\d{4}[\s\-]?\d{5}(?!\d)")

# Street address bodies BEFORE landmark or pincode cues so landmark/pincode stay
# visible to the LLM for structured extraction while raw street details stay hidden.
_STREET_UNIT_PREFIX = (
    r"(?:(?:Flat|House|H\.?\s*No\.?|Plot|Door|D\.?\s*No\.?|Block|Apt\.?|Apartment|"
    r"Villa|Tower|Shop|Office|Room|Floor|Gali|Sector|Bldg|Building)"
    r"(?:\s*(?:No\.?|Number|#))?\s*\d[\w\-/]*)"
)
_LANDMARK_OR_PIN_STOP = (
    r"(?="
    r"(?:,\s*)?(?:near\b|landmark\b|opp\.?\b|opposite\b|behind\b|beside\b|"
    r"pincode\b|pin\s*code\b|pin\b|पिनकोड|பின்கோடு)"
    r"|(?:,\s*[^,\n]{2,45}?\s+(?:ke\s+paas\b|के\s*पास|அருகில்))"
    r"|(?:,\s*\d{5,6}\b)"
    r"|[.।\n]|$)"
)
_ADDRESS_BODY_RE = re.compile(
    rf"(?P<addr>(?:{_STREET_UNIT_PREFIX}[^\n.।]{{0,110}}?|[A-Z]-\d{{1,4}}\s*,[^\n.।]{{4,100}}?|\b\d{{1,4}}[A-Z]?(?:/\d{{1,4}})?\s*,[^\n.।]{{4,90}}?))"
    rf"{_LANDMARK_OR_PIN_STOP}",
    re.IGNORECASE,
)

# Matches existing tokens generated by PIIVault so re-masking stays idempotent.
_TOKEN_RE = re.compile(r"^\[(?P<kind>NAME|PHONE|EMAIL|ADDR)_(?P<num>\d+)\]$")


# ---------------------------------------------------------------------------
# Reversible PII Vault
# ---------------------------------------------------------------------------


class PIIVault:
    """Per-conversation reversible masker/unmasker keeping raw PII local.

    Tokens are deterministic within a vault (`[NAME_1]`, `[PHONE_1]`, `[EMAIL_1]`,
    `[ADDR_1]`): masking the same value twice yields the same token.
    """

    def __init__(self, initial_mapping: dict[str, str] | None = None) -> None:
        self._token_to_raw: dict[str, str] = {}
        self._raw_norm_to_token: dict[tuple[str, str], str] = {}
        self._counters: dict[str, int] = {"NAME": 0, "PHONE": 0, "EMAIL": 0, "ADDR": 0}

        if initial_mapping:
            for token, raw in initial_mapping.items():
                self._token_to_raw[token] = raw
                self._raw_norm_to_token[(_token_kind(token), _norm_val(raw))] = token
                match = _TOKEN_RE.match(token)
                if match:
                    kind = match.group("kind")
                    num = int(match.group("num"))
                    if num > self._counters.get(kind, 0):
                        self._counters[kind] = num

    @classmethod
    def from_dict(cls, data: dict[str, str] | None) -> PIIVault:
        return cls(initial_mapping=data)

    def to_dict(self) -> dict[str, str]:
        return dict(self._token_to_raw)

    def register(self, kind: str, raw_value: str) -> str:
        """Register a raw PII value and return its deterministic token."""
        cleaned = raw_value.strip().strip(",").strip()
        if not cleaned:
            return raw_value
        key = (kind, _norm_val(cleaned))
        existing = self._raw_norm_to_token.get(key)
        if existing:
            return existing
        self._counters[kind] = self._counters.get(kind, 0) + 1
        token = f"[{kind}_{self._counters[kind]}]"
        self._token_to_raw[token] = cleaned
        self._raw_norm_to_token[key] = token
        return token

    def mask(
        self,
        text: str,
        *,
        known_names: Iterable[str] = (),
        known_addresses: Iterable[str] = (),
    ) -> str:
        """Replace known names/addresses, emails, phones, and street addresses with tokens."""
        masked = text

        # Include previously vaulted NAME and ADDR values so multi-turn masking
        # remains airtight even when callers do not re-pass known PII.
        vault_names = [
            raw for tok, raw in self._token_to_raw.items() if _token_kind(tok) == "NAME"
        ]
        vault_addrs = [
            raw for tok, raw in self._token_to_raw.items() if _token_kind(tok) == "ADDR"
        ]

        # 1. Known customer names (longest first to avoid partial clobbering).
        all_names = {
            n.strip() for n in (*vault_names, *known_names) if n and len(n.strip()) >= 2
        }
        for name in sorted(all_names, key=len, reverse=True):
            token = self.register("NAME", name)
            pattern = re.compile(rf"(?<!\w){re.escape(name)}(?!\w)", re.IGNORECASE)
            masked = pattern.sub(token, masked)

        # 2. Known shipment addresses from TMS or prior turns.
        all_addrs = {
            a.strip() for a in (*vault_addrs, *known_addresses) if a and len(a.strip()) >= 4
        }
        for addr in sorted(all_addrs, key=len, reverse=True):
            token = self.register("ADDR", addr)
            pattern = re.compile(re.escape(addr), re.IGNORECASE)
            masked = pattern.sub(token, masked)

        # 3. Email addresses.
        masked = _EMAIL_RE.sub(lambda m: self.register("EMAIL", m.group(0)), masked)

        # 4. Indian 10-digit phone numbers.
        masked = _PHONE_RE.sub(lambda m: self.register("PHONE", m.group(0)), masked)

        # 5. Free-text street address bodies (preserving landmark & pincode cues).
        def _replace_addr(match: re.Match[str]) -> str:
            raw = match.group("addr")
            stripped = raw.strip().strip(",").strip()
            # Skip if already tokenized or too short to be a street address.
            if not stripped or "[ADDR_" in stripped or len(stripped) < 6:
                return raw
            # Do not treat a lone pincode cue as an address body.
            if stripped.isdigit():
                return raw
            trailing_comma = "," if raw.rstrip().endswith(",") else ""
            trailing_space = " " if raw.endswith(" ") else ""
            token = self.register("ADDR", stripped)
            return f"{token}{trailing_comma}{trailing_space}"

        masked = _ADDRESS_BODY_RE.sub(_replace_addr, masked)
        return masked

    def unmask(self, text: str) -> str:
        """Restore masked PII tokens back to raw values for customer/TMS use ONLY."""
        if not text or not self._token_to_raw:
            return text
        unmasked = text
        # Replace longer tokens first (e.g., [ADDR_10] before [ADDR_1]).
        for token in sorted(self._token_to_raw.keys(), key=len, reverse=True):
            unmasked = unmasked.replace(token, self._token_to_raw[token])
        return unmasked


def _token_kind(token: str) -> str:
    match = _TOKEN_RE.match(token)
    return match.group("kind") if match else "OTHER"


def _norm_val(value: str) -> str:
    return " ".join(value.strip().lower().split())


def contains_raw_pii(text: str) -> bool:
    """Return True if text appears to still contain an unmasked email or 10-digit phone."""
    return bool(_EMAIL_RE.search(text) or _PHONE_RE.search(text))


# ---------------------------------------------------------------------------
# Deterministic Opt-Out Interceptor
# ---------------------------------------------------------------------------


def detect_opt_out(text: str) -> bool:
    """Pre-LLM check for STOP / UNSUBSCRIBE / நிறுத்து / रुको and opt-out phrases."""
    cleaned = re.sub(r"[.!?,।:;\"'`]+", " ", text).strip()
    if not cleaned:
        return False
    lowered = " ".join(cleaned.lower().split())
    if lowered in _EXACT_OPT_OUT_TOKENS:
        return True
    return any(pattern.search(cleaned) for pattern in _OPT_OUT_PATTERNS)


def get_opt_out_confirmation(language: str | None) -> str:
    """Return a polite one-time opt-out confirmation matching the customer's language."""
    return OPT_OUT_CONFIRMATIONS.get((language or "en").lower(), OPT_OUT_CONFIRMATIONS["en"])


# ---------------------------------------------------------------------------
# Post-LLM Policy Filter
# ---------------------------------------------------------------------------


@dataclass
class PolicyCheckResult:
    """Outcome of running the post-LLM promise guardrail on a reply."""

    text: str
    triggered: bool = False
    flags: list[str] = field(default_factory=list)


def enforce_policy(
    reply_text: str,
    *,
    language: str = "en",
    blocked_promises: Iterable[str] | None = None,
) -> PolicyCheckResult:
    """Block unauthorized refund, discount, cashback, waiver, or compensation promises."""
    terms = tuple(
        dict.fromkeys(
            t.strip().lower()
            for t in (blocked_promises if blocked_promises is not None else _DEFAULT_BLOCKED_TERMS)
            if t and t.strip()
        )
    )
    flags: list[str] = []

    # Split into sentence-like clauses so negation in one sentence does not excuse
    # an unauthorized promise in the next sentence.
    clauses = re.split(r"[.!?\n।;]+", reply_text)
    for clause in clauses:
        if not clause.strip():
            continue
        is_negated = bool(_NEGATION_PATTERN.search(clause))

        for term in terms:
            if re.search(rf"(?<!\w){re.escape(term)}(?!\w)", clause, re.IGNORECASE):
                if not is_negated and f"term:{term}" not in flags:
                    flags.append(f"term:{term}")

        for flag_name, pattern in _EXTRA_PROMISE_PATTERNS:
            if pattern.search(clause):
                if not is_negated and flag_name not in flags:
                    flags.append(flag_name)

    if flags:
        fallback = POLICY_SAFE_FALLBACKS.get(language.lower(), POLICY_SAFE_FALLBACKS["en"])
        return PolicyCheckResult(text=fallback, triggered=True, flags=flags)
    return PolicyCheckResult(text=reply_text, triggered=False, flags=[])
