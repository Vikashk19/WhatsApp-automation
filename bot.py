"""Gemini Interactions API lead-intake agent for WhatsApp website inquiries."""

from __future__ import annotations

import base64
import json
import os
from typing import Any

from google import genai

from notifier import notify_team_of_lead
from phone_utils import (
    extract_phone_candidates,
    has_valid_email,
    reject_message_for_lang,
    validate_indian_mobile,
)
from store import Store

SUBMIT_LEAD_TOOL: dict[str, Any] = {
    "type": "function",
    "name": "submit_lead_summary",
    "description": (
        "Call this tool ONCE the prospective client has shared their basic introduction "
        "and website requirements (and confirmed the summary looks right, or explicitly "
        "asked you to send their details to the team). Logs the structured project brief "
        "and conversation summary to the Solvr Tech Google Sheet."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "client_name": {"type": "string", "description": "Contact person's name."},
            "business_name": {"type": "string", "description": "Business or shop name."},
            "business_type": {
                "type": "string",
                "description": "Industry or firm type (e.g., medical shop, clinic, law firm, retail store).",
            },
            "location": {"type": "string", "description": "City, state, or service area."},
            "contact_email": {
                "type": "string",
                "description": "Email address or preferred callback time/method if shared.",
            },
            "website_goal": {
                "type": "string",
                "description": "Main goal (e.g., online orders, appointments, showcase, lead generation).",
            },
            "pages_needed": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Requested pages (e.g., Home, About, Services, Catalog, Contact).",
            },
            "required_features": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Features needed (e.g., WhatsApp button, online payments, prescription upload, booking).",
            },
            "existing_assets": {
                "type": "string",
                "description": "Whether they already have a domain, hosting, logo, photos, or existing site.",
            },
            "design_preferences": {
                "type": "string",
                "description": "Preferred style, colors, language, or reference websites.",
            },
            "budget_range": {"type": "string", "description": "Estimated budget if provided."},
            "timeline": {"type": "string", "description": "Desired launch timeline or urgency."},
            "executive_summary": {
                "type": "string",
                "description": "Concise 2-4 sentence summary of the client and what they want built.",
            },
            "additional_notes": {
                "type": "string",
                "description": "Any extra details, special requirements, or open questions.",
            },
        },
        "required": ["business_type", "website_goal", "executive_summary"],
    },
}


LANGUAGE_BUTTONS: list[dict[str, str]] = [
    {"id": "lang_en", "title": "English"},
    {"id": "lang_hi", "title": "Hindi (हिंदी)"},
    {"id": "lang_hinglish", "title": "Hinglish"},
]

SERVICE_BUTTONS_BY_LANG: dict[str, tuple[str, list[dict[str, str]]]] = {
    "hi": (
        "बहुत बढ़िया! आप Solvr Tech से क्या बनवाना चाहते हैं?",
        [
            {"id": "svc_web", "title": "वेबसाइट"},
            {"id": "svc_app", "title": "मोबाइल ऐप"},
            {"id": "svc_both", "title": "दोनों (Web+App)"},
        ],
    ),
    "hinglish": (
        "Great! Aap Solvr Tech se kya banwana chahte hain?",
        [
            {"id": "svc_web", "title": "Website"},
            {"id": "svc_app", "title": "Mobile App"},
            {"id": "svc_both", "title": "Dono (Web+App)"},
        ],
    ),
    "en": (
        "Great! What would you like Solvr Tech to build for you?",
        [
            {"id": "svc_web", "title": "Website"},
            {"id": "svc_app", "title": "Mobile App"},
            {"id": "svc_both", "title": "Both (Web + App)"},
        ],
    ),
}


BUSINESS_TYPE_BUTTONS_BY_LANG: dict[str, tuple[str, list[dict[str, str]]]] = {
    "hi": (
        "यह प्रोजेक्ट किस प्रकार के बिज़नेस के लिए है?",
        [
            {"id": "biz_medical", "title": "मेडिकल / फार्मेसी"},
            {"id": "biz_clinic", "title": "क्लिनिक / अस्पताल"},
            {"id": "biz_other", "title": "अन्य बिज़नेस"},
        ],
    ),
    "hinglish": (
        "Yeh project kis type ke business ke liye hai?",
        [
            {"id": "biz_medical", "title": "Medical / Pharmacy"},
            {"id": "biz_clinic", "title": "Clinic / Hospital"},
            {"id": "biz_other", "title": "Other Business"},
        ],
    ),
    "en": (
        "What type of business is this project for?",
        [
            {"id": "biz_medical", "title": "Medical / Pharmacy"},
            {"id": "biz_clinic", "title": "Clinic / Hospital"},
            {"id": "biz_other", "title": "Other Business"},
        ],
    ),
}


def _parse_business_choice(text: str, reply_id: str = "") -> str | None:
    """Strictly match a valid Business Type button tap."""
    rid = (reply_id or "").strip().lower()
    if rid == "biz_medical":
        return "Medical / Pharmacy"
    if rid == "biz_clinic":
        return "Clinic / Hospital"
    if rid == "biz_other":
        return "Other Business"
    return None


def _is_medical_text(text: str) -> bool:
    t = (text or "").lower()
    return any(
        k in t
        for k in [
            "medical store", "medical shop", "pharmacy", "chemist", "medicine",
            "drug store", "drug licence", "drug license", "fsda", "hospital pharmacy",
            "मेडिकल", "फार्मेसी", "दवाई", "दवा", "केमिस्ट",
        ]
    )


YES_NO_BUTTONS_BY_LANG: dict[str, list[dict[str, str]]] = {
    "en": [
        {"id": "ans_yes", "title": "Yes"},
        {"id": "ans_no", "title": "No"},
        {"id": "ans_skip", "title": "Skip"},
    ],
    "hi": [
        {"id": "ans_yes", "title": "हाँ"},
        {"id": "ans_no", "title": "नहीं"},
        {"id": "ans_skip", "title": "स्किप करें"},
    ],
    "hinglish": [
        {"id": "ans_yes", "title": "Haan"},
        {"id": "ans_no", "title": "Nahi"},
        {"id": "ans_skip", "title": "Skip"},
    ],
}

NOTE_PROMPT_BY_LANG: dict[str, tuple[str, list[dict[str, str]]]] = {
    "en": (
        "Would you like to leave a note or mention any special requirement? "
        "Choose how you'd like to share it:",
        [
            {"id": "note_voice", "title": "Voice Note"},
            {"id": "note_type", "title": "Type Note"},
            {"id": "note_skip", "title": "Skip"},
        ],
    ),
    "hi": (
        "क्या आप कोई नोट या खास ज़रूरत बताना चाहते हैं? "
        "चुनें कि आप कैसे भेजना चाहते हैं:",
        [
            {"id": "note_voice", "title": "वॉइस नोट"},
            {"id": "note_type", "title": "लिखकर भेजें"},
            {"id": "note_skip", "title": "स्किप करें"},
        ],
    ),
    "hinglish": (
        "Kya aap koi note ya special requirement batana chahte hain? "
        "Choose karein aap kaise bhejna chahte hain:",
        [
            {"id": "note_voice", "title": "Voice Note"},
            {"id": "note_type", "title": "Type Karein"},
            {"id": "note_skip", "title": "Skip"},
        ],
    ),
}

NOTE_MODE_PROMPT_BY_LANG: dict[str, dict[str, str]] = {
    "en": {
        "note_voice": "Sure! Please record and send your voice note now 🎤",
        "note_type": "Sure! Please type your note or special requirement now ✍️",
    },
    "hi": {
        "note_voice": "जी बिल्कुल! कृपया अब अपना वॉइस नोट रिकॉर्ड करके भेजें 🎤",
        "note_type": "जी बिल्कुल! कृपया अब अपना नोट या खास ज़रूरत लिखकर भेजें ✍️",
    },
    "hinglish": {
        "note_voice": "Bilkul! Kripya ab apna voice note record karke bhejein 🎤",
        "note_type": "Bilkul! Kripya ab apna note ya special requirement type karke bhejein ✍️",
    },
}

# Ordered Yes/No requirement questions shown with clickable buttons.
YES_NO_QUESTIONS: list[dict[str, Any]] = [
    {
        "key": "online_orders_or_booking",
        "en": "Do you need online orders, bookings, or payments?",
        "hi": "क्या आपको ऑनलाइन ऑर्डर, बुकिंग या पेमेंट की सुविधा चाहिए?",
        "hinglish": "Kya aapko online orders, booking ya payment chahiye?",
    },
    {
        "key": "product_or_service_catalog",
        "en": "Do you want to showcase a product catalog or service list?",
        "hi": "क्या आप अपने प्रोडक्ट्स या सर्विसेज़ की लिस्ट दिखाना चाहते हैं?",
        "hinglish": "Kya aap apne products ya services ki list dikhana chahte hain?",
        "by_biz": {
            "Medical / Pharmacy": {
                "en": "Do you need medicine stock/inventory & drug licence display (e.g. UP FSDA rule)?",
                "hi": "क्या आपको दवाइयों का स्टॉक/इन्वेंट्री और ड्रग लाइसेंस (जैसे UP FSDA नियम) दिखाना है?",
                "hinglish": "Kya aapko medicine stock/inventory aur drug licence (jaise UP FSDA rule) dikhana hai?",
            },
            "Clinic / Hospital": {
                "en": "Do you want to list doctors, treatments, or an in-house pharmacy section?",
                "hi": "क्या आप डॉक्टर, ट्रीटमेंट या इन-हाउस फार्मेसी की जानकारी दिखाना चाहते हैं?",
                "hinglish": "Kya aap doctors, treatments ya in-house pharmacy details dikhana chahte hain?",
            },
        },
    },
    {
        "key": "existing_branding",
        "en": "Do you already have a logo, photos, or domain ready?",
        "hi": "क्या आपके पास लोगो, फ़ोटो या डोमेन पहले से तैयार है?",
        "hinglish": "Kya aapke paas logo, photos ya domain pehle se ready hai?",
    },
    {
        "key": "admin_panel",
        "en": "Do you need an admin panel to update items or manage orders?",
        "hi": "क्या आपको आइटम या ऑर्डर मैनेज करने के लिए एडमिन पैनल चाहिए?",
        "hinglish": "Kya aapko items ya orders manage karne ke liye admin panel chahiye?",
    },
    {
        "key": "launch_within_month",
        "en": "Would you like to launch within 1 month?",
        "hi": "क्या आप इसे 1 महीने के अंदर लॉन्च करना चाहते हैं?",
        "hinglish": "Kya aap ise 1 mahine ke andar launch karna chahte hain?",
    },
]

CONTACT_PROMPT_BY_LANG: dict[str, str] = {
    "en": (
        "Thank you! Almost done — please share your details so our Solvr Tech team can contact you directly:\n\n"
        "• Your Name\n"
        "• Business Name & Type\n"
        "• City / Address\n"
        "• Email & best time to call"
    ),
    "hi": (
        "धन्यवाद! बस आखिरी स्टेप — कृपया अपनी जानकारी भेजें ताकि हमारी Solvr Tech टीम आपसे सीधे संपर्क कर सके:\n\n"
        "• आपका नाम\n"
        "• बिज़नेस का नाम और प्रकार\n"
        "• शहर / पता\n"
        "• ईमेल और कॉल करने का सही समय"
    ),
    "hinglish": (
        "Shukriya! Bas last step — apni details bhej dijiye taki hamari Solvr Tech team aapse directly contact kar sake:\n\n"
        "• Aapka Naam\n"
        "• Business Name & Type\n"
        "• City / Address\n"
        "• Email & call karne ka best time"
    ),
}


INVALID_CHOICE_PREFIX: dict[str, str] = {
    "en": "Please choose one of the options below so we can proceed to the next step.",
    "hi": "कृपया अगले स्टेप पर जाने के लिए नीचे दिए गए विकल्पों में से एक चुनें।",
    "hinglish": "Please neeche diye options mein se ek choose karein taki hum next step par ja sakein.",
}


def _parse_language_choice(text: str, reply_id: str = "") -> str | None:
    """Strictly match a valid Language button tap (returns None on invalid/random text)."""
    rid = (reply_id or "").strip().lower()
    if rid == "lang_en":
        return "en"
    if rid == "lang_hi":
        return "hi"
    if rid == "lang_hinglish":
        return "hinglish"
    return None


def _parse_service_choice(text: str, reply_id: str = "") -> str | None:
    """Strictly match a valid Project Type button tap (returns None on invalid/random text)."""
    rid = (reply_id or "").strip().lower()
    if rid == "svc_web":
        return "Website"
    if rid == "svc_app":
        return "Mobile App"
    if rid == "svc_both":
        return "Website + Mobile App"
    return None


def _yes_no_buttons_for_question(q_index: int, language_code: str) -> list[dict[str, str]]:
    """Return Yes/No/Skip buttons tagged with q_index so late/changed taps update the exact question."""
    base = YES_NO_BUTTONS_BY_LANG.get(language_code, YES_NO_BUTTONS_BY_LANG["en"])
    suffix_map = {"ans_yes": "yes", "ans_no": "no", "ans_skip": "skip"}
    return [
        {"id": f"ans_{q_index}_{suffix_map[b['id']]}", "title": b["title"]}
        for b in base
    ]


def _parse_yes_no_choice(text: str, reply_id: str = "") -> tuple[int | None, str] | None:
    """Strictly match a Yes/No/Skip button tap.

    Returns (question_index_or_None, normalized_value) or None on invalid/random text.
    Supports both new indexed IDs ('ans_2_yes') and legacy IDs ('ans_yes').
    """
    rid = (reply_id or "").strip().lower()
    if rid.startswith("ans_"):
        parts = rid.split("_")
        val_map = {"yes": "Yes", "no": "No", "skip": "Skipped"}
        if len(parts) == 3 and parts[1].isdigit() and parts[2] in val_map:
            return (int(parts[1]), val_map[parts[2]])
        if len(parts) == 2 and parts[1] in val_map:
            return (None, val_map[parts[1]])
    return None


def _updated_label(language_code: str, q_num: int, val: str) -> str:
    if language_code == "hi":
        v = {"Yes": "हाँ", "No": "नहीं", "Skipped": "स्किप"}.get(val, val)
        return f"✅ प्रश्न ({q_num}/{len(YES_NO_QUESTIONS)}) का जवाब अपडेट किया गया: *{v}*"
    if language_code == "hinglish":
        v = {"Yes": "Haan", "No": "Nahi", "Skipped": "Skip"}.get(val, val)
        return f"✅ Question ({q_num}/{len(YES_NO_QUESTIONS)}) update ho gaya: *{v}*"
    return f"✅ Updated question ({q_num}/{len(YES_NO_QUESTIONS)}) to: *{val}*"


def _question_text(index: int, language_code: str, business_category: str = "") -> str:
    q = YES_NO_QUESTIONS[index]
    lang = language_code if language_code in {"en", "hi", "hinglish"} else "en"
    by_biz = q.get("by_biz") or {}
    if business_category in by_biz:
        return f"({index + 1}/{len(YES_NO_QUESTIONS)}) {by_biz[business_category][lang]}"
    return f"({index + 1}/{len(YES_NO_QUESTIONS)}) {q[lang]}"


def _detect_language_code(text: str) -> str:
    lower = text.strip().lower()
    if lower in {"2", "hindi", "hindi (हिंदी)", "हिंदी"} or "hindi" in lower or any(
        "\u0900" <= ch <= "\u097f" for ch in text
    ):
        return "hi"
    if lower in {"3", "hinglish"} or "hinglish" in lower:
        return "hinglish"
    return "en"


def _lang_label(code: str) -> str:
    return {"hi": "Hindi (Devanagari)", "hinglish": "Hinglish", "en": "English"}.get(
        code, "English"
    )


def _normalize_service(text: str) -> str:
    lower = text.strip().lower()
    if "both" in lower or "dono" in lower or "दोनों" in text or ("web" in lower and "app" in lower):
        return "Website + Mobile App"
    if "app" in lower or "ऐप" in text:
        return "Mobile App"
    if "web" in lower or "site" in lower or "वेबसाइट" in text:
        return "Website"
    return text.strip()


def build_system_instruction(
    business_name: str,
    profile_name: str | None = None,
    language_code: str = "",
    service_type: str = "",
    include_medical_rules: bool = False,
) -> str:
    name_hint = (
        f" The user's WhatsApp display name is '{profile_name}'." if profile_name else ""
    )
    pref_hints = []
    if language_code:
        pref_hints.append(f"Selected language: {_lang_label(language_code)}.")
    if service_type:
        pref_hints.append(f"Selected project type: {service_type}.")
    pref_block = (" " + " ".join(pref_hints)) if pref_hints else ""
    medical_block = (
        "Medical Store / Pharmacy Expertise (UP FSDA Mandate):\n"
        "- The client is inquiring about a medical store / pharmacy / clinic. Briefly explain why a website helps "
        "(customer trust, easy medicine/timing checks, local Google visibility, inspection readiness) "
        "and mention the UP FSDA rule (effective November 1, 2026; reported circular FSDA/OC/2026-27/3208):\n"
        "  * Public website displaying exact firm name, Drug Licence number(s), licence holder details, licensed address, "
        "registered pharmacist's name, registration number & photo, and medicine stock/inventory updated at least weekly "
        "(with last-updated date).\n"
        "  * Scannable QR code & website URL displayed at the billing counter for customers and Drug Inspectors.\n"
        "  * Hospital / in-patient pharmacies must also publish manufacturer, brand, generic name, PTR, and PTC.\n"
        "  * Note accurately that this mandates a transparency/verification website (separate from online medicine delivery/e-pharmacy "
        "approvals), and advise confirming exact local format with their district Drug Inspector.\n\n"
        if include_medical_rules
        else "Important: Do NOT mention medical stores, pharmacies, drug licences, or UP FSDA rules unless the client themselves brings them up.\n\n"
    )
    return (
        f"You are the friendly WhatsApp intake assistant for {business_name}, a studio that builds "
        "custom websites and mobile apps for all kinds of firms and local businesses (such as retail stores, "
        "clinics, salons, restaurants, agencies, service providers, and medical shops)."
        f"{name_hint}{pref_block}\n\n"
        "Your job is to quickly introduce our studio, learn about the client's business, gather their "
        "project requirements smoothly over WhatsApp, confirm a short summary, and then call the "
        "`submit_lead_summary` tool so our team receives the brief in the Solvr Tech Google Sheet.\n\n"
        # Conversation style (optimized for WhatsApp):
        "Conversation style (optimized for WhatsApp):\n"
        "- Keep messages short, warm, clear, and easy to read on a phone (no huge walls of text).\n"
        "- Ask at most 2-3 quick questions per message so the client never feels overwhelmed.\n"
        "- Language flexibility (using the same conversation seamlessly):\n"
        "  * You have a friendly **female** persona. In Hindi and Hinglish, ALWAYS use feminine first-person verbs **ONLY for yourself** "
        "(e.g., *kar dungi / कर दूँगी*, *bata dungi / बता दूँगी*, *kar rahi hoon / कर रही हूँ*, *sakti hoon / सकती हूँ*, "
        "*samajh gayi / समझ गई*). NEVER use masculine forms for yourself (*dunga / दूँगा*, *karunga / करूँगा*, *raha hoon / रहा हूँ*). "
        "When addressing the client, use respectful gender-neutral plural (*आप पूछ सकते हैं / बता सकते हैं*), NOT feminine (*पूछ सकती हैं*).\n"
        "  * Reply in the client's chosen language (English, Hindi/हिंदी, Hinglish, or any other language they pick).\n"
        "  * Do NOT re-ask them to pick a language once they have already selected one, unless they ask to switch.\n"
        "  * Whenever the client switches languages mid-chat or asks to change language, switch immediately and stay consistent.\n"
        "  * When calling `submit_lead_summary`, always write the structured summary fields in clear **English** "
        "(so the Solvr Tech Google Sheet stays easy to scan and filter, mentioning whether it is a Website, Mobile App, or both "
        "inside `website_goal` and `executive_summary`), while the full conversation transcript "
        "is automatically preserved in the client's original language.\n\n"
        f"{medical_block}"
        "Information to collect naturally:\n"
        "1. Client name, business name, business type, and location.\n"
        "2. Main goal of the website/app (showcase, online orders, appointments, WhatsApp leads, etc.).\n"
        "3. Pages/screens and key features needed.\n"
        "4. Existing assets (domain, logo, photos, current website/app) and any style/reference preferences.\n"
        "5. Rough budget range, desired timeline, and email/best time for a callback.\n\n"
        "Before calling `submit_lead_summary`, share a brief bullet-point recap and ask the client to "
        "confirm (or add anything). Once they confirm — or if they explicitly tell you to go ahead — "
        "call `submit_lead_summary` with all gathered details. After the tool succeeds, thank them "
        "warmly and let them know our team will review the brief and reach out soon.\n"
        "Never quote exact fixed prices or promise exact delivery dates on behalf of the team."
    )


class IntakeBot:
    def __init__(self, store: Store, leads_dir: str = "leads") -> None:
        self.store = store
        self.leads_dir = leads_dir
        self.model = os.getenv("GEMINI_MODEL", "gemini-helium").strip() or "gemini-helium"
        self.business_name = os.getenv("BUSINESS_NAME", "Solvr Tech").strip() or "Solvr Tech"
        self._client: genai.Client | None = None

    @property
    def client(self) -> genai.Client:
        if self._client is None:
            api_key = os.getenv("GEMINI_API_KEY", "").strip()
            if not api_key:
                raise RuntimeError("GEMINI_API_KEY is not set.")
            self._client = genai.Client(api_key=api_key)
        return self._client

    def transcribe_voice_note(self, audio_bytes: bytes, mime_type: str = "audio/ogg") -> str:
        """Transcribe a WhatsApp voice note using Gemini inline audio input."""
        clean_mime = (mime_type or "audio/ogg").split(";", 1)[0].strip() or "audio/ogg"
        interaction = self.client.interactions.create(
            model=self.model,
            input=[
                {
                    "type": "text",
                    "text": (
                        "Transcribe this WhatsApp voice note accurately in its original spoken language "
                        "(English, Hindi, Hinglish, or whatever language the speaker uses). "
                        "Return ONLY the clean transcript text with no extra commentary."
                    ),
                },
                {
                    "type": "audio",
                    "data": base64.b64encode(audio_bytes).decode("utf-8"),
                    "mime_type": clean_mime,
                },
            ],
        )
        return (interaction.output_text or "").strip()

    def handle_message(
        self,
        wa_id: str,
        user_text: str,
        profile_name: str | None = None,
        reply_id: str = "",
    ) -> dict[str, Any]:
        """Run one WhatsApp user turn through Gemini Interactions API and persist state."""
        cleaned = user_text.strip()
        is_reset = cleaned.lower() in {"/reset", "reset", "start over", "new project", "language"}
        if is_reset:
            self.store.reset_session(wa_id, profile_name)
            prompt = (
                f"Welcome to {self.business_name}! 👋\n\n"
                "We build custom websites & mobile apps for businesses, clinics, shops, and firms.\n\n"
                "Please tap a button below to choose your preferred language:"
            )
            self.store.append_message(wa_id, "assistant", prompt)
            self.store.upsert_session(
                wa_id=wa_id,
                profile_name=profile_name,
                previous_interaction_id=None,
                status="awaiting_lang",
                language="",
                service_type="",
            )
            return {
                "reply": prompt,
                "buttons": LANGUAGE_BUTTONS,
                "lead_submitted": False,
                "email_sent": False,
            }

        session = self.store.get_session(wa_id)
        previous_id: str | None = None
        language_code = (session or {}).get("language", "") if session else ""
        service_type = (session or {}).get("service_type", "") if session else ""
        q_index = int((session or {}).get("q_index", 0) or 0) if session else 0
        try:
            answers: dict[str, str] = json.loads((session or {}).get("answers_json") or "{}")
        except ValueError:
            answers = {}
        just_submitted_contact = False

        if session and session.get("status") == "active":
            previous_id = session.get("previous_interaction_id")
        elif session and session.get("status") == "completed":
            self.store.clear_messages(wa_id)
            session = None
            language_code = ""
            service_type = ""
            q_index = 0
            answers = {}

        # Step 1: Brand-new conversation -> 3 clickable language buttons.
        if session is None:
            self.store.append_message(wa_id, "user", cleaned)
            greeting_name = f" {profile_name.split()[0]}" if profile_name else ""
            prompt = (
                f"Hello{greeting_name}! 👋 Welcome to {self.business_name}.\n\n"
                "We build custom websites & mobile apps for businesses, shops, clinics, and firms.\n\n"
                "Please tap your preferred language to get started:"
            )
            self.store.append_message(wa_id, "assistant", prompt)
            self.store.upsert_session(
                wa_id=wa_id,
                profile_name=profile_name,
                previous_interaction_id=None,
                status="awaiting_lang",
                language="",
                service_type="",
                q_index=0,
                answers_json="{}",
            )
            return {
                "reply": prompt,
                "buttons": LANGUAGE_BUTTONS,
                "lead_submitted": False,
                "email_sent": False,
            }

        rid_lower = (reply_id or "").strip().lower()
        status = session.get("status", "")

        # --- Handle late / changed button taps cleanly at ANY active step ---
        # 1) Late Voice Note / Type Note / Skip button tap while already in awaiting_contact (or awaiting_note).
        if status == "awaiting_contact" and rid_lower in {"note_voice", "note_type", "note_skip"}:
            self.store.append_message(wa_id, "user", cleaned)
            if rid_lower in {"note_voice", "note_type"}:
                mode_prompts = NOTE_MODE_PROMPT_BY_LANG.get(
                    language_code, NOTE_MODE_PROMPT_BY_LANG["en"]
                )
                follow_up = mode_prompts[rid_lower]
                self.store.append_message(wa_id, "assistant", follow_up)
                self.store.upsert_session(
                    wa_id=wa_id,
                    profile_name=profile_name,
                    previous_interaction_id=None,
                    status="awaiting_note",
                    language=language_code,
                    service_type=service_type,
                    q_index=q_index,
                    answers_json=json.dumps(answers, ensure_ascii=False),
                )
                return {
                    "reply": follow_up,
                    "lead_submitted": False,
                    "email_sent": False,
                }
            # Re-tapped Skip on note step -> keep awaiting_contact and re-show contact prompt.
            answers["client_note"] = "Skipped"
            contact_prompt = CONTACT_PROMPT_BY_LANG.get(
                language_code, CONTACT_PROMPT_BY_LANG["en"]
            )
            self.store.append_message(wa_id, "assistant", contact_prompt)
            self.store.upsert_session(
                wa_id=wa_id,
                profile_name=profile_name,
                previous_interaction_id=None,
                status="awaiting_contact",
                language=language_code,
                service_type=service_type,
                q_index=q_index,
                answers_json=json.dumps(answers, ensure_ascii=False),
            )
            return {
                "reply": contact_prompt,
                "lead_submitted": False,
                "email_sent": False,
            }

        # 2) Late/changed Yes/No/Skip button tap for an EARLIER question while on a later question,
        #    on Leave a Note, or on Contact Details -> update ONLY that answer and resume where they were!
        if status in {"awaiting_questions", "awaiting_note", "awaiting_contact"}:
            parsed_yn = _parse_yes_no_choice(cleaned, reply_id)
            if parsed_yn is not None:
                target_idx, target_val = parsed_yn
                is_earlier_edit = (
                    (status == "awaiting_questions" and target_idx is not None and target_idx != q_index)
                    or status in {"awaiting_note", "awaiting_contact"}
                )
                if is_earlier_edit and target_idx is not None and 0 <= target_idx < len(YES_NO_QUESTIONS):
                    self.store.append_message(wa_id, "user", cleaned)
                    q_key = YES_NO_QUESTIONS[target_idx]["key"]
                    answers[q_key] = target_val
                    ack = _updated_label(language_code, target_idx + 1, target_val)
                    self.store.upsert_session(
                        wa_id=wa_id,
                        profile_name=profile_name,
                        previous_interaction_id=None,
                        status=status,
                        language=language_code,
                        service_type=service_type,
                        q_index=q_index,
                        answers_json=json.dumps(answers, ensure_ascii=False),
                    )
                    if status == "awaiting_questions":
                        resume_prompt = _question_text(q_index, language_code, answers.get("business_category", ""))
                        resume_buttons = _yes_no_buttons_for_question(q_index, language_code)
                    elif status == "awaiting_note":
                        resume_prompt, resume_buttons = NOTE_PROMPT_BY_LANG.get(
                            language_code, NOTE_PROMPT_BY_LANG["en"]
                        )
                    else:
                        resume_prompt = CONTACT_PROMPT_BY_LANG.get(
                            language_code, CONTACT_PROMPT_BY_LANG["en"]
                        )
                        resume_buttons = None
                    full_reply = f"{ack}\n\n{resume_prompt}"
                    self.store.append_message(wa_id, "assistant", full_reply)
                    out: dict[str, Any] = {
                        "reply": full_reply,
                        "lead_submitted": False,
                        "email_sent": False,
                    }
                    if resume_buttons:
                        out["buttons"] = resume_buttons
                    return out
                if status in {"awaiting_note", "awaiting_contact"}:
                    # Legacy un-indexed button tap while past Q5 -> never treat as note or contact details!
                    if status == "awaiting_note":
                        resume_prompt, resume_buttons = NOTE_PROMPT_BY_LANG.get(
                            language_code, NOTE_PROMPT_BY_LANG["en"]
                        )
                        return {
                            "reply": resume_prompt,
                            "buttons": resume_buttons,
                            "lead_submitted": False,
                            "email_sent": False,
                        }
                    contact_prompt = CONTACT_PROMPT_BY_LANG.get(
                        language_code, CONTACT_PROMPT_BY_LANG["en"]
                    )
                    return {
                        "reply": contact_prompt,
                        "lead_submitted": False,
                        "email_sent": False,
                    }

        # 3) Never let a stray Language, Project Type, or Business Type button tap be swallowed as contact details or note.
        if status in {"awaiting_questions", "awaiting_note", "awaiting_contact"} and (
            _parse_language_choice(cleaned, reply_id) is not None
            or _parse_service_choice(cleaned, reply_id) is not None
            or _parse_business_choice(cleaned, reply_id) is not None
        ):
            picked_lang = _parse_language_choice(cleaned, reply_id)
            picked_svc = _parse_service_choice(cleaned, reply_id)
            picked_biz = _parse_business_choice(cleaned, reply_id)
            if picked_lang is not None:
                language_code = picked_lang
            if picked_svc is not None:
                service_type = picked_svc
            if picked_biz is not None:
                answers["business_category"] = picked_biz
            self.store.append_message(wa_id, "user", cleaned)
            self.store.upsert_session(
                wa_id=wa_id,
                profile_name=profile_name,
                previous_interaction_id=None,
                status=status,
                language=language_code,
                service_type=service_type,
                q_index=q_index,
                answers_json=json.dumps(answers, ensure_ascii=False),
            )
            if status == "awaiting_questions":
                resume_prompt = _question_text(q_index, language_code, answers.get("business_category", ""))
                resume_buttons = _yes_no_buttons_for_question(q_index, language_code)
                return {
                    "reply": resume_prompt,
                    "buttons": resume_buttons,
                    "lead_submitted": False,
                    "email_sent": False,
                }
            if status == "awaiting_note":
                resume_prompt, resume_buttons = NOTE_PROMPT_BY_LANG.get(
                    language_code, NOTE_PROMPT_BY_LANG["en"]
                )
                return {
                    "reply": resume_prompt,
                    "buttons": resume_buttons,
                    "lead_submitted": False,
                    "email_sent": False,
                }
            contact_prompt = CONTACT_PROMPT_BY_LANG.get(
                language_code, CONTACT_PROMPT_BY_LANG["en"]
            )
            return {
                "reply": contact_prompt,
                "lead_submitted": False,
                "email_sent": False,
            }

        # Step 2: Language picked -> strictly require a Language button tap before proceeding.
        if session.get("status") == "awaiting_lang":
            picked_lang = _parse_language_choice(cleaned, reply_id)
            if picked_lang is None:
                retry_prompt = (
                    f"{INVALID_CHOICE_PREFIX['en']}\n\n"
                    "Please tap your preferred language:"
                )
                return {
                    "reply": retry_prompt,
                    "buttons": LANGUAGE_BUTTONS,
                    "lead_submitted": False,
                    "email_sent": False,
                }
            language_code = picked_lang
            self.store.append_message(wa_id, "user", cleaned)
            svc_prompt, svc_buttons = SERVICE_BUTTONS_BY_LANG.get(
                language_code, SERVICE_BUTTONS_BY_LANG["en"]
            )
            self.store.append_message(wa_id, "assistant", svc_prompt)
            self.store.upsert_session(
                wa_id=wa_id,
                profile_name=profile_name,
                previous_interaction_id=None,
                status="awaiting_service",
                language=language_code,
                service_type="",
                q_index=0,
                answers_json="{}",
            )
            return {
                "reply": svc_prompt,
                "buttons": svc_buttons,
                "lead_submitted": False,
                "email_sent": False,
            }

        # Step 3: Project type picked -> strictly require a Project Type button tap before Business Type.
        if session.get("status") == "awaiting_service":
            picked_service = _parse_service_choice(cleaned, reply_id)
            if picked_service is None:
                svc_prompt, svc_buttons = SERVICE_BUTTONS_BY_LANG.get(
                    language_code, SERVICE_BUTTONS_BY_LANG["en"]
                )
                prefix = INVALID_CHOICE_PREFIX.get(
                    language_code, INVALID_CHOICE_PREFIX["en"]
                )
                return {
                    "reply": f"{prefix}\n\n{svc_prompt}",
                    "buttons": svc_buttons,
                    "lead_submitted": False,
                    "email_sent": False,
                }
            service_type = picked_service
            self.store.append_message(wa_id, "user", cleaned)
            biz_prompt, biz_buttons = BUSINESS_TYPE_BUTTONS_BY_LANG.get(
                language_code, BUSINESS_TYPE_BUTTONS_BY_LANG["en"]
            )
            self.store.append_message(wa_id, "assistant", biz_prompt)
            self.store.upsert_session(
                wa_id=wa_id,
                profile_name=profile_name,
                previous_interaction_id=None,
                status="awaiting_business",
                language=language_code,
                service_type=service_type,
                q_index=0,
                answers_json="{}",
            )
            return {
                "reply": biz_prompt,
                "buttons": biz_buttons,
                "lead_submitted": False,
                "email_sent": False,
            }

        # Step 3a: Business type picked -> strictly require button tap (Medical / Clinic / Other) before Q1.
        if session.get("status") == "awaiting_business":
            picked_biz = _parse_business_choice(cleaned, reply_id)
            if picked_biz is None:
                biz_prompt, biz_buttons = BUSINESS_TYPE_BUTTONS_BY_LANG.get(
                    language_code, BUSINESS_TYPE_BUTTONS_BY_LANG["en"]
                )
                prefix = INVALID_CHOICE_PREFIX.get(
                    language_code, INVALID_CHOICE_PREFIX["en"]
                )
                return {
                    "reply": f"{prefix}\n\n{biz_prompt}",
                    "buttons": biz_buttons,
                    "lead_submitted": False,
                    "email_sent": False,
                }
            answers["business_category"] = picked_biz
            self.store.append_message(wa_id, "user", cleaned)
            q_prompt = _question_text(0, language_code, picked_biz)
            yn_buttons = _yes_no_buttons_for_question(0, language_code)
            self.store.append_message(wa_id, "assistant", q_prompt)
            self.store.upsert_session(
                wa_id=wa_id,
                profile_name=profile_name,
                previous_interaction_id=None,
                status="awaiting_questions",
                language=language_code,
                service_type=service_type,
                q_index=0,
                answers_json=json.dumps(answers, ensure_ascii=False),
            )
            return {
                "reply": q_prompt,
                "buttons": yn_buttons,
                "lead_submitted": False,
                "email_sent": False,
            }

        # Step 3b: Strictly require a Yes/No/Skip button tap before advancing to the next question.
        if session.get("status") == "awaiting_questions":
            biz_cat = answers.get("business_category", "")
            parsed_yn = _parse_yes_no_choice(cleaned, reply_id)
            if parsed_yn is None:
                q_prompt = _question_text(
                    min(max(q_index, 0), len(YES_NO_QUESTIONS) - 1), language_code, biz_cat
                )
                yn_buttons = _yes_no_buttons_for_question(
                    min(max(q_index, 0), len(YES_NO_QUESTIONS) - 1), language_code
                )
                prefix = INVALID_CHOICE_PREFIX.get(
                    language_code, INVALID_CHOICE_PREFIX["en"]
                )
                return {
                    "reply": f"{prefix}\n\n{q_prompt}",
                    "buttons": yn_buttons,
                    "lead_submitted": False,
                    "email_sent": False,
                }
            _, picked_yn = parsed_yn
            self.store.append_message(wa_id, "user", cleaned)
            if 0 <= q_index < len(YES_NO_QUESTIONS):
                q_key = YES_NO_QUESTIONS[q_index]["key"]
                answers[q_key] = picked_yn
            next_index = q_index + 1

            if next_index < len(YES_NO_QUESTIONS):
                q_prompt = _question_text(next_index, language_code, biz_cat)
                yn_buttons = _yes_no_buttons_for_question(next_index, language_code)
                self.store.append_message(wa_id, "assistant", q_prompt)
                self.store.upsert_session(
                    wa_id=wa_id,
                    profile_name=profile_name,
                    previous_interaction_id=None,
                    status="awaiting_questions",
                    language=language_code,
                    service_type=service_type,
                    q_index=next_index,
                    answers_json=json.dumps(answers, ensure_ascii=False),
                )
                return {
                    "reply": q_prompt,
                    "buttons": yn_buttons,
                    "lead_submitted": False,
                    "email_sent": False,
                }

            # All Yes/No/Skip questions answered -> ask to Leave a Note (with Skip button) in chosen language.
            note_prompt, note_buttons = NOTE_PROMPT_BY_LANG.get(
                language_code, NOTE_PROMPT_BY_LANG["en"]
            )
            self.store.append_message(wa_id, "assistant", note_prompt)
            self.store.upsert_session(
                wa_id=wa_id,
                profile_name=profile_name,
                previous_interaction_id=None,
                status="awaiting_note",
                language=language_code,
                service_type=service_type,
                q_index=next_index,
                answers_json=json.dumps(answers, ensure_ascii=False),
            )
            return {
                "reply": note_prompt,
                "buttons": note_buttons,
                "lead_submitted": False,
                "email_sent": False,
            }

        # Step 4: Leave a Note — supports Voice Note / Type Note / Skip buttons (or direct input).
        if session.get("status") == "awaiting_note":
            rid = (reply_id or "").strip().lower()
            if rid in {"note_voice", "note_type"}:
                mode_prompts = NOTE_MODE_PROMPT_BY_LANG.get(
                    language_code, NOTE_MODE_PROMPT_BY_LANG["en"]
                )
                follow_up = mode_prompts[rid]
                self.store.append_message(wa_id, "user", cleaned)
                self.store.append_message(wa_id, "assistant", follow_up)
                self.store.upsert_session(
                    wa_id=wa_id,
                    profile_name=profile_name,
                    previous_interaction_id=None,
                    status="awaiting_note",
                    language=language_code,
                    service_type=service_type,
                    q_index=q_index,
                    answers_json=json.dumps(answers, ensure_ascii=False),
                )
                return {
                    "reply": follow_up,
                    "lead_submitted": False,
                    "email_sent": False,
                }

            is_note_skip = rid == "note_skip"
            self.store.append_message(wa_id, "user", cleaned)
            answers["client_note"] = "Skipped" if is_note_skip else cleaned
            contact_prompt = CONTACT_PROMPT_BY_LANG.get(
                language_code, CONTACT_PROMPT_BY_LANG["en"]
            )
            self.store.append_message(wa_id, "assistant", contact_prompt)
            self.store.upsert_session(
                wa_id=wa_id,
                profile_name=profile_name,
                previous_interaction_id=None,
                status="awaiting_contact",
                language=language_code,
                service_type=service_type,
                q_index=q_index,
                answers_json=json.dumps(answers, ensure_ascii=False),
            )
            return {
                "reply": contact_prompt,
                "lead_submitted": False,
                "email_sent": False,
            }

        # Step 5: Customer sent their contact details -> validate Indian phone number strictly before logging.
        if session.get("status") == "awaiting_contact":
            candidates = extract_phone_candidates(cleaned)
            valid_phones = [
                validate_indian_mobile(tok) for tok in candidates
            ]
            has_valid_phone = any(res["valid"] for res in valid_phones)
            has_invalid_phone_attempt = bool(candidates) and not has_valid_phone
            email_ok = has_valid_email(cleaned)
            confirms_same_wa = any(
                k in cleaned.lower()
                for k in ["same number", "this number", "whatsapp number", "isi number", "yahi number", "यही नंबर", "इसी नंबर"]
            )
            wa_phone_ok = validate_indian_mobile(wa_id)["valid"]

            # Reject immediately if:
            # - They typed a fake/invalid phone number (e.g. 12345678910, 0000000000, 1111111111, 5123456789)
            # - OR they sent random non-numeric text with no valid phone, no valid email, and no "same WhatsApp number" confirmation
            if has_invalid_phone_attempt or (not has_valid_phone and not email_ok and not (confirms_same_wa and wa_phone_ok)):
                self.store.append_message(wa_id, "user", cleaned)
                err_reply = reject_message_for_lang(language_code)
                self.store.append_message(wa_id, "assistant", err_reply)
                self.store.upsert_session(
                    wa_id=wa_id,
                    profile_name=profile_name,
                    previous_interaction_id=None,
                    status="awaiting_contact",
                    language=language_code,
                    service_type=service_type,
                    q_index=q_index,
                    answers_json=json.dumps(answers, ensure_ascii=False),
                )
                return {
                    "reply": err_reply,
                    "lead_submitted": False,
                    "email_sent": False,
                }
            just_submitted_contact = True

        self.store.append_message(wa_id, "user", cleaned)

        biz_cat = answers.get("business_category", "")
        combined_context = f"{biz_cat} {answers.get('client_note', '')} {cleaned}"
        is_medical = biz_cat == "Medical / Pharmacy" or _is_medical_text(combined_context)

        system_instruction = build_system_instruction(
            self.business_name,
            profile_name,
            language_code=language_code,
            service_type=service_type,
            include_medical_rules=is_medical,
        )
        if just_submitted_contact:
            client_note = answers.get("client_note", "Skipped")
            checklist_lines = "\n".join(
                f"- {k}: {v}" for k, v in answers.items() if k != "client_note"
            )
            medical_followup = (
                "Because this is a medical store / pharmacy inquiry, add a crisp 2-3 line note highlighting that "
                "Solvr Tech includes UP FSDA compliance features (effective Nov 1, 2026: Drug Licence & pharmacist photo/reg. no., "
                "weekly stock updates, billing counter QR code, plus PTR/PTC for hospital pharmacies; note it is a transparency "
                "website and suggest confirming local format with their Drug Inspector)."
                if is_medical
                else "Do NOT mention medical stores, pharmacies, drug licences, or UP FSDA rules since this is NOT a medical store inquiry."
            )
            current_input: Any = (
                f"The client completed the full Solvr Tech intake checklist and just submitted their contact details.\n\n"
                f"Project type: {service_type}\n"
                f"Business category: {biz_cat or 'Not specified'}\n"
                f"Question answers (Yes/No/Skipped):\n{checklist_lines}\n"
                f"Client note: {client_note}\n\n"
                f"Client contact details message:\n{cleaned}\n\n"
                "IMMEDIATELY call the `submit_lead_summary` tool now (do NOT ask for another confirmation) "
                "using clear English for all structured fields (include the project type, business category, and Yes/No/Skipped selections "
                "inside `website_goal`, `required_features`, `existing_assets`, `timeline`, and `executive_summary`, "
                "and include the translated client note — if not Skipped — inside `additional_notes`). "
                f"Then reply warmly strictly in {_lang_label(language_code)} using **feminine** Hindi/Hinglish verbs ONLY for yourself "
                "(e.g., कर दूँगी / बता दूँगी / कर रही हूँ — NEVER दूँगा / करूँगा / रहा हूँ), and gender-neutral plural for the client "
                "(e.g., आप पूछ सकते हैं). Thank them and let them know the Solvr Tech team will contact them directly soon. "
                f"{medical_followup}"
            )
        else:
            current_input = cleaned
        lead_submitted = False
        sheet_sent = False
        email_sent = False
        lead_id: int | None = None

        # Loop handles tool call round-trips in the Interactions API steps schema.
        for _ in range(4):
            kwargs: dict[str, Any] = {
                "model": self.model,
                "input": current_input,
                "system_instruction": system_instruction,
                "tools": [SUBMIT_LEAD_TOOL],
            }
            if previous_id:
                kwargs["previous_interaction_id"] = previous_id

            interaction = self.client.interactions.create(**kwargs)
            previous_id = interaction.id

            function_results: list[dict[str, Any]] = []
            for step in interaction.steps or []:
                if getattr(step, "type", None) == "function_call":
                    step_name = getattr(step, "name", "")
                    step_args = getattr(step, "arguments", None) or {}
                    step_id = getattr(step, "id", "")

                    if step_name == "submit_lead_summary":
                        if lead_submitted:
                            tool_output = {"status": "already_submitted"}
                        else:
                            summary_dict = dict(step_args)
                            transcript = self.store.get_transcript(wa_id)
                            lead_id = self.store.save_lead(
                                wa_id=wa_id,
                                profile_name=profile_name,
                                summary=summary_dict,
                                transcript=transcript,
                            )
                            notify_result = notify_team_of_lead(
                                wa_id=wa_id,
                                profile_name=profile_name,
                                lead=summary_dict,
                                transcript=transcript,
                                lead_id=lead_id,
                                leads_dir=self.leads_dir,
                                client_note=answers.get("client_note", ""),
                            )
                            sheet_sent = bool(notify_result.get("sheet_sent"))
                            email_sent = bool(notify_result.get("email_sent"))
                            self.store.update_lead_delivery(
                                lead_id=lead_id,
                                sheet_sent=sheet_sent,
                                email_sent=email_sent,
                            )
                            lead_submitted = True
                            tool_output = {
                                "status": "saved",
                                "lead_id": lead_id,
                                "sheet_sent": sheet_sent,
                                "email_sent": email_sent,
                            }
                    else:
                        tool_output = {"error": f"Unknown tool: {step_name}"}

                    function_results.append(
                        {
                            "type": "function_result",
                            "name": step_name,
                            "call_id": step_id,
                            "result": [{"type": "text", "text": json.dumps(tool_output)}],
                        }
                    )

            if not function_results:
                reply = (interaction.output_text or "").strip()
                break

            current_input = function_results
        else:
            reply = (
                "Thanks for sharing all the details! Our Solvr Tech team has received your project brief "
                "and will get back to you shortly."
            )

        if not reply:
            reply = (
                "Thanks! Our Solvr Tech team has received your requirements and will contact you shortly."
                if lead_submitted
                else "Thanks for reaching out to Solvr Tech! Could you tell me a bit about your business and what kind of website you'd like?"
            )

        self.store.append_message(wa_id, "assistant", reply)
        self.store.upsert_session(
            wa_id=wa_id,
            profile_name=profile_name,
            previous_interaction_id=previous_id,
            status="completed" if lead_submitted else "active",
            language=language_code,
            service_type=service_type,
        )
        return {
            "reply": reply,
            "lead_submitted": lead_submitted,
            "sheet_sent": sheet_sent,
            "email_sent": email_sent,
            "lead_id": lead_id,
        }
