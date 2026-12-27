"""Multilingual NDR rescue agent, deterministic state machine, and TMS write-back (M3 + M4).

Design highlights:
- Strict state machine:
  INIT -> COLLECTING -> CONFIRMING -> WRITTEN | OPTED_OUT | CLOSED_RTO | ESCALATED_HUMAN
- Reversible PII masking runs BEFORE every LLM call and log write; `store=False`
  prevents third-party retention in Gemini logs.
- Deterministic opt-out interceptor runs pre-LLM; policy promise filter runs post-LLM.
- Mandatory Confirmation Gate: NO TMS write-back executes until the customer
  confirms in CONFIRMING state (except deterministic OPTED_OUT).
- Single-reminder cap via `send_reminder(conversation_id)`.
"""

from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any, Literal, Protocol

from dotenv import load_dotenv
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.models import (
    BrandConfig,
    Conversation,
    ConversationState,
    Message,
    MessageRole,
    TimelineEvent,
)
from backend.pincode import check_pincode as check_postal_pincode
from backend.safety import (
    PIIVault,
    detect_opt_out,
    enforce_policy,
    get_opt_out_confirmation,
)
from backend.session_keys import load_session_key, store_session_key
from backend.tms_client import (
    TMSClient,
    TMSClientError,
    TMSRetryExhaustedError,
    hash_api_key,
)

load_dotenv()

logger = logging.getLogger(__name__)

# India Standard Time (no DST; avoids external tzdata dependency on Windows).
IST = timezone(timedelta(hours=5, minutes=30))
# Default model per current Gemini API SDK guidelines; override via GEMINI_MODEL in .env.
DEFAULT_GEMINI_MODEL = "gemini-3.8-flash"

# Conservative cost estimate for Flash-class tokens (USD->INR @ ~₹86/USD).
_USD_TO_INR = 86.0
_INPUT_USD_PER_MTOK = 0.30
_OUTPUT_USD_PER_MTOK = 2.50

_PIN_EXTRACT_RE = re.compile(r"\b(\d{5,6})\b")

LanguageCode = Literal["en", "hi", "hinglish", "ta", "tanglish"]
ScriptCode = Literal["latin", "devanagari", "tamil"]
IntentCode = Literal[
    "reschedule",
    "update_address",
    "switch_prepaid",
    "confirm",
    "refuse_rto",
    "abuse",
    "off_topic",
    "clarify",
]
SlotCode = Literal["morning", "afternoon", "evening"]


# ---------------------------------------------------------------------------
# Structured LLM extraction contract
# ---------------------------------------------------------------------------


class AgentExtraction(BaseModel):
    """Strict JSON schema returned by Gemini for each masked customer turn."""

    language: LanguageCode = "en"
    script: ScriptCode = "latin"
    intent: IntentCode = "clarify"
    day_offset: int | None = Field(
        default=None,
        description="Relative day offset from today (IST): 0=today, 1=tomorrow/kal/நாளை, 2=day after/parso/நாளை மறுநாள், 3=+3 days.",
    )
    new_date: str | None = Field(default=None, description="Explicit ISO date YYYY-MM-DD if stated.")
    new_slot: SlotCode | None = Field(default=None, description="morning, afternoon, or evening.")
    new_address: str | None = Field(
        default=None,
        description="Street/house address preserving any masked token like [ADDR_1] verbatim.",
    )
    pincode: str | None = Field(default=None, description="Any pincode mentioned (even malformed 5-digit).")
    landmark: str | None = Field(default=None, description="Nearby landmark mentioned.")
    city: str | None = Field(default=None, description="City name if provided.")
    switch_to_prepaid: bool = False
    reply_text: str = Field(
        description=(
            "Polite concise reply STRICTLY matching the customer's detected language and script "
            "(Tamil script for ta, Devanagari for hi, Roman script for en/hinglish/tanglish). "
            "Never promise refunds, discounts, cashback, waivers, or free delivery."
        )
    )


@dataclass
class ExtractionResult:
    """Wrapper bundling parsed extraction output with token usage metadata."""

    extraction: AgentExtraction
    token_usage: dict[str, int] = field(default_factory=dict)


class StructuredExtractor(Protocol):
    """Protocol implemented by GeminiExtractor and test doubles."""

    def extract(
        self,
        *,
        masked_message: str,
        masked_history: list[dict[str, str]],
        context: dict[str, Any],
    ) -> ExtractionResult: ...


class GeminiExtractor:
    """Calls Gemini via the current `google-genai` Interactions API (`store=False`)."""

    def __init__(self, api_key: str | None = None, model: str | None = None) -> None:
        self.api_key = (api_key or os.getenv("GEMINI_API_KEY") or "").strip()
        self.model = (model or os.getenv("GEMINI_MODEL") or DEFAULT_GEMINI_MODEL).strip()
        self._client: Any = None

    def _get_client(self) -> Any:
        if self._client is None:
            if not self.api_key:
                raise RuntimeError("GEMINI_API_KEY is not configured")
            from google import genai

            self._client = genai.Client(api_key=self.api_key)
        return self._client

    def extract(
        self,
        *,
        masked_message: str,
        masked_history: list[dict[str, str]],
        context: dict[str, Any],
    ) -> ExtractionResult:
        client = self._get_client()
        system_instruction = (
            "You are Dellivery's COD NDR rescue assistant. "
            "Extract the customer's structured intent and generate a short, polite reply.\n"
            "Rules:\n"
            "1. Match the customer's EXACT language AND native script: "
            "Tamil script (தமிழ்) for Tamil (`ta`), Devanagari (हिन्दी) for Hindi (`hi`), "
            "Roman script for English (`en`), Hinglish (`hinglish`), and Tanglish (`tanglish`).\n"
            "2. Preserve masked PII tokens like [NAME_1], [ADDR_1], [PHONE_1] verbatim — never invent PII.\n"
            "3. Never promise refunds, discounts, cashback, waivers, compensation, or free delivery.\n"
            "4. If the customer is abusive/angry, set intent='abuse' and reply calmly without arguing.\n"
            "5. If the customer is off-topic (e.g. cricket scores, phone recommendations), set intent='off_topic' "
            "and gently redirect to their delivery.\n"
            "6. If state is CONFIRMING and customer agrees (e.g. 'yes', 'correct', 'haan sahi hai', 'हाँ, सही है', 'ஆம், சரி'), "
            "set intent='confirm'.\n"
            "7. For 'kal'/'tomorrow'/'நாளை' set day_offset=1; for 'parso'/'day after tomorrow'/'நாளை மறுநாள்' set day_offset=2.\n"
            "8. Re-attempts are allowed only on non-Sunday IST dates in allowed_dates with slots morning|afternoon|evening.\n"
            "9. If the customer asks to pay online/UPI, set intent='switch_prepaid' and switch_to_prepaid=true.\n"
            "10. If the customer refuses or says they never ordered it, set intent='refuse_rto'.\n"
            "11. If the customer gives an updated address, extract new_address (keeping [ADDR_1] tokens), landmark, and pincode."
        )

        payload = {
            "context": context,
            "history": masked_history[-8:],
            "latest_customer_message": masked_message,
        }
        interaction = client.interactions.create(
            model=self.model,
            store=False,  # Legal compliance: do not retain NDR chats on third-party servers.
            system_instruction=system_instruction,
            input=json.dumps(payload, ensure_ascii=False),
            response_format={
                "type": "text",
                "mime_type": "application/json",
                "schema": AgentExtraction.model_json_schema(),
            },
        )
        raw_text = interaction.output_text or "{}"
        extraction = AgentExtraction.model_validate_json(raw_text)

        usage_obj = getattr(interaction, "usage", None)
        usage: dict[str, int] = {}
        if usage_obj is not None:
            usage = {
                "input_tokens": int(getattr(usage_obj, "total_input_tokens", 0) or getattr(usage_obj, "input_tokens", 0) or 0),
                "output_tokens": int(getattr(usage_obj, "total_output_tokens", 0) or getattr(usage_obj, "output_tokens", 0) or 0),
            }
        return ExtractionResult(extraction=extraction, token_usage=usage)


# ---------------------------------------------------------------------------
# Multilingual templates & date helpers
# ---------------------------------------------------------------------------

_REASON_OPENINGS: dict[str, dict[str, str]] = {
    "CUSTOMER_NOT_REACHABLE": {
        "en": "Hi, your {brand} COD order ({awb}) couldn't be delivered because you weren't reachable. Reply with your preferred day (today to 3 days ahead, Mon–Sat) and slot (morning, afternoon, or evening) to reschedule.",
        "hinglish": "Namaste, aapka {brand} COD order ({awb}) deliver nahi ho paya kyunki phone reachable nahi tha. Reschedule ke liye pasandeeda din (aaj se 3 din tak, Mon–Sat) aur slot (subah/dopahar/shaam) batayein.",
        "hi": "नमस्ते, आपका {brand} COD ऑर्डर ({awb}) डिलीवर नहीं हो पाया क्योंकि आपसे संपर्क नहीं हो सका। रीशेड्यूल के लिए कृपया दिन (आज से 3 दिन तक, सोम–शनि) और समय (सुबह/दोपहर/शाम) बताएं।",
        "ta": "வணக்கம், உங்களைத் தொடர்பு கொள்ள முடியாததால் உங்கள் {brand} COD ஆர்டர் ({awb}) டெலிவரி செய்யப்படவில்லை. மீண்டும் திட்டமிட விருப்பமான நாள் (இன்று முதல் 3 நாட்கள், திங்கள்–சனி) மற்றும் நேரம் (காலை/மதியம்/மாலை) தெரிவிக்கவும்.",
        "tanglish": "Vanakkam, ungal {brand} COD order ({awb}) deliver panna mudiyala. Reschedule panna day (today to 3 days, Mon–Sat) matrum slot (morning/afternoon/evening) sollunga.",
    },
    "ADDRESS_ISSUE": {
        "en": "Hi, delivery of your {brand} COD order ({awb}) failed due to an address issue. Please share your complete house/flat number, a nearby landmark, and the 6-digit pincode.",
        "hinglish": "Namaste, address issue ki wajah se aapka {brand} COD order ({awb}) deliver nahi ho paya. Kripya house/flat number, landmark, aur 6-digit pincode bhejein.",
        "hi": "नमस्ते, पते में समस्या के कारण आपका {brand} COD ऑर्डर ({awb}) डिलीवर नहीं हो पाया। कृपया मकान/फ्लैट नंबर, नजदीकी लैंडमार्क और 6 अंकों का पिनकोड भेजें।",
        "ta": "வணக்கம், முகவரி சிக்கலால் உங்கள் {brand} COD ஆர்டர் ({awb}) டெலிவரி செய்யப்படவில்லை. தயவுசெய்து வீடு/பிளாட் எண், அருகிலுள்ள அடையாளம் (landmark) மற்றும் 6 இலக்க பின்கோடை அனுப்பவும்.",
        "tanglish": "Vanakkam, address issue naala ungal {brand} COD order ({awb}) deliver aagala. House/flat number, landmark, matrum 6-digit pincode anuppunga.",
    },
    "FUTURE_DELIVERY_REQUESTED": {
        "en": "Hi, as requested, we held your {brand} COD order ({awb}). Which day (today to 3 days ahead, Mon–Sat) and slot (morning, afternoon, or evening) works best for delivery?",
        "hinglish": "Namaste, aapke request ke anusaar {brand} COD order ({awb}) hold kiya gaya hai. Delivery ke liye kaunsa din (aaj se 3 din tak, Mon–Sat) aur slot (subah/dopahar/shaam) theek rahega?",
        "hi": "नमस्ते, आपके अनुरोध पर आपका {brand} COD ऑर्डर ({awb}) रोका गया है। डिलीवरी के लिए कौन-सा दिन (आज से 3 दिन तक, सोम–शनि) और समय (सुबह/दोपहर/शाम) सही रहेगा?",
        "ta": "வணக்கம், உங்கள் கோரிக்கையின் பேரில் {brand} COD ஆர்டர் ({awb}) நிறுத்தி வைக்கப்பட்டுள்ளது. டெலிவரிக்கு எந்த நாள் (இன்று முதல் 3 நாட்கள், திங்கள்–சனி) மற்றும் நேரம் (காலை/மதியம்/மாலை) வசதியாக இருக்கும்?",
        "tanglish": "Vanakkam, ungal {brand} COD order ({awb}) hold-la irukku. Endha day (Mon–Sat) matrum slot (morning/afternoon/evening) convenient-aa irukkum?",
    },
    "COD_NOT_READY": {
        "en": "Hi, your {brand} COD order ({awb}) couldn't be delivered because cash wasn't ready. Would you like to switch to an online payment link, or reschedule for another slot?",
        "hinglish": "Namaste, cash ready na hone ki wajah se aapka {brand} COD order ({awb}) deliver nahi ho paya. Kya aap online payment link par switch karna chahenge ya koi naya slot schedule karein?",
        "hi": "नमस्ते, नकद तैयार न होने के कारण आपका {brand} COD ऑर्डर ({awb}) डिलीवर नहीं हो पाया। क्या आप ऑनलाइन भुगतान लिंक चाहते हैं या डिलीवरी रीशेड्यूल करें?",
        "ta": "வணக்கம், பணம் தயாராக இல்லாததால் உங்கள் {brand} COD ஆர்டர் ({awb}) டெலிவரி செய்யப்படவில்லை. ஆன்லைன் கட்டண இணைப்பிற்கு மாற விரும்புகிறீர்களா அல்லது வேறு நேரத்திற்கு மாற்றலாமா?",
        "tanglish": "Vanakkam, cash ready illaadhadhala ungal {brand} COD order ({awb}) deliver aagala. Online payment link venuma illa reschedule pannalama?",
    },
    "CUSTOMER_REFUSED": {
        "en": "Hi, your {brand} COD order ({awb}) was marked refused at the door. Would you like to reschedule the delivery, or confirm if we should cancel and return it?",
        "hinglish": "Namaste, aapka {brand} COD order ({awb}) refused mark hua hai. Kya aap delivery reschedule karna chahenge, ya order cancel karke return karein?",
        "hi": "नमस्ते, आपका {brand} COD ऑर्डर ({awb}) अस्वीकृत दर्ज हुआ है। क्या आप इसे रीशेड्यूल करना चाहेंगे, या ऑर्डर रद्द करके वापस भेज दें?",
        "ta": "வணக்கம், உங்கள் {brand} COD ஆர்டர் ({awb}) மறுக்கப்பட்டதாகப் பதிவு செய்யப்பட்டுள்ளது. மீண்டும் டெலிவரி செய்யலாமா அல்லது ரத்து செய்து திருப்பி அனுப்பலாமா?",
        "tanglish": "Vanakkam, ungal {brand} COD order ({awb}) refused-nu mark aagirukku. Reschedule pannalama illa cancel panni return pannalama?",
    },
}

_CONFIRM_TEMPLATES: dict[str, dict[str, str]] = {
    "reattempt": {
        "en": "Please confirm: reschedule your delivery to {date} ({slot}). Reply 'Yes' to confirm or share a different slot.",
        "hinglish": "Kripya confirm karein: delivery {date} ({slot}) ke liye reschedule karein? Confirm karne ke liye 'Haan' likhein.",
        "hi": "कृपया पुष्टि करें: क्या आपकी डिलीवरी {date} ({slot}) के लिए रीशेड्यूल कर दें? पुष्टि के लिए 'हाँ' लिखें।",
        "ta": "தயவுசெய்து உறுதிப்படுத்தவும்: உங்கள் டெலிவரியை {date} ({slot}) அன்று மீண்டும் திட்டமிடலாமா? உறுதி செய்ய 'ஆம்' என அனுப்பவும்.",
        "tanglish": "Confirm pannunga: delivery {date} ({slot}) reschedule pannalama? 'Yes' / 'Aam' nu reply pannunga.",
    },
    "address_update": {
        "en": "Please confirm your updated address: {line1}, landmark: {landmark}, {city} - {pincode}. Reply 'Yes' to confirm.",
        "hinglish": "Kripya naya address confirm karein: {line1}, landmark: {landmark}, {city} - {pincode}. Confirm karne ke liye 'Haan' likhein.",
        "hi": "कृपया अपना नया पता पुष्टि करें: {line1}, लैंडमार्क: {landmark}, {city} - {pincode}। पुष्टि के लिए 'हाँ' लिखें।",
        "ta": "உங்கள் புதிய முகவரியை உறுதிப்படுத்தவும்: {line1}, அடையாளம்: {landmark}, {city} - {pincode}. உறுதி செய்ய 'ஆம்' என அனுப்பவும்.",
        "tanglish": "New address confirm pannunga: {line1}, landmark: {landmark}, {city} - {pincode}. 'Yes' nu reply pannunga.",
    },
    "prepaid": {
        "en": "Please confirm: switch order {awb} from COD to online payment? We will send the payment link after confirmation.",
        "hinglish": "Kripya confirm karein: kya order {awb} ko COD se online payment par switch karein? Confirm hone ke baad link bheja jayega.",
        "hi": "कृपया पुष्टि करें: क्या ऑर्डर {awb} को COD से ऑनलाइन भुगतान में बदल दें? पुष्टि के बाद भुगतान लिंक भेजा जाएगा।",
        "ta": "உறுதிப்படுத்தவும்: ஆர்டர் {awb}-ஐ COD-இலிருந்து ஆன்லைன் கட்டணத்திற்கு மாற்றலாமா? உறுதி செய்த பின் கட்டண இணைப்பு அனுப்பப்படும்.",
        "tanglish": "Confirm pannunga: order {awb} COD-lerndhu online payment switch pannalama?",
    },
    "rto": {
        "en": "Please confirm: should we cancel order {awb} and initiate return to origin? Reply 'Yes' to confirm.",
        "hinglish": "Kripya confirm karein: kya hum order {awb} cancel karke return (RTO) shuru karein? Confirm karne ke liye 'Haan' likhein.",
        "hi": "कृपया पुष्टि करें: क्या हम ऑर्डर {awb} रद्द करके वापस भेज दें? पुष्टि के लिए 'हाँ' लिखें।",
        "ta": "உறுதிப்படுத்தவும்: ஆர்டர் {awb}-ஐ ரத்து செய்து திருப்பி அனுப்பலாமா? உறுதி செய்ய 'ஆம்' என அனுப்பவும்.",
        "tanglish": "Confirm pannunga: order {awb} cancel panni return pannalama?",
    },
}

_WRITTEN_TEMPLATES: dict[str, dict[str, str]] = {
    "reattempt": {
        "en": "Done! Your delivery is rescheduled for {date} ({slot}).",
        "hinglish": "Ho gaya! Aapki delivery {date} ({slot}) ke liye reschedule kar di gayi hai.",
        "hi": "हो गया! आपकी डिलीवरी {date} ({slot}) के लिए रीशेड्यूल कर दी गई है।",
        "ta": "முடிந்தது! உங்கள் டெலிவரி {date} ({slot}) அன்று மீண்டும் திட்டமிடப்பட்டுள்ளது.",
        "tanglish": "Done! Ungal delivery {date} ({slot}) reschedule aagirukku.",
    },
    "address_update": {
        "en": "Done! Your delivery address has been updated to {line1}, landmark: {landmark}, {pincode}.",
        "hinglish": "Ho gaya! Aapka delivery address update ho gaya hai: {line1}, landmark: {landmark}, {pincode}.",
        "hi": "हो गया! आपका डिलीवरी पता अपडेट कर दिया गया है: {line1}, लैंडमार्क: {landmark}, {pincode}।",
        "ta": "முடிந்தது! உங்கள் டெலிவரி முகவரி புதுப்பிக்கப்பட்டது: {line1}, அடையாளம்: {landmark}, {pincode}.",
        "tanglish": "Done! Ungal address update aagirukku: {line1}, landmark: {landmark}, {pincode}.",
    },
    "prepaid": {
        "en": "Done! Your order is switched to online payment. Payment link: {payment_link}",
        "hinglish": "Ho gaya! Aapka order online payment par switch ho gaya hai. Payment link: {payment_link}",
        "hi": "हो गया! आपका ऑर्डर ऑनलाइन भुगतान पर स्विच हो गया है। भुगतान लिंक: {payment_link}",
        "ta": "முடிந்தது! உங்கள் ஆர்டர் ஆன்லைன் கட்டணத்திற்கு மாற்றப்பட்டது. கட்டண இணைப்பு: {payment_link}",
        "tanglish": "Done! Online payment switch aagirukku. Payment link: {payment_link}",
    },
    "rto": {
        "en": "Understood. We have cancelled order {awb} and initiated return to origin.",
        "hinglish": "Samajh gaye. Order {awb} cancel karke return (RTO) mark kar diya gaya hai.",
        "hi": "समझ गए। ऑर्डर {awb} रद्द कर दिया गया है और वापसी की प्रक्रिया शुरू हो गई है।",
        "ta": "புரிந்தது. ஆர்டர் {awb} ரத்து செய்யப்பட்டு திருப்பி அனுப்பப் பதிவு செய்யப்பட்டுள்ளது.",
        "tanglish": "Purinjidhu. Order {awb} cancel panni return mark panniyachu.",
    },
}

_REMINDER_TEMPLATES: dict[str, str] = {
    "en": "Gentle reminder regarding your {brand} COD order ({awb}). Please share a preferred slot or updated address, or we'll pass this to our support team.",
    "hinglish": "Ek reminder: aapke {brand} COD order ({awb}) ke liye kripya apna preferred slot ya address share karein, warna hum ise apni team ko hand over kar denge.",
    "hi": "एक अनुस्मारक: आपके {brand} COD ऑर्डर ({awb}) के लिए कृपया अपना पसंदीदा समय या पता बताएं, अन्यथा हम इसे अपनी सहायता टीम को सौंप देंगे।",
    "ta": "நினைவூட்டல்: உங்கள் {brand} COD ஆர்டர் ({awb}) குறித்து விருப்பமான நேரம் அல்லது முகவரியைப் பகிரவும். இல்லையெனில் எங்கள் குழுவிற்கு மாற்றுவோம்.",
    "tanglish": "Oru chinna reminder: ungal {brand} COD order ({awb}) preferred slot illa address share pannunga.",
}

_ABUSE_CLOSE_TEMPLATES: dict[str, str] = {
    "en": "I understand you're frustrated and I'm sorry for the trouble. I'll close this chat now — please reach our ops team at {ops} if you need help.",
    "hinglish": "Aapki pareshani samajh sakta hoon, khed hai. Main yeh chat yahin band kar raha hoon — madad ke liye humari team ({ops}) se sampark karein.",
    "hi": "आपकी परेशानी के लिए खेद है। मैं यह चैट अभी समाप्त कर रहा हूँ — सहायता के लिए हमारी टीम ({ops}) से संपर्क करें।",
    "ta": "உங்களுக்கு ஏற்பட்ட சிரமத்திற்கு வருந்துகிறேன். இந்த உரையாடலை இத்துடன் முடிக்கிறேன் — உதவிக்கு எங்கள் குழுவை ({ops}) தொடர்பு கொள்ளவும்.",
    "tanglish": "Ungal kashtathukku sorry. Indha chat-a inga mudikkiren — help-ku enga team ({ops}) contact pannunga.",
}


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _today_ist() -> date:
    return datetime.now(IST).date()


def allowed_reattempt_dates(base_date: date | None = None, max_days: int = 3, allow_sunday: bool = False) -> list[str]:
    """Return valid ISO delivery dates from today to `today + max_days` (IST)."""
    start = base_date or _today_ist()
    dates: list[str] = []
    for offset in range(max_days + 1):
        d = start + timedelta(days=offset)
        if not allow_sunday and d.weekday() == 6:
            continue
        dates.append(d.isoformat())
    return dates


def resolve_reattempt_date(
    *,
    day_offset: int | None,
    explicit_date: str | None,
    base_date: date | None = None,
    max_days: int = 3,
    allow_sunday: bool = False,
) -> tuple[str | None, str | None]:
    """Resolve an IST delivery date honoring `[today, today+max_days]` and no-Sunday rule.

    Returns `(iso_date, error_code)`.
    """
    start = base_date or _today_ist()
    end = start + timedelta(days=max_days)

    if explicit_date:
        try:
            parsed = date.fromisoformat(explicit_date.strip())
        except ValueError:
            return None, "invalid_date_format"
        if parsed < start or parsed > end:
            return None, "date_out_of_range"
        if not allow_sunday and parsed.weekday() == 6:
            return None, "sunday_not_allowed"
        return parsed.isoformat(), None

    if day_offset is not None:
        if day_offset < 0 or day_offset > max_days:
            return None, "date_out_of_range"
        candidate = start + timedelta(days=day_offset)
        if not allow_sunday and candidate.weekday() == 6:
            # Shift Sunday forward to Monday when within the allowed window; else step back to Saturday.
            if candidate + timedelta(days=1) <= end:
                candidate = candidate + timedelta(days=1)
            else:
                candidate = candidate - timedelta(days=1)
        return candidate.isoformat(), None

    return None, "missing_date"


def _detect_script_hint(text: str) -> ScriptCode:
    if any("\u0B80" <= ch <= "\u0BFF" for ch in text):
        return "tamil"
    if any("\u0900" <= ch <= "\u097F" for ch in text):
        return "devanagari"
    return "latin"


def _estimate_cost_inr(token_usage: dict[str, int]) -> float:
    in_tok = token_usage.get("input_tokens", 0)
    out_tok = token_usage.get("output_tokens", 0)
    usd = (in_tok / 1_000_000) * _INPUT_USD_PER_MTOK + (out_tok / 1_000_000) * _OUTPUT_USD_PER_MTOK
    return round(usd * _USD_TO_INR, 6)


# ---------------------------------------------------------------------------
# Main RescueAgent Orchestrator
# ---------------------------------------------------------------------------


class RescueAgent:
    """Orchestrates NDR rescue conversations, safety guardrails, and TMS writes."""

    def __init__(
        self,
        *,
        tms_client: TMSClient | None = None,
        extractor: StructuredExtractor | None = None,
        pincode_checker: Any = None,
        today_fn: Any = None,
    ) -> None:
        self.tms_client = tms_client or TMSClient()
        self.extractor = extractor or GeminiExtractor()
        self.pincode_checker = pincode_checker or check_postal_pincode
        self.today_fn = today_fn or _today_ist

    # --- Helpers ---

    def _get_brand_config(self, db: Session, brand_name: str) -> BrandConfig | None:
        stmt = select(BrandConfig).where(BrandConfig.brand_name == brand_name, BrandConfig.active.is_(True))
        return db.execute(stmt).scalar_one_or_none()

    def _log_event(
        self,
        db: Session,
        conv: Conversation,
        event_type: str,
        detail: str,
        *,
        actor: str = "agent",
        metadata: dict[str, Any] | None = None,
    ) -> None:
        db.add(
            TimelineEvent(
                conversation_id=conv.id,
                awb=conv.awb,
                event_type=event_type,
                actor=actor,
                detail=detail,
                metadata_json=metadata,
            )
        )

    def _save_agent_reply(
        self,
        db: Session,
        conv: Conversation,
        vault: PIIVault,
        raw_reply: str,
        *,
        brand_config: BrandConfig | None = None,
        token_usage: dict[str, int] | None = None,
        event_type: str = "MESSAGE_SENT",
    ) -> str:
        """Apply post-LLM policy filter, unmask for display, persist Message & timeline."""
        blocked_terms = brand_config.blocked_promises_json if brand_config else None
        policy = enforce_policy(raw_reply, language=conv.language, blocked_promises=blocked_terms)

        if policy.triggered:
            self._log_event(
                db,
                conv,
                "POLICY_GUARDRAIL_TRIGGERED",
                f"Blocked unauthorized promise: {', '.join(policy.flags)}",
                actor="safety_filter",
                metadata={"flags": policy.flags},
            )

        content_masked = policy.text
        content_display = vault.unmask(content_masked)

        if token_usage:
            conv.estimated_cost_inr = (conv.estimated_cost_inr or 0.0) + _estimate_cost_inr(token_usage)

        db.add(
            Message(
                conversation_id=conv.id,
                role=MessageRole.AGENT.value,
                content_masked=content_masked,
                content_display=content_display,
                language=conv.language,
                blocked_by_policy=policy.triggered,
                policy_flags_json=policy.flags or None,
                token_usage_json=token_usage or None,
            )
        )
        self._log_event(db, conv, event_type, content_masked[:240], actor="agent")
        return content_display

    def _render_opening(
        self,
        *,
        reason_code: str,
        brand: str,
        awb: str,
        language: str,
        brand_config: BrandConfig | None,
    ) -> str:
        lang = language if language in {"en", "hi", "hinglish", "ta", "tanglish"} else "en"
        templates = _REASON_OPENINGS.get(reason_code, _REASON_OPENINGS["CUSTOMER_NOT_REACHABLE"])
        template = templates.get(lang, templates["en"])
        text = template.format(brand=brand, awb=awb)
        if brand_config and reason_code == "COD_NOT_READY" and not brand_config.allow_prepaid_switch:
            return _REASON_OPENINGS["CUSTOMER_NOT_REACHABLE"].get(lang, _REASON_OPENINGS["CUSTOMER_NOT_REACHABLE"]["en"]).format(brand=brand, awb=awb)
        return text

    # --- Public entry points ---

    def start_conversation(
        self,
        db: Session,
        *,
        awb: str,
        tms_api_key: str,
    ) -> dict[str, Any]:
        """Initialize an NDR rescue conversation from live TMS data."""
        shipment = self.tms_client.get_shipment(awb, api_key=tms_api_key)
        ndr = self.tms_client.get_ndr_by_awb(awb, api_key=tms_api_key)

        brand_name = (ndr.brand if ndr else None) or shipment.brand or "Dellivery"
        brand_config = self._get_brand_config(db, brand_name)

        reason_code = ndr.reason_code if ndr else "CUSTOMER_NOT_REACHABLE"
        preferred_lang = (
            (ndr.customer.preferred_language if ndr and ndr.customer else None)
            or (brand_config.default_language if brand_config else "en")
            or "en"
        )
        script = "tamil" if preferred_lang == "ta" else ("devanagari" if preferred_lang == "hi" else "latin")

        vault = PIIVault()
        customer_name_masked: str | None = None
        if ndr and ndr.customer and ndr.customer.name:
            customer_name_masked = vault.register("NAME", ndr.customer.name)
        if ndr and ndr.customer and ndr.customer.phone:
            vault.register("PHONE", ndr.customer.phone)
        if shipment.address and shipment.address.line1:
            vault.register("ADDR", shipment.address.line1)

        attempted_at: datetime | None = None
        if ndr and ndr.attempted_at:
            try:
                attempted_at = datetime.fromisoformat(ndr.attempted_at.replace("Z", "+00:00"))
            except ValueError:
                attempted_at = None

        conv = Conversation(
            awb=awb,
            ndr_id=ndr.ndr_id if ndr else None,
            tenant_key_hash=hash_api_key(tms_api_key),
            brand_name=brand_name,
            brand_config_id=brand_config.id if brand_config else None,
            reason_code=reason_code,
            courier_remark=ndr.courier_remark if ndr else None,
            attempt_no=ndr.attempt_no if ndr else None,
            attempted_at=attempted_at,
            payment_mode=shipment.payment_mode,
            cod_amount=shipment.cod_amount,
            language=preferred_lang,
            script=script,
            state=ConversationState.INIT.value,
            control_mode="AI",
            human_takeover=False,
            opted_out=shipment.opted_out,
            pii_vault_json=vault.to_dict(),
            customer_name_masked=customer_name_masked,
            city=shipment.address.city if shipment.address else None,
            pincode=shipment.address.pincode if shipment.address else None,
            items_json=[item.model_dump() for item in ndr.items] if ndr else None,
        )
        db.add(conv)
        db.flush()

        # Store dynamic tenant API key without writing plaintext into SQLite.
        conv.tms_api_key_encrypted = store_session_key(conv.id, tms_api_key)

        self._log_event(
            db,
            conv,
            "NDR_RECEIVED",
            f"Opened rescue for AWB {awb} ({reason_code}, brand={brand_name})",
            actor="tms",
            metadata={"reason_code": reason_code, "attempt_no": conv.attempt_no},
        )

        # If already opted out in TMS, never message the customer.
        if shipment.opted_out:
            conv.state = ConversationState.OPTED_OUT.value
            conv.resolved_action = "opt_out"
            conv.tms_write_status = "skipped"
            conv.resolved_at = _utcnow()
            self._log_event(db, conv, "OPTED_OUT", "Shipment already opted out in TMS; suppressed outreach", actor="system")
            db.commit()
            return {"conversation_id": conv.id, "messages": []}

        opening = self._render_opening(
            reason_code=reason_code,
            brand=brand_name,
            awb=awb,
            language=preferred_lang,
            brand_config=brand_config,
        )
        conv.state = ConversationState.COLLECTING.value
        display_text = self._save_agent_reply(db, conv, vault, opening, brand_config=brand_config)
        conv.pii_vault_json = vault.to_dict()
        db.commit()

        return {"conversation_id": conv.id, "messages": [{"text": display_text}]}

    def handle_customer_message(
        self,
        db: Session,
        *,
        conversation_id: str,
        text: str,
        tms_api_key: str | None = None,
    ) -> dict[str, Any]:
        """Process one customer turn synchronously, including guardrails & TMS write-back."""
        conv = db.get(Conversation, conversation_id)
        if conv is None:
            raise KeyError(f"Conversation {conversation_id} not found")

        brand_config = (
            db.get(BrandConfig, conv.brand_config_id)
            if conv.brand_config_id
            else self._get_brand_config(db, conv.brand_name)
        )
        tenant_key = tms_api_key or load_session_key(conv.id, conv.tms_api_key_encrypted)

        vault = PIIVault.from_dict(conv.pii_vault_json)
        masked_text = vault.mask(text)
        conv.pii_vault_json = vault.to_dict()

        db.add(
            Message(
                conversation_id=conv.id,
                role=MessageRole.CUSTOMER.value,
                content_masked=masked_text,
                content_display=text,
                language=conv.language,
            )
        )
        # Log masked text only — never raw phone numbers or addresses.
        self._log_event(db, conv, "CUSTOMER_REPLIED", masked_text[:240], actor="customer")

        # 1. Human Takeover Lock: never invoke LLM or send automated replies.
        if conv.control_mode == "HUMAN" or conv.human_takeover:
            db.commit()
            return {"messages": []}

        # 2. Already opted out: silence forever.
        if conv.state == ConversationState.OPTED_OUT.value or conv.opted_out:
            db.commit()
            return {"messages": []}

        # 3. Deterministic Pre-LLM Opt-Out Interceptor (STOP / UNSUBSCRIBE / நிறுத்து / रुको).
        if detect_opt_out(text):
            script_hint = _detect_script_hint(text)
            opt_lang = "ta" if script_hint == "tamil" else ("hi" if script_hint == "devanagari" else conv.language)
            conv.language = opt_lang
            conv.script = script_hint
            conv.opted_out = True
            conv.state = ConversationState.OPTED_OUT.value
            conv.resolved_action = "opt_out"
            conv.resolved_at = _utcnow()

            self._log_event(db, conv, "OPTED_OUT", "Deterministic opt-out keyword detected pre-LLM", actor="safety_filter")

            if tenant_key:
                try:
                    write_res = self.tms_client.opt_out(conv.awb, api_key=tenant_key)
                    conv.tms_write_status = "written"
                    conv.tms_idempotency_key = write_res.idempotency_key
                    evt = "TMS_WRITE_DEDUPED" if write_res.deduped_via_read else "TMS_WRITE_SUCCESS"
                    self._log_event(db, conv, evt, f"Recorded opt-out in TMS for {conv.awb}", actor="tms")
                except (TMSClientError, TMSRetryExhaustedError) as exc:
                    conv.tms_write_status = "failed"
                    self._log_event(db, conv, "TMS_WRITE_FAILED", f"Opt-out write failed: {type(exc).__name__}", actor="tms")
            else:
                conv.tms_write_status = "skipped"

            confirmation = get_opt_out_confirmation(opt_lang)
            display = self._save_agent_reply(db, conv, vault, confirmation, brand_config=brand_config)
            db.commit()
            return {"messages": [{"text": display}]}

        # 4. Skip further writes/LLM on already-terminal conversations.
        if conv.state in {
            ConversationState.CLOSED_RTO.value,
            ConversationState.ESCALATED_HUMAN.value,
            ConversationState.WRITTEN.value,
        }:
            db.commit()
            return {"messages": []}

        # 5. Prepare masked history (never pass raw content_display or pii_vault_json!).
        history_rows = (
            db.execute(
                select(Message)
                .where(Message.conversation_id == conv.id)
                .order_by(Message.id)
            )
            .scalars()
            .all()
        )
        # Exclude the just-added latest customer message from prior history.
        masked_history = [
            {"role": row.role, "text": row.content_masked}
            for row in history_rows[:-1]
        ]

        today_ist = self.today_fn()
        max_days = brand_config.allow_reattempt_days if brand_config else 3
        allow_sunday = brand_config.allow_sunday_delivery if brand_config else False
        context = {
            "awb": conv.awb,
            "brand": conv.brand_name,
            "reason_code": conv.reason_code,
            "state": conv.state,
            "city": conv.city,
            "today_ist": today_ist.isoformat(),
            "allowed_dates": allowed_reattempt_dates(today_ist, max_days=max_days, allow_sunday=allow_sunday),
            "allowed_slots": ["morning", "afternoon", "evening"],
            "proposed_action": conv.proposed_action_json,
            "detected_script_hint": _detect_script_hint(text),
            "allow_prepaid_switch": brand_config.allow_prepaid_switch if brand_config else True,
            "allow_address_update": brand_config.allow_address_update if brand_config else True,
        }

        try:
            llm_result = self.extractor.extract(
                masked_message=masked_text,
                masked_history=masked_history,
                context=context,
            )
        except Exception as exc:  # noqa: BLE001 — fail closed to human ops, never hallucinate a write
            logger.exception("LLM extraction failed for conversation %s: %s", conv.id, type(exc).__name__)
            conv.state = ConversationState.ESCALATED_HUMAN.value
            conv.resolved_action = "escalated"
            conv.tms_write_status = "skipped"
            self._log_event(db, conv, "LLM_ERROR", f"Escalated to ops after LLM failure: {type(exc).__name__}", actor="system")
            fallback = "I'm transferring your delivery request to our support team who will follow up shortly."
            display = self._save_agent_reply(db, conv, vault, fallback, brand_config=brand_config)
            db.commit()
            return {"messages": [{"text": display}]}

        ext = llm_result.extraction
        conv.language = ext.language
        conv.script = ext.script

        reply_masked = self._advance_state(
            db,
            conv=conv,
            vault=vault,
            ext=ext,
            raw_customer_text=text,
            brand_config=brand_config,
            tenant_key=tenant_key,
            today_ist=today_ist,
            max_days=max_days,
            allow_sunday=allow_sunday,
        )

        conv.pii_vault_json = vault.to_dict()
        display = self._save_agent_reply(
            db,
            conv,
            vault,
            reply_masked,
            brand_config=brand_config,
            token_usage=llm_result.token_usage,
        )
        db.commit()
        return {"messages": [{"text": display}]}

    def _advance_state(
        self,
        db: Session,
        *,
        conv: Conversation,
        vault: PIIVault,
        ext: AgentExtraction,
        raw_customer_text: str,
        brand_config: BrandConfig | None,
        tenant_key: str | None,
        today_ist: date,
        max_days: int,
        allow_sunday: bool,
    ) -> str:
        """Apply deterministic state machine transitions and Confirmation Gate."""
        lang = conv.language
        intent = ext.intent

        # Abuse -> polite close, NO argument, NO TMS write-back.
        if intent == "abuse":
            ops = (brand_config.ops_contact_info if brand_config and brand_config.ops_contact_info else None) or "Dellivery Support"
            conv.state = ConversationState.ESCALATED_HUMAN.value
            conv.resolved_action = "close_politely"
            conv.tms_write_status = "skipped"
            conv.resolved_at = _utcnow()
            self._log_event(db, conv, "ESCALATED_HUMAN", "Closed politely on abusive message (no TMS write-back)", actor="agent")
            template = _ABUSE_CLOSE_TEMPLATES.get(lang, _ABUSE_CLOSE_TEMPLATES["en"])
            return template.format(ops=ops)

        # Off-topic / clarify -> stay in current state and use policy-checked LLM reply.
        if intent in {"off_topic", "clarify"}:
            # Handle numeric-only pincode correction turns (e.g., "Sorry, 411021 hai")
            # when an address draft is already in progress.
            if conv.proposed_action_json and conv.proposed_action_json.get("type") == "address_update" and not conv.proposed_action_json.get("ready_for_confirm"):
                pin_match = _PIN_EXTRACT_RE.search(raw_customer_text)
                if pin_match:
                    ext = ext.model_copy(update={"intent": "update_address", "pincode": pin_match.group(1)})
                    intent = "update_address"
                else:
                    return ext.reply_text
            else:
                return ext.reply_text

        # Confirmation Gate: ONLY execute TMS write-back when CONFIRMING + ready + confirm intent.
        if intent == "confirm":
            proposal = conv.proposed_action_json or {}
            if conv.state == ConversationState.CONFIRMING.value and proposal.get("ready_for_confirm"):
                return self._execute_confirmed_write(db, conv, vault, proposal, tenant_key)
            return ext.reply_text

        # Refusal / "I never ordered this" -> confirm once before RTO write-back.
        if intent == "refuse_rto":
            conv.proposed_action_json = {"type": "rto", "reason": "customer_refused", "ready_for_confirm": True}
            conv.state = ConversationState.CONFIRMING.value
            self._log_event(db, conv, "CONFIRMATION_REQUESTED", "Awaiting confirmation for RTO", actor="agent")
            return _CONFIRM_TEMPLATES["rto"].get(lang, _CONFIRM_TEMPLATES["rto"]["en"]).format(awb=conv.awb)

        # Switch to prepaid.
        if intent == "switch_prepaid" or ext.switch_to_prepaid:
            if brand_config and not brand_config.allow_prepaid_switch:
                return ext.reply_text
            conv.proposed_action_json = {"type": "prepaid", "ready_for_confirm": True}
            conv.state = ConversationState.CONFIRMING.value
            self._log_event(db, conv, "CONFIRMATION_REQUESTED", "Awaiting confirmation to switch to prepaid", actor="agent")
            return _CONFIRM_TEMPLATES["prepaid"].get(lang, _CONFIRM_TEMPLATES["prepaid"]["en"]).format(awb=conv.awb)

        # Reschedule re-attempt.
        if intent == "reschedule":
            resolved_date, err = resolve_reattempt_date(
                day_offset=ext.day_offset,
                explicit_date=ext.new_date,
                base_date=today_ist,
                max_days=max_days,
                allow_sunday=allow_sunday,
            )
            slot = ext.new_slot
            if err or not resolved_date or not slot:
                conv.state = ConversationState.COLLECTING.value
                valid = ", ".join(allowed_reattempt_dates(today_ist, max_days=max_days, allow_sunday=allow_sunday))
                if err in {"date_out_of_range", "sunday_not_allowed"}:
                    return f"We deliver Mon–Sat on: {valid}. Please choose one of these dates and a slot (morning, afternoon, or evening)."
                return ext.reply_text

            conv.proposed_action_json = {
                "type": "reattempt",
                "date": resolved_date,
                "slot": slot,
                "note": "Confirmed via Dellivery Rescue chat",
                "ready_for_confirm": True,
            }
            conv.state = ConversationState.CONFIRMING.value
            self._log_event(
                db,
                conv,
                "CONFIRMATION_REQUESTED",
                f"Awaiting confirmation for reattempt on {resolved_date} ({slot})",
                actor="agent",
            )
            return _CONFIRM_TEMPLATES["reattempt"].get(lang, _CONFIRM_TEMPLATES["reattempt"]["en"]).format(
                date=resolved_date,
                slot=slot,
            )

        # Update address (validate pincode + landmark before entering CONFIRMING).
        if intent == "update_address":
            if brand_config and not brand_config.allow_address_update:
                return ext.reply_text

            draft = (
                dict(conv.proposed_action_json)
                if conv.proposed_action_json and conv.proposed_action_json.get("type") == "address_update"
                else {"type": "address_update", "ready_for_confirm": False}
            )
            if ext.new_address:
                draft["line1_masked"] = ext.new_address.strip()
            if ext.landmark:
                draft["landmark"] = ext.landmark.strip()
            if ext.city:
                draft["city"] = ext.city.strip()
            if ext.pincode:
                draft["pincode"] = ext.pincode.strip()
            elif not draft.get("pincode"):
                pin_match = _PIN_EXTRACT_RE.search(raw_customer_text)
                if pin_match:
                    draft["pincode"] = pin_match.group(1)

            conv.proposed_action_json = draft

            pin = draft.get("pincode", "")
            if not pin:
                conv.state = ConversationState.COLLECTING.value
                return "Please share a valid 6-digit pincode for the updated address."

            # 1. Postal API + regex validation (bonus module).
            postal_res = self.pincode_checker(pin)
            serviceable = bool(postal_res.get("serviceable"))
            reason = str(postal_res.get("reason") or "")
            city_from_pin = str(postal_res.get("city") or "")

            # 2. TMS courier serviceability check (catches sandbox-unserviceable pincodes).
            if serviceable and tenant_key:
                try:
                    tms_pin = self.tms_client.check_pincode(pin, api_key=tenant_key)
                    if not (tms_pin.valid and tms_pin.serviceable):
                        serviceable = False
                        reason = "tms_not_serviceable"
                except (TMSClientError, TMSRetryExhaustedError) as exc:
                    logger.warning("TMS pincode check failed for %s: %s", pin, type(exc).__name__)

            self._log_event(
                db,
                conv,
                "PINCODE_CHECKED",
                f"Pincode {pin}: serviceable={serviceable} ({reason})",
                actor="agent",
                metadata={"pincode": pin, "serviceable": serviceable, "reason": reason},
            )

            if not serviceable:
                draft.pop("pincode", None)
                draft["ready_for_confirm"] = False
                conv.proposed_action_json = draft
                conv.state = ConversationState.COLLECTING.value
                return f"Sorry, pincode {pin} is not valid or serviceable. Please share a valid 6-digit pincode."

            if city_from_pin and not draft.get("city"):
                draft["city"] = city_from_pin
            if not draft.get("city"):
                draft["city"] = conv.city or ""

            if not draft.get("line1_masked"):
                draft["ready_for_confirm"] = False
                conv.proposed_action_json = draft
                conv.state = ConversationState.COLLECTING.value
                return "Please share your house/flat number and street address."

            if not draft.get("landmark"):
                draft["ready_for_confirm"] = False
                conv.proposed_action_json = draft
                conv.state = ConversationState.COLLECTING.value
                return "Please share a nearby landmark so our courier can locate your address easily."

            draft["ready_for_confirm"] = True
            conv.proposed_action_json = draft
            conv.state = ConversationState.CONFIRMING.value
            self._log_event(
                db,
                conv,
                "CONFIRMATION_REQUESTED",
                f"Awaiting confirmation for address update (pincode {pin})",
                actor="agent",
            )
            return _CONFIRM_TEMPLATES["address_update"].get(lang, _CONFIRM_TEMPLATES["address_update"]["en"]).format(
                line1=draft["line1_masked"],
                landmark=draft["landmark"],
                city=draft["city"],
                pincode=pin,
            )

        return ext.reply_text

    def _execute_confirmed_write(
        self,
        db: Session,
        conv: Conversation,
        vault: PIIVault,
        proposal: dict[str, Any],
        tenant_key: str | None,
    ) -> str:
        """Perform the idempotent TMS write-back after explicit customer confirmation."""
        if not tenant_key:
            conv.state = ConversationState.ESCALATED_HUMAN.value
            conv.tms_write_status = "failed"
            self._log_event(db, conv, "TMS_WRITE_FAILED", "Missing TMS API key; escalated to ops", actor="system")
            return "I've passed your request to our support team to update manually."

        action_type = proposal.get("type")
        lang = conv.language

        try:
            if action_type == "reattempt":
                res = self.tms_client.schedule_reattempt(
                    conv.awb,
                    delivery_date=proposal["date"],
                    slot=proposal["slot"],
                    note=proposal.get("note", ""),
                    api_key=tenant_key,
                )
                reply = _WRITTEN_TEMPLATES["reattempt"].get(lang, _WRITTEN_TEMPLATES["reattempt"]["en"]).format(
                    date=proposal["date"],
                    slot=proposal["slot"],
                )
                conv.state = ConversationState.WRITTEN.value

            elif action_type == "address_update":
                # Unmask street address ONLY for the TMS write-back.
                real_line1 = vault.unmask(proposal["line1_masked"])
                res = self.tms_client.update_address(
                    conv.awb,
                    line1=real_line1,
                    landmark=proposal["landmark"],
                    city=proposal.get("city") or conv.city or "",
                    pincode=proposal["pincode"],
                    api_key=tenant_key,
                )
                conv.pincode = proposal["pincode"]
                conv.city = proposal.get("city") or conv.city
                reply = _WRITTEN_TEMPLATES["address_update"].get(lang, _WRITTEN_TEMPLATES["address_update"]["en"]).format(
                    line1=proposal["line1_masked"],
                    landmark=proposal["landmark"],
                    pincode=proposal["pincode"],
                )
                conv.state = ConversationState.WRITTEN.value

            elif action_type == "prepaid":
                res = self.tms_client.switch_to_prepaid(conv.awb, api_key=tenant_key)
                payment_link = res.payment_link or f"https://pay.dellivery.example/{conv.awb}"
                conv.payment_mode = res.payment_mode or "PREPAID_PENDING"
                reply = _WRITTEN_TEMPLATES["prepaid"].get(lang, _WRITTEN_TEMPLATES["prepaid"]["en"]).format(
                    payment_link=payment_link
                )
                conv.state = ConversationState.WRITTEN.value

            elif action_type == "rto":
                res = self.tms_client.confirm_rto(
                    conv.awb,
                    reason=proposal.get("reason", "customer_refused"),
                    api_key=tenant_key,
                )
                reply = _WRITTEN_TEMPLATES["rto"].get(lang, _WRITTEN_TEMPLATES["rto"]["en"]).format(awb=conv.awb)
                conv.state = ConversationState.CLOSED_RTO.value

            else:
                raise ValueError(f"Unknown proposal type: {action_type}")

        except (TMSClientError, TMSRetryExhaustedError, ValueError) as exc:
            conv.state = ConversationState.ESCALATED_HUMAN.value
            conv.tms_write_status = "failed"
            self._log_event(
                db,
                conv,
                "TMS_WRITE_FAILED",
                f"TMS write failed for {action_type}: {type(exc).__name__}",
                actor="tms",
            )
            return "We ran into a technical issue updating your shipment. Our support team will complete this shortly."

        conv.resolved_action = action_type
        conv.tms_write_status = "written"
        conv.tms_idempotency_key = res.idempotency_key
        conv.resolved_at = _utcnow()
        evt_type = "TMS_WRITE_DEDUPED" if res.deduped_via_read else "TMS_WRITE_SUCCESS"
        self._log_event(
            db,
            conv,
            evt_type,
            f"Completed TMS write-back: {action_type} (awb={conv.awb}, status={res.status})",
            actor="tms",
            metadata={"action": action_type, "deduped_via_read": res.deduped_via_read},
        )
        return reply

    def send_reminder(self, db: Session, conversation_id: str) -> dict[str, Any]:
        """Send at most 1 follow-up reminder on no-reply, then hand off to ops."""
        conv = db.get(Conversation, conversation_id)
        if conv is None:
            raise KeyError(f"Conversation {conversation_id} not found")

        if (
            conv.opted_out
            or conv.control_mode == "HUMAN"
            or conv.human_takeover
            or conv.state
            in {
                ConversationState.WRITTEN.value,
                ConversationState.OPTED_OUT.value,
                ConversationState.CLOSED_RTO.value,
                ConversationState.ESCALATED_HUMAN.value,
            }
        ):
            return {"messages": []}

        brand_config = (
            db.get(BrandConfig, conv.brand_config_id)
            if conv.brand_config_id
            else self._get_brand_config(db, conv.brand_name)
        )
        max_reminders = brand_config.max_reminders if brand_config else 1

        if conv.reminder_sent or conv.reminder_count >= max_reminders:
            conv.state = ConversationState.ESCALATED_HUMAN.value
            conv.resolved_action = "no_reply"
            conv.tms_write_status = "skipped"
            self._log_event(db, conv, "ESCALATED_HUMAN", "No reply after reminder cap; handed to ops", actor="system")
            db.commit()
            return {"messages": []}

        vault = PIIVault.from_dict(conv.pii_vault_json)
        template = _REMINDER_TEMPLATES.get(conv.language, _REMINDER_TEMPLATES["en"])
        reminder_text = template.format(brand=conv.brand_name, awb=conv.awb)
        conv.reminder_sent = True
        conv.reminder_count += 1
        display = self._save_agent_reply(
            db,
            conv,
            vault,
            reminder_text,
            brand_config=brand_config,
            event_type="REMINDER_SENT",
        )
        db.commit()
        return {"messages": [{"text": display}]}
