"""FastAPI webhook server connecting Meta WhatsApp Cloud API to the Gemini intake bot."""

from __future__ import annotations

import hashlib
import hmac
import html
import logging
import os
from typing import Any

import httpx
from dotenv import load_dotenv
from fastapi import BackgroundTasks, FastAPI, File, Header, HTTPException, Query, Request, UploadFile, WebSocket
from fastapi.responses import HTMLResponse, PlainTextResponse
from pydantic import BaseModel, Field

from bot import IntakeBot
from marketing import (
    MarketingEngine,
    fetch_meta_phone_tier,
    new_campaign_id,
    parse_contacts_csv,
)
from store import Store
from voice_agent import (
    BROWSER_CALL_HTML,
    create_browser_call_session,
    initiate_twilio_outbound_call,
    run_twilio_media_bridge,
    save_call_lead,
)

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)

DB_PATH = os.getenv("DB_PATH", "data/bot.sqlite3")
LEADS_DIR = os.getenv("LEADS_DIR", "leads")

store = Store(DB_PATH)
bot = IntakeBot(store=store, leads_dir=LEADS_DIR)
marketing = MarketingEngine(store=store)

app = FastAPI(title="WhatsApp Website Lead Bot (Gemini API)")


def _verify_meta_signature(raw_body: bytes, signature_header: str | None) -> bool:
    app_secret = os.getenv("WHATSAPP_APP_SECRET", "").strip()
    if not app_secret:
        # Signature check is skipped only when WHATSAPP_APP_SECRET is unset (e.g., local dev).
        return True
    if not signature_header or not signature_header.startswith("sha256="):
        return False
    expected = hmac.new(app_secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    provided = signature_header.split("=", 1)[1].strip()
    return hmac.compare_digest(expected, provided)


def _log_delivery_statuses(payload: dict[str, Any]) -> None:
    """Log Meta WhatsApp delivery status events (especially errors) for troubleshooting."""
    for entry in payload.get("entry", []):
        for change in entry.get("changes", []):
            value = change.get("value") or {}
            for st in value.get("statuses") or []:
                status_val = st.get("status")
                recipient = st.get("recipient_id")
                errors = st.get("errors") or []
                if status_val == "failed" or errors:
                    logger.error(
                        "WhatsApp delivery FAILED to %s (id=%s): %s",
                        recipient,
                        st.get("id"),
                        errors,
                    )
                else:
                    logger.info(
                        "WhatsApp status %s for %s (id=%s)",
                        status_val,
                        recipient,
                        st.get("id"),
                    )


def _extract_messages(payload: dict[str, Any]) -> list[dict[str, str]]:
    """Extract normalized incoming text messages from a Meta WhatsApp webhook payload."""
    messages_out: list[dict[str, str]] = []
    for entry in payload.get("entry", []):
        for change in entry.get("changes", []):
            value = change.get("value") or {}
            profiles: dict[str, str] = {}
            for contact in value.get("contacts") or []:
                wa_id = str(contact.get("wa_id") or "").strip()
                profile_name = str((contact.get("profile") or {}).get("name") or "").strip()
                if wa_id and profile_name:
                    profiles[wa_id] = profile_name

            for msg in value.get("messages") or []:
                msg_id = str(msg.get("id") or "").strip()
                wa_id = str(msg.get("from") or "").strip()
                msg_type = str(msg.get("type") or "").strip()
                if not (msg_id and wa_id):
                    continue

                reply_id = ""
                media_id = ""
                media_mime = ""
                if msg_type == "text":
                    body = str((msg.get("text") or {}).get("body") or "").strip()
                elif msg_type == "audio":
                    audio_obj = msg.get("audio") or {}
                    media_id = str(audio_obj.get("id") or "").strip()
                    raw_mime = str(audio_obj.get("mime_type") or "audio/ogg").strip()
                    # Strip codec parameters like "audio/ogg; codecs=opus" for Gemini inline audio.
                    media_mime = raw_mime.split(";", 1)[0].strip() or "audio/ogg"
                    body = ""
                elif msg_type == "interactive":
                    inter = msg.get("interactive") or {}
                    reply_obj = inter.get("button_reply") or inter.get("list_reply") or {}
                    body = str(reply_obj.get("title") or "").strip()
                    reply_id = str(reply_obj.get("id") or "").strip()
                elif msg_type == "button":
                    body = str((msg.get("button") or {}).get("text") or "").strip()
                    reply_id = str((msg.get("button") or {}).get("payload") or "").strip()
                else:
                    body = ""

                messages_out.append(
                    {
                        "id": msg_id,
                        "from": wa_id,
                        "profile_name": profiles.get(wa_id, ""),
                        "type": msg_type,
                        "text": body,
                        "reply_id": reply_id,
                        "media_id": media_id,
                        "media_mime": media_mime,
                    }
                )
    return messages_out


LANGUAGE_BUTTONS = [
    {"id": "lang_en", "title": "English"},
    {"id": "lang_hi", "title": "Hindi (हिंदी)"},
    {"id": "lang_hinglish", "title": "Hinglish"},
]


def _whatsapp_request_params(token: str) -> dict[str, str]:
    app_secret = os.getenv("WHATSAPP_APP_SECRET", "").strip()
    if not app_secret:
        return {}
    return {
        "appsecret_proof": hmac.new(
            app_secret.encode("utf-8"),
            token.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
    }


async def _send_whatsapp_text(to_wa_id: str, text: str) -> None:
    token = os.getenv("WHATSAPP_TOKEN", "").strip()
    phone_number_id = os.getenv("WHATSAPP_PHONE_NUMBER_ID", "").strip()
    graph_version = os.getenv("WHATSAPP_GRAPH_VERSION", "v21.0").strip() or "v21.0"

    if not (token and phone_number_id):
        logger.warning(
            "WhatsApp credentials missing (WHATSAPP_TOKEN / WHATSAPP_PHONE_NUMBER_ID). "
            "Would send to %s: %s",
            to_wa_id,
            text,
        )
        return

    # Keep replies safely under WhatsApp's 4,096-character limit per text message.
    chunks = [text[i : i + 3800] for i in range(0, len(text), 3800)] or [text]
    url = f"https://graph.facebook.com/{graph_version}/{phone_number_id}/messages"
    params = _whatsapp_request_params(token)
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }

    async with httpx.AsyncClient(timeout=20.0) as client:
        for chunk in chunks:
            payload = {
                "messaging_product": "whatsapp",
                "to": to_wa_id,
                "type": "text",
                "text": {"preview_url": False, "body": chunk},
            }
            resp = await client.post(url, headers=headers, params=params, json=payload)
            if resp.status_code >= 400:
                logger.error(
                    "Meta WhatsApp send failed (%s): %s", resp.status_code, resp.text
                )
            else:
                logger.info(
                    "Meta WhatsApp send accepted (%s): %s", resp.status_code, resp.text
                )


async def _send_whatsapp_buttons(
    to_wa_id: str, body_text: str, buttons: list[dict[str, str]]
) -> None:
    """Send native WhatsApp interactive reply buttons (max 3 buttons, 20-char titles)."""
    token = os.getenv("WHATSAPP_TOKEN", "").strip()
    phone_number_id = os.getenv("WHATSAPP_PHONE_NUMBER_ID", "").strip()
    graph_version = os.getenv("WHATSAPP_GRAPH_VERSION", "v21.0").strip() or "v21.0"

    if not (token and phone_number_id):
        logger.warning(
            "WhatsApp credentials missing. Would send buttons to %s: %s %s",
            to_wa_id,
            body_text,
            buttons,
        )
        return

    url = f"https://graph.facebook.com/{graph_version}/{phone_number_id}/messages"
    params = _whatsapp_request_params(token)
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }
    payload = {
        "messaging_product": "whatsapp",
        "to": to_wa_id,
        "type": "interactive",
        "interactive": {
            "type": "button",
            "body": {"text": body_text[:1024]},
            "action": {
                "buttons": [
                    {
                        "type": "reply",
                        "reply": {"id": b["id"], "title": b["title"][:20]},
                    }
                    for b in buttons[:3]
                ]
            },
        },
    }

    async with httpx.AsyncClient(timeout=20.0) as client:
        resp = await client.post(url, headers=headers, params=params, json=payload)
        if resp.status_code >= 400:
            logger.error(
                "Meta WhatsApp button send failed (%s): %s", resp.status_code, resp.text
            )
            await _send_whatsapp_text(to_wa_id, body_text)
        else:
            logger.info(
                "Meta WhatsApp buttons accepted (%s): %s", resp.status_code, resp.text
            )


async def _download_whatsapp_media(media_id: str, fallback_mime: str = "audio/ogg") -> tuple[bytes, str]:
    """Download incoming WhatsApp media (e.g., voice notes) from Meta Graph API."""
    token = os.getenv("WHATSAPP_TOKEN", "").strip()
    graph_version = os.getenv("WHATSAPP_GRAPH_VERSION", "v21.0").strip() or "v21.0"
    if not token:
        raise RuntimeError("WHATSAPP_TOKEN is not configured.")

    meta_url = f"https://graph.facebook.com/{graph_version}/{media_id}"
    headers = {"Authorization": f"Bearer {token}"}
    params = _whatsapp_request_params(token)

    async with httpx.AsyncClient(timeout=30.0, follow_redirects=True) as client:
        meta_resp = await client.get(meta_url, headers=headers, params=params)
        if meta_resp.status_code >= 400:
            raise RuntimeError(f"Meta media lookup failed ({meta_resp.status_code}): {meta_resp.text}")
        meta_data = meta_resp.json()
        download_url = str(meta_data.get("url") or "").strip()
        mime_type = str(meta_data.get("mime_type") or fallback_mime).split(";", 1)[0].strip() or fallback_mime
        if not download_url:
            raise RuntimeError("Meta media response missing download URL.")

        file_resp = await client.get(download_url, headers=headers)
        if file_resp.status_code >= 400:
            raise RuntimeError(f"Meta media download failed ({file_resp.status_code})")
        return file_resp.content, mime_type


async def _process_incoming_message(msg: dict[str, str]) -> None:
    msg_id = msg["id"]
    wa_id = msg["from"]
    profile_name = msg["profile_name"] or None
    text = msg["text"]
    media_id = msg.get("media_id", "")
    media_mime = msg.get("media_mime", "audio/ogg")

    if not store.mark_message_seen(msg_id, wa_id):
        logger.info("Skipping duplicate WhatsApp message %s", msg_id)
        return

    if not text and media_id and msg.get("type") == "audio":
        try:
            audio_bytes, resolved_mime = await _download_whatsapp_media(media_id, media_mime)
            transcript = bot.transcribe_voice_note(audio_bytes, resolved_mime)
            if transcript:
                text = f"[Voice note]: {transcript}"
                logger.info("Transcribed voice note from %s (%d chars)", wa_id, len(transcript))
            else:
                await _send_whatsapp_text(
                    wa_id,
                    "Sorry, I couldn't clearly hear that voice note. Please try again or type your message.",
                )
                return
        except Exception:
            logger.exception("Failed to process voice note %s from %s", media_id, wa_id)
            await _send_whatsapp_text(
                wa_id,
                "Sorry, I couldn't process that voice note right now. Please type your message instead.",
            )
            return

    if not text:
        await _send_whatsapp_text(
            wa_id,
            "Thanks for messaging us! Please send a quick text or voice note so I can help get things started.",
        )
        return

    # Immediate STOP / START compliance handling for outbound marketing campaigns.
    opt_reply = marketing.handle_opt_keyword(wa_id, text)
    if opt_reply:
        await _send_whatsapp_text(wa_id, opt_reply)
        return

    try:
        result = bot.handle_message(
            wa_id=wa_id,
            user_text=text,
            profile_name=profile_name,
            reply_id=msg.get("reply_id", ""),
        )
        buttons = result.get("buttons")
        if buttons:
            await _send_whatsapp_buttons(wa_id, result["reply"], buttons)
        elif result.get("send_language_buttons"):
            await _send_whatsapp_buttons(wa_id, result["reply"], LANGUAGE_BUTTONS)
        else:
            await _send_whatsapp_text(wa_id, result["reply"])
    except Exception:
        logger.exception("Error processing WhatsApp message %s from %s", msg_id, wa_id)
        await _send_whatsapp_text(
            wa_id,
            "Sorry, I ran into a temporary issue. Please try sending your message again in a moment.",
        )


def _require_admin(x_admin_key: str | None) -> None:
    """Protect admin/debug endpoints when exposed publicly."""
    admin_key = os.getenv("ADMIN_API_KEY", "").strip()
    env = os.getenv("ENV", "development").strip().lower()
    if admin_key:
        if not x_admin_key or not hmac.compare_digest(x_admin_key.strip(), admin_key):
            raise HTTPException(status_code=401, detail="Invalid or missing X-Admin-Key.")
    elif env == "production":
        raise HTTPException(status_code=404, detail="Not found.")


@app.get("/", response_class=HTMLResponse)
async def home() -> str:
    business = os.getenv("BUSINESS_NAME", "Solvr Tech").strip() or "Solvr Tech"
    return f"""<!doctype html>
<html lang="en">
  <head>
    <meta charset="utf-8" />
    <meta name="viewport" content="width=device-width,initial-scale=1" />
    <title>{business} — Websites &amp; Mobile Apps</title>
  </head>
  <body style="font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;max-width:680px;margin:60px auto;padding:0 20px;color:#0f172a;line-height:1.6">
    <h1 style="margin-bottom:8px">{business}</h1>
    <p style="font-size:18px;color:#334155;margin-top:0">Custom websites and mobile apps for businesses, medical shops, clinics, and professional firms.</p>
    <p>Reach out to us on WhatsApp to share your project requirements — our automated assistant gathers your preferences in English, Hindi, or Hinglish and connects you directly with our team.</p>
    <p style="margin-top:24px"><a href="/call" style="display:inline-block;padding:12px 20px;background:#2563eb;color:#fff;text-decoration:none;border-radius:10px;font-weight:600">Try Live AI Voice Call →</a></p>
    <p style="margin-top:24px;font-size:14px;color:#64748b"><a href="/privacy" style="color:#2563eb">Privacy Policy</a> · <a href="/health" style="color:#2563eb">Status</a></p>
  </body>
</html>"""


@app.get("/privacy", response_class=HTMLResponse)
async def privacy() -> str:
    business = os.getenv("BUSINESS_NAME", "Solvr Tech").strip() or "Solvr Tech"
    return f"""<!doctype html>
<html lang="en">
  <head>
    <meta charset="utf-8" />
    <meta name="viewport" content="width=device-width,initial-scale=1" />
    <title>Privacy Policy — {business}</title>
  </head>
  <body style="font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;max-width:680px;margin:48px auto;padding:0 20px;color:#0f172a;line-height:1.6">
    <h1>Privacy Policy — {business}</h1>
    <p><strong>Effective date:</strong> December 2026</p>
    <p>{business} operates a WhatsApp Business assistant to help prospective clients share requirements for website and mobile app projects.</p>
    <h2>Information We Collect</h2>
    <ul>
      <li>Your WhatsApp phone number and display name when you message us.</li>
      <li>Project preferences and contact details you voluntarily submit (such as name, business name, city, email, or preferred callback time).</li>
    </ul>
    <h2>How We Use It</h2>
    <p>We use this information solely to respond to your inquiry, prepare a project summary for our team, and contact you about your requested website or mobile app. We do not sell your personal information to third parties.</p>
    <h2>Data Deletion &amp; Contact</h2>
    <p>To request deletion of your conversation data or lead record, simply reply <strong>delete my data</strong> on our WhatsApp Business number or contact the {business} team directly.</p>
  </body>
</html>"""


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/leads")
async def list_leads(
    x_admin_key: str | None = Header(default=None, alias="X-Admin-Key"),
) -> dict[str, Any]:
    _require_admin(x_admin_key)
    return {"leads": store.list_leads()}


@app.get("/webhook", response_class=PlainTextResponse)
async def verify_webhook(
    hub_mode: str | None = Query(default=None, alias="hub.mode"),
    hub_verify_token: str | None = Query(default=None, alias="hub.verify_token"),
    hub_challenge: str | None = Query(default=None, alias="hub.challenge"),
) -> str:
    expected_token = os.getenv("WHATSAPP_VERIFY_TOKEN", "").strip()
    if (
        hub_mode == "subscribe"
        and expected_token
        and hub_verify_token == expected_token
        and hub_challenge is not None
    ):
        logger.info("Meta WhatsApp webhook verified successfully.")
        return hub_challenge
    raise HTTPException(status_code=403, detail="Webhook verification failed.")


@app.post("/webhook")
async def receive_webhook(
    request: Request,
    background_tasks: BackgroundTasks,
    x_hub_signature_256: str | None = Header(default=None, alias="X-Hub-Signature-256"),
) -> dict[str, str]:
    raw_body = await request.body()
    if not _verify_meta_signature(raw_body, x_hub_signature_256):
        raise HTTPException(status_code=403, detail="Invalid X-Hub-Signature-256 signature.")

    payload = await request.json()
    _log_delivery_statuses(payload)
    for msg in _extract_messages(payload):
        background_tasks.add_task(_process_incoming_message, msg)

    # Always return 200 quickly so Meta does not retry the webhook.
    return {"status": "accepted"}


class TestChatRequest(BaseModel):
    wa_id: str = Field(default="test-919999999999", description="Simulated WhatsApp phone ID")
    profile_name: str | None = Field(default="Test Client")
    message: str


@app.post("/test-chat")
async def test_chat(
    req: TestChatRequest,
    x_admin_key: str | None = Header(default=None, alias="X-Admin-Key"),
) -> dict[str, Any]:
    """Local/admin endpoint to test the Gemini intake flow without connecting Meta."""
    _require_admin(x_admin_key)
    return bot.handle_message(
        wa_id=req.wa_id,
        user_text=req.message,
        profile_name=req.profile_name,
    )


# ==================== Outbound Marketing Campaign Endpoints (Admin) ====================

class CampaignContact(BaseModel):
    phone: str
    name: str = ""
    business_name: str = ""
    opt_in: bool = False
    body_params: list[str] = Field(default_factory=list)


class CampaignSendRequest(BaseModel):
    name: str = "Solvr Tech Campaign"
    template_name: str
    language_code: str = "en"
    dry_run: bool = True
    contacts: list[CampaignContact]


class SuppressionRequest(BaseModel):
    phone: str
    reason: str = "manual"


@app.get("/admin/meta-tier")
async def admin_meta_tier(
    x_admin_key: str | None = Header(default=None, alias="X-Admin-Key"),
) -> dict[str, Any]:
    _require_admin(x_admin_key)
    tier_info = await fetch_meta_phone_tier()
    tier_info["configured_daily_limit"] = int(os.getenv("DAILY_MARKETING_LIMIT", "1000").strip() or "1000")
    tier_info["sent_last_24h"] = store.count_marketing_sent_last_24h()
    return tier_info


@app.post("/admin/campaigns/send")
async def admin_send_campaign(
    req: CampaignSendRequest,
    background_tasks: BackgroundTasks,
    x_admin_key: str | None = Header(default=None, alias="X-Admin-Key"),
) -> dict[str, Any]:
    _require_admin(x_admin_key)
    tier_info = await fetch_meta_phone_tier()
    meta_tier_limit = tier_info.get("tier_daily_limit") if tier_info.get("ok") else None
    plan = marketing.plan_campaign(
        [c.model_dump() for c in req.contacts],
        meta_tier_limit=meta_tier_limit,
    )
    if req.dry_run:
        return {
            "dry_run": True,
            "meta_tier": tier_info.get("tier") if tier_info.get("ok") else "unavailable",
            "effective_daily_limit": plan["effective_daily_limit"],
            "sent_last_24h": plan["sent_last_24h"],
            "remaining_today": plan["remaining_today"],
            "eligible_count": len(plan["eligible"]),
            "skipped_count": len(plan["skipped"]),
            "skipped_preview": plan["skipped"][:20],
        }

    campaign_id = new_campaign_id()
    background_tasks.add_task(
        marketing.execute_campaign,
        campaign_id,
        req.name,
        req.template_name,
        req.language_code,
        plan,
    )
    return {
        "dry_run": False,
        "campaign_id": campaign_id,
        "status": "queued",
        "eligible_count": len(plan["eligible"]),
        "skipped_count": len(plan["skipped"]),
        "effective_daily_limit": plan["effective_daily_limit"],
    }


@app.post("/admin/campaigns/upload-csv")
async def admin_upload_campaign_csv(
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    name: str = Query(default="CSV Marketing Campaign"),
    template_name: str = Query(...),
    language_code: str = Query(default="en"),
    dry_run: bool = Query(default=True),
    x_admin_key: str | None = Header(default=None, alias="X-Admin-Key"),
) -> dict[str, Any]:
    _require_admin(x_admin_key)
    raw = await file.read()
    contacts = parse_contacts_csv(raw.decode("utf-8", errors="replace"))
    tier_info = await fetch_meta_phone_tier()
    meta_tier_limit = tier_info.get("tier_daily_limit") if tier_info.get("ok") else None
    plan = marketing.plan_campaign(contacts, meta_tier_limit=meta_tier_limit)
    if dry_run:
        return {
            "dry_run": True,
            "parsed_contacts": len(contacts),
            "meta_tier": tier_info.get("tier") if tier_info.get("ok") else "unavailable",
            "effective_daily_limit": plan["effective_daily_limit"],
            "sent_last_24h": plan["sent_last_24h"],
            "remaining_today": plan["remaining_today"],
            "eligible_count": len(plan["eligible"]),
            "skipped_count": len(plan["skipped"]),
            "skipped_preview": plan["skipped"][:20],
        }

    campaign_id = new_campaign_id()
    background_tasks.add_task(
        marketing.execute_campaign,
        campaign_id,
        name,
        template_name,
        language_code,
        plan,
    )
    return {
        "dry_run": False,
        "campaign_id": campaign_id,
        "status": "queued",
        "eligible_count": len(plan["eligible"]),
        "skipped_count": len(plan["skipped"]),
    }


@app.get("/admin/campaigns")
async def admin_list_campaigns(
    x_admin_key: str | None = Header(default=None, alias="X-Admin-Key"),
) -> dict[str, Any]:
    _require_admin(x_admin_key)
    return {"campaigns": store.list_campaigns()}


@app.get("/admin/campaigns/{campaign_id}")
async def admin_get_campaign(
    campaign_id: str,
    x_admin_key: str | None = Header(default=None, alias="X-Admin-Key"),
) -> dict[str, Any]:
    _require_admin(x_admin_key)
    data = store.get_campaign(campaign_id)
    if not data:
        raise HTTPException(status_code=404, detail="Campaign not found.")
    return data


@app.get("/admin/suppressions")
async def admin_list_suppressions(
    x_admin_key: str | None = Header(default=None, alias="X-Admin-Key"),
) -> dict[str, Any]:
    _require_admin(x_admin_key)
    return {"suppressions": store.list_suppressions()}


@app.post("/admin/suppressions")
async def admin_add_suppression(
    req: SuppressionRequest,
    x_admin_key: str | None = Header(default=None, alias="X-Admin-Key"),
) -> dict[str, Any]:
    _require_admin(x_admin_key)
    store.add_suppression(req.phone, reason=req.reason)
    return {"ok": True, "phone": req.phone}


# ==================== Calling AI Agent Endpoints (Gemini Live 1) ====================

@app.get("/call", response_class=HTMLResponse)
async def call_page() -> str:
    """Browser WebRTC live AI voice call page (free to test, no telecom bill)."""
    return BROWSER_CALL_HTML


class CallSessionRequest(BaseModel):
    language: str = "auto"


@app.post("/call/session")
def call_session(req: CallSessionRequest | None = None) -> dict[str, str]:
    """Create a Gemini Live 1 interaction and return an ephemeral auth token."""
    try:
        lang = (req.language if req else "auto") or "auto"
        return create_browser_call_session(language=lang)
    except Exception as exc:
        msg = str(exc)
        low = msg.lower()
        if "429" in msg or "rate limit" in low or "too_many_requests" in low or "quota" in low:
            logger.warning("Gemini Live rate/quota limit hit: %s", msg)
            raise HTTPException(
                status_code=429,
                detail=(
                    "Daily free voice-call limit reached (20 calls/day on Gemini Free Tier). "
                    "Please try again after the reset or enable billing at https://aistudio.google.com/rate-limit."
                ),
            )
        logger.exception("Failed to create Gemini Live call session")
        raise HTTPException(status_code=500, detail=msg)


class CallLeadRequest(BaseModel):
    caller_phone: str = "browser-webrtc"
    channel: str = "Browser WebRTC"
    lead_args: dict[str, Any] | str = Field(default_factory=dict)
    transcript: str = ""
    is_fallback: bool = False


@app.post("/call/lead")
def call_lead(req: CallLeadRequest) -> dict[str, Any]:
    """Save a lead captured during a browser WebRTC AI voice call (runs in worker thread)."""
    import json as _json

    args = req.lead_args
    if isinstance(args, str):
        try:
            parsed = _json.loads(args)
            args = parsed if isinstance(parsed, dict) else {"executive_summary": args}
        except ValueError:
            args = {"project_type": "Browser AI Call", "executive_summary": args}
    if not isinstance(args, dict):
        args = {}
    return save_call_lead(
        store=store,
        caller_phone=req.caller_phone,
        lead_args=args,
        transcript=req.transcript,
        leads_dir=LEADS_DIR,
        channel=req.channel or "Browser WebRTC",
        is_fallback=bool(req.is_fallback),
    )


@app.post("/voice/twiml", response_class=PlainTextResponse)
async def voice_twiml(request: Request) -> PlainTextResponse:
    """Twilio Voice webhook returning TwiML that connects the call to WS /voice/media."""
    form = await request.form()
    caller = str(form.get("From") or "unknown")
    host = request.headers.get("x-forwarded-host") or request.headers.get("host") or "localhost:8000"
    ws_scheme = "wss" if request.headers.get("x-forwarded-proto", "https") == "https" else "ws"
    caller_esc = html.escape(caller, quote=True)
    host_esc = html.escape(host, quote=True)
    twiml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        "<Response>"
        "<Connect>"
        f'<Stream url="{ws_scheme}://{host_esc}/voice/media">'
        f'<Parameter name="caller" value="{caller_esc}" />'
        "</Stream>"
        "</Connect>"
        "</Response>"
    )
    return PlainTextResponse(content=twiml, media_type="application/xml")


@app.websocket("/voice/media")
async def voice_media_ws(websocket: WebSocket) -> None:
    """Twilio Media Streams WebSocket bridged directly to Gemini Live 1."""
    await websocket.accept()
    try:
        await run_twilio_media_bridge(websocket=websocket, store=store, leads_dir=LEADS_DIR)
    except Exception:
        logger.exception("Voice media bridge error")


class OutboundCallRequest(BaseModel):
    to_number: str
    dry_run: bool = True


@app.post("/admin/calls/outbound")
async def admin_outbound_call(
    req: OutboundCallRequest,
    request: Request,
    x_admin_key: str | None = Header(default=None, alias="X-Admin-Key"),
) -> dict[str, Any]:
    _require_admin(x_admin_key)
    host = request.headers.get("x-forwarded-host") or request.headers.get("host") or "localhost:8000"
    proto = request.headers.get("x-forwarded-proto", "https")
    twiml_url = f"{proto}://{host}/voice/twiml"
    return await initiate_twilio_outbound_call(
        to_number=req.to_number,
        twiml_url=twiml_url,
        dry_run=req.dry_run,
    )
