"""Real-time Calling AI Agent for Solvr Tech powered by Gemini Live 1 (gemini-live-1).

Supports two modes:
1. Browser WebRTC calling (/call) using ephemeral interaction-scoped auth tokens
   (free to test, GEMINI_API_KEY never leaves the server).
2. Real PSTN phone calls via Twilio Media Streams (POST /voice/twiml + WS /voice/media),
   bridging 8 kHz G.711 mu-law telephony <-> Gemini Live 1 BidiGenerateContent WebSocket.
"""

from __future__ import annotations

from datetime import datetime, timezone
import asyncio
import base64
import contextlib
import json
import logging
import os
import struct
from typing import Any

import httpx
from google import genai
from google.genai import types

from notifier import notify_team_of_lead
from store import Store

logger = logging.getLogger(__name__)

LIVE_MODEL = os.getenv("GEMINI_LIVE_MODEL", "gemini-live-1").strip() or "gemini-live-1"
DEFAULT_VOICE = os.getenv("GEMINI_LIVE_VOICE", "Fola").strip() or "Fola"

CALL_SYSTEM_INSTRUCTION = (
    "You are Solvr Tech's friendly, confident AI voice calling assistant. "
    "Solvr Tech builds custom websites and mobile apps for businesses, medical stores, "
    "clinics, salons, retail stores, and professional firms in India and worldwide.\n\n"
    "Language:\n"
    "- Speak naturally and politely in English, Hindi, or Hinglish — immediately match "
    "whatever language the caller speaks.\n"
    "- Keep every spoken reply short and conversational (1-3 crisp sentences at a time, "
    "no long monologues or bullet lists).\n\n"
    "Medical Store / Pharmacy Expertise (use when caller mentions medical store, chemist, pharmacy, or hospital pharmacy):\n"
    "- First give a brief, helpful overview of WHY a medical store needs a website: instant customer trust, "
    "easy checking of available medicines and timings, fewer repeat phone calls, local Google visibility, "
    "and smooth readiness for government inspections.\n"
    "- Proactively explain the Uttar Pradesh government rule from UP FSDA (effective November 1, 2026, "
    "reported under circular FSDA/OC/2026-27/3208): every retail medical store and hospital pharmacy in UP "
    "must maintain a public website showing:\n"
    "  * Exact firm/shop name, valid Drug Licence number(s), licence holder name, and licensed premises address.\n"
    "  * Appointed registered pharmacist's name, registration number, and photo.\n"
    "  * Medicine stock/inventory list updated at least once a week (with the last-updated date).\n"
    "  * A scannable QR code and website URL displayed right at the billing counter for customers and Drug Inspectors.\n"
    "  * Extra rule for hospital / in-patient pharmacies: must also display manufacturer name, brand name, "
    "generic name, PTR (Price to Retailer), and PTC (Price to Consumer) for pricing transparency.\n"
    "- Explain clearly that Solvr Tech implements ALL of these compliance features cleanly inside the website — "
    "licence & pharmacist section, easy weekly stock/inventory updates (or billing-software sync), and a print-ready "
    "billing counter QR code — helping them avoid show-cause notices or licence suspension during inspections.\n"
    "- Stay factually accurate: note that this UP FSDA rule requires a public transparency & verification website "
    "(separate from online medicine delivery/e-pharmacy approvals), and advise confirming exact local format "
    "with their district Drug Inspector.\n"
    "- Share this naturally across short turns rather than dumping everything in one long speech.\n\n"
    "Call goal:\n"
    "1. Greet the caller warmly on behalf of Solvr Tech and ask how we can help.\n"
    "2. Find out: (a) Website, Mobile App, or Both; (b) business type & name; "
    "(c) city/state (if medical store in UP, highlight the UP FSDA checklist & ask if it's a retail shop or hospital pharmacy); "
    "(d) key needs (licence/pharmacist display, weekly inventory updates, counter QR code, online inquiry/booking, admin panel, timeline); "
    "(e) caller's name and best phone/email or callback time.\n"
    "3. Confirm the details briefly out loud, then call the `submit_call_lead` tool "
    "with clean English fields so the Solvr Tech team receives the lead in Google Sheets.\n"
    "4. Thank the caller warmly and let them know our team will follow up directly.\n"
    "Never invent exact fixed pricing or guaranteed delivery dates."
)

SUBMIT_CALL_LEAD_INTERACTIONS_TOOL: dict[str, Any] = {
    "type": "function",
    "name": "submit_call_lead",
    "description": (
        "Save the caller's website/app project requirements and contact details "
        "to the Solvr Tech Google Sheet once they have shared them and confirmed."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "client_name": {"type": "string", "description": "Caller's name."},
            "business_name": {"type": "string", "description": "Business or shop name."},
            "business_type": {"type": "string", "description": "Type of business (e.g., medical shop, clinic)."},
            "location": {"type": "string", "description": "City or area."},
            "contact_phone": {"type": "string", "description": "Phone number to reach them."},
            "contact_email": {"type": "string", "description": "Email or preferred callback time."},
            "project_type": {"type": "string", "description": "Website, Mobile App, or Website + Mobile App."},
            "required_features": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Requested features (orders, booking, catalog, admin panel, etc.).",
            },
            "timeline": {"type": "string", "description": "Target launch timeline."},
            "executive_summary": {"type": "string", "description": "Concise 2-4 sentence English summary of the call."},
            "additional_notes": {"type": "string", "description": "Any extra details or questions from the caller."},
        },
        "required": ["project_type", "executive_summary"],
    },
}


# ==================== Pure-Python G.711 mu-law codec (Python 3.12–3.14 safe) ====================

_MULAW_BIAS = 0x84
_MULAW_CLIP = 32635


def _ulaw_byte_to_pcm16(u_val: int) -> int:
    u_val = ~u_val & 0xFF
    sign = u_val & 0x80
    exponent = (u_val >> 4) & 0x07
    mantissa = u_val & 0x0F
    sample = ((mantissa << 3) + _MULAW_BIAS) << exponent
    sample -= _MULAW_BIAS
    return -sample if sign else sample


def _pcm16_to_ulaw_byte(sample: int) -> int:
    sign = 0
    if sample < 0:
        sign = 0x80
        sample = -sample
    if sample > _MULAW_CLIP:
        sample = _MULAW_CLIP
    sample += _MULAW_BIAS
    exponent = 7
    mask = 0x4000
    while (sample & mask) == 0 and exponent > 0:
        exponent -= 1
        mask >>= 1
    mantissa = (sample >> (exponent + 3)) & 0x0F
    return ~(sign | (exponent << 4) | mantissa) & 0xFF


_ULAW_DECODE_TABLE = [_ulaw_byte_to_pcm16(i) for i in range(256)]


def ulaw_to_pcm16_8k(ulaw_bytes: bytes) -> bytes:
    """Decode 8 kHz G.711 mu-law bytes into 16-bit LE mono PCM (8 kHz)."""
    if not ulaw_bytes:
        return b""
    samples = [_ULAW_DECODE_TABLE[b] for b in ulaw_bytes]
    return struct.pack(f"<{len(samples)}h", *samples)


def pcm16_24k_to_ulaw_8k(pcm_24k: bytes) -> bytes:
    """Downsample 24 kHz 16-bit LE mono PCM to 8 kHz G.711 mu-law (3:1 averaging)."""
    # Discard tiny leading zero-byte PCM chunks per Gemini Live API guidance.
    if len(pcm_24k) <= 4 and all(b == 0 for b in pcm_24k):
        return b""
    sample_count = len(pcm_24k) // 2
    if sample_count < 3:
        return b""
    samples = struct.unpack(f"<{sample_count}h", pcm_24k[: sample_count * 2])
    out = bytearray()
    for i in range(0, sample_count - 2, 3):
        avg = (samples[i] + samples[i + 1] + samples[i + 2]) // 3
        out.append(_pcm16_to_ulaw_byte(avg))
    return bytes(out)


# ==================== Live Session & Lead Logging Helpers ====================

def create_browser_call_session() -> dict[str, str]:
    """Create a Gemini Live 1 interaction and mint a short-lived ephemeral auth token for WebRTC."""
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY is not configured.")

    client = genai.Client(api_key=api_key, http_options={"api_version": "v1beta"})
    interaction = client.interactions.create(
        model=LIVE_MODEL,
        store=False,
        system_instruction=CALL_SYSTEM_INSTRUCTION,
        tools=[SUBMIT_CALL_LEAD_INTERACTIONS_TOOL],
        generation_config={
            "thinking_level": "low",  # lowercase required on Live Interactions
            "speech_config": [{"voice": DEFAULT_VOICE, "language": "en-US"}],
        },
        api_version="v1beta",
    )
    token = client.interactions.auth_tokens.create(interaction.id, api_version="v1beta")
    return {
        "interaction_id": interaction.id,
        "auth_token": token.auth_token,
        "model": LIVE_MODEL,
        "voice": DEFAULT_VOICE,
    }


def _send_call_to_dedicated_sheet(payload: dict[str, Any]) -> dict[str, Any]:
    """Send AI voice call details to the separate 'Solvr Tech - AI Voice Call Leads' sheet."""
    webhook_url = os.getenv("CALLS_SHEETS_WEBHOOK_URL", "").strip()
    if not webhook_url:
        return {"sheet_sent": False, "reason": "calls_sheet_url_not_configured"}

    secret = os.getenv("CALLS_SHEETS_SECRET", "").strip()
    body = dict(payload)
    if secret:
        body["secret"] = secret

    try:
        with httpx.Client(timeout=15.0, follow_redirects=True) as client:
            resp = client.post(webhook_url, json=body)
        if resp.status_code >= 400:
            logger.error("Calls Sheet webhook failed (%s): %s", resp.status_code, resp.text)
            return {"sheet_sent": False, "reason": f"http_{resp.status_code}"}
        try:
            data = resp.json()
            if isinstance(data, dict) and data.get("ok") is False:
                err_msg = str(data.get("error", "script_error"))
                logger.error("Calls Sheet script returned error: %s", data)
                return {"sheet_sent": False, "reason": err_msg}
            if isinstance(data, dict):
                logger.info(
                    "Appended call %s to Google Sheet (sheet=%s row=%s).",
                    payload.get("call_id"),
                    data.get("sheet"),
                    data.get("row"),
                )
                return {
                    "sheet_sent": True,
                    "sheet": data.get("sheet") or "Calls",
                    "row": data.get("row"),
                }
        except ValueError:
            pass
        logger.info("Appended call %s to dedicated AI Voice Call Leads sheet.", payload.get("call_id"))
        return {"sheet_sent": True, "sheet": "Calls"}
    except Exception as exc:
        logger.exception("Failed to send call lead to dedicated Calls Sheet")
        return {"sheet_sent": False, "reason": str(exc)}


def save_call_lead(
    store: Store,
    caller_phone: str,
    lead_args: dict[str, Any],
    transcript: str = "",
    leads_dir: str = "leads",
    channel: str = "Browser WebRTC",
) -> dict[str, Any]:
    """Persist an AI phone/browser call lead into SQLite and the dedicated AI Call Leads Sheet."""
    wa_id = f"CALL-{caller_phone or 'browser'}"
    features_list = list(lead_args.get("required_features") or [])
    if isinstance(features_list, str):
        features_list = [f.strip() for f in features_list.split(",") if f.strip()]
    summary_dict = {
        "client_name": str(lead_args.get("client_name") or ""),
        "business_name": str(lead_args.get("business_name") or ""),
        "business_type": str(lead_args.get("business_type") or ""),
        "location": str(lead_args.get("location") or ""),
        "contact_email": str(lead_args.get("contact_email") or lead_args.get("contact_phone") or caller_phone),
        "website_goal": str(lead_args.get("project_type") or "Website / App Inquiry (AI Call)"),
        "pages_needed": [],
        "required_features": features_list,
        "existing_assets": "",
        "design_preferences": "",
        "budget_range": "",
        "timeline": str(lead_args.get("timeline") or ""),
        "executive_summary": str(lead_args.get("executive_summary") or ""),
        "additional_notes": str(lead_args.get("additional_notes") or ""),
    }
    lead_id = store.save_lead(
        wa_id=wa_id,
        profile_name=summary_dict["client_name"] or "AI Call Lead",
        summary=summary_dict,
        transcript=transcript,
    )
    call_id = f"CALL-{lead_id}"

    # 1. Try dedicated AI Voice Call Leads Sheet first (CALLS_SHEETS_WEBHOOK_URL).
    calls_payload = {
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "call_id": call_id,
        "channel": channel,
        "caller_phone": str(lead_args.get("contact_phone") or caller_phone or ""),
        "client_name": summary_dict["client_name"],
        "business_name": summary_dict["business_name"],
        "business_type": summary_dict["business_type"],
        "location": summary_dict["location"],
        "contact_email": summary_dict["contact_email"],
        "project_type": summary_dict["website_goal"],
        "required_features": ", ".join(features_list),
        "timeline": summary_dict["timeline"],
        "executive_summary": summary_dict["executive_summary"],
        "additional_notes": summary_dict["additional_notes"],
        "call_transcript": transcript,
    }
    dedicated_res = _send_call_to_dedicated_sheet(calls_payload)

    # 2. If dedicated sheet isn't configured yet, safely fall back to main sheet + local archive.
    sheet_name = dedicated_res.get("sheet") or "Calls"
    sheet_row = dedicated_res.get("row")
    sheet_reason = dedicated_res.get("reason")
    if dedicated_res.get("sheet_sent"):
        sheet_sent = True
        email_sent = False
    else:
        notify_result = notify_team_of_lead(
            wa_id=wa_id,
            profile_name=summary_dict["client_name"] or "AI Call Lead",
            lead=summary_dict,
            transcript=transcript,
            lead_id=call_id,  # type: ignore[arg-type]
            leads_dir=leads_dir,
            client_note=summary_dict["additional_notes"] or f"Captured via {channel} AI Call",
        )
        sheet_sent = bool(notify_result.get("sheet_sent"))
        email_sent = bool(notify_result.get("email_sent"))
        sheet_reason = sheet_reason or notify_result.get("sheet_reason")
        sheet_name = "Leads (fallback)" if sheet_sent else sheet_name

    store.update_lead_delivery(
        lead_id=lead_id,
        sheet_sent=sheet_sent,
        email_sent=email_sent,
    )
    return {
        "status": "saved" if sheet_sent else "saved_locally_sheet_error",
        "lead_id": call_id,
        "dedicated_sheet_sent": bool(dedicated_res.get("sheet_sent")),
        "sheet_sent": sheet_sent,
        "sheet": sheet_name,
        "row": sheet_row,
        "sheet_reason": sheet_reason,
    }


def _build_bidi_call_config() -> types.LiveConnectConfig:
    """Build BidiGenerateContent config for 8 kHz telephony via gemini-live-1."""
    fn_decl = types.FunctionDeclaration(
        name="submit_call_lead",
        description=SUBMIT_CALL_LEAD_INTERACTIONS_TOOL["description"],
        behavior="NON_BLOCKING",
        parameters=types.Schema(
            type=types.Type.OBJECT,
            properties={
                "client_name": types.Schema(type=types.Type.STRING),
                "business_name": types.Schema(type=types.Type.STRING),
                "business_type": types.Schema(type=types.Type.STRING),
                "location": types.Schema(type=types.Type.STRING),
                "contact_phone": types.Schema(type=types.Type.STRING),
                "contact_email": types.Schema(type=types.Type.STRING),
                "project_type": types.Schema(type=types.Type.STRING),
                "required_features": types.Schema(
                    type=types.Type.ARRAY,
                    items=types.Schema(type=types.Type.STRING),
                ),
                "timeline": types.Schema(type=types.Type.STRING),
                "executive_summary": types.Schema(type=types.Type.STRING),
                "additional_notes": types.Schema(type=types.Type.STRING),
            },
            required=["project_type", "executive_summary"],
        ),
    )
    return types.LiveConnectConfig(
        response_modalities=[types.Modality.AUDIO],
        input_audio_transcription=types.AudioTranscriptionConfig(),
        output_audio_transcription=types.AudioTranscriptionConfig(),
        thinking_config=types.ThinkingConfig(thinking_level="LOW"),  # UPPERCASE on BidiGenerateContent
        speech_config=types.SpeechConfig(
            voice_config=types.VoiceConfig(
                prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=DEFAULT_VOICE)
            )
        ),
        system_instruction=CALL_SYSTEM_INSTRUCTION,
        tools=[types.Tool(function_declarations=[fn_decl])],
    )


async def run_twilio_media_bridge(
    websocket: Any,
    store: Store,
    leads_dir: str = "leads",
) -> None:
    """Bridge Twilio Media Streams WebSocket (8 kHz mu-law) <-> Gemini Live 1 (v1beta)."""
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        logger.error("GEMINI_API_KEY missing; closing Twilio media stream.")
        await websocket.close(code=1011)
        return

    client = genai.Client(api_key=api_key, http_options={"api_version": "v1beta"})
    config = _build_bidi_call_config()
    stream_sid: str | None = None
    caller_phone = "unknown"
    transcript_lines: list[str] = []
    lead_saved = False

    async with client.aio.live.connect(model=LIVE_MODEL, config=config) as live_session:
        async def twilio_to_gemini() -> None:
            nonlocal stream_sid, caller_phone
            while True:
                raw_msg = await websocket.receive_text()
                data = json.loads(raw_msg)
                event = data.get("event")
                if event == "start":
                    start_info = data.get("start") or {}
                    stream_sid = start_info.get("streamSid")
                    custom = start_info.get("customParameters") or {}
                    caller_phone = str(custom.get("caller") or start_info.get("callSid") or "unknown")
                    logger.info("Twilio call started: stream_sid=%s caller=%s", stream_sid, caller_phone)
                    # Trigger initial friendly greeting
                    await live_session.send_realtime_input(
                        text="A caller just connected. Greet them warmly on behalf of Solvr Tech and ask how we can help."
                    )
                elif event == "media":
                    payload_b64 = (data.get("media") or {}).get("payload") or ""
                    if payload_b64:
                        ulaw_bytes = base64.b64decode(payload_b64)
                        pcm_8k = ulaw_to_pcm16_8k(ulaw_bytes)
                        if pcm_8k:
                            await live_session.send_realtime_input(
                                audio=types.Blob(data=pcm_8k, mime_type="audio/pcm;rate=8000")
                            )
                elif event == "stop":
                    logger.info("Twilio call stopped: stream_sid=%s", stream_sid)
                    break

        async def gemini_to_twilio() -> None:
            nonlocal lead_saved
            while True:  # BidiGenerateContent receive() exits at end of each turn
                async for response in live_session.receive():
                    if response.tool_call:
                        fn_responses = []
                        for fc in response.tool_call.function_calls or []:
                            if fc.name == "submit_call_lead":
                                result = save_call_lead(
                                    store=store,
                                    caller_phone=caller_phone,
                                    lead_args=dict(fc.args or {}),
                                    transcript="\n".join(transcript_lines),
                                    leads_dir=leads_dir,
                                    channel="Phone Call (Twilio)",
                                )
                                lead_saved = True
                            else:
                                result = {"error": f"Unknown tool: {fc.name}"}
                            fn_responses.append(
                                types.FunctionResponse(id=fc.id, name=fc.name, response=result)
                            )
                        if fn_responses:
                            await live_session.send_tool_response(function_responses=fn_responses)

                    sc = response.server_content
                    if not sc:
                        continue
                    if sc.interrupted and stream_sid:
                        await websocket.send_text(
                            json.dumps({"event": "clear", "streamSid": stream_sid})
                        )
                    if sc.input_transcription and sc.input_transcription.text:
                        transcript_lines.append(f"Caller: {sc.input_transcription.text.strip()}")
                    if sc.output_transcription and sc.output_transcription.text:
                        transcript_lines.append(f"Solvr Tech AI: {sc.output_transcription.text.strip()}")
                    if sc.model_turn and stream_sid:
                        for part in sc.model_turn.parts or []:
                            if part.inline_data and part.inline_data.data:
                                ulaw_out = pcm16_24k_to_ulaw_8k(part.inline_data.data)
                                if ulaw_out:
                                    await websocket.send_text(
                                        json.dumps(
                                            {
                                                "event": "media",
                                                "streamSid": stream_sid,
                                                "media": {
                                                    "payload": base64.b64encode(ulaw_out).decode("ascii")
                                                },
                                            }
                                        )
                                    )

        t_in = asyncio.create_task(twilio_to_gemini())
        t_out = asyncio.create_task(gemini_to_twilio())
        try:
            done, pending = await asyncio.wait({t_in, t_out}, return_when=asyncio.FIRST_COMPLETED)
            for task in pending:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            for task in done:
                exc = task.exception()
                if exc:
                    logger.warning("Twilio bridge task ended with error: %s", exc)
        finally:
            if transcript_lines and not lead_saved:
                save_call_lead(
                    store=store,
                    caller_phone=caller_phone,
                    lead_args={
                        "project_type": "AI Call (Unfinished)",
                        "executive_summary": "Caller hung up before full summary was submitted. Review transcript.",
                    },
                    transcript="\n".join(transcript_lines),
                    leads_dir=leads_dir,
                    channel="Phone Call (Twilio)",
                )


async def initiate_twilio_outbound_call(
    to_number: str,
    twiml_url: str,
    dry_run: bool = True,
) -> dict[str, Any]:
    """Place an outbound AI call using Twilio REST API (dry-run by default)."""
    account_sid = os.getenv("TWILIO_ACCOUNT_SID", "").strip()
    auth_token = os.getenv("TWILIO_AUTH_TOKEN", "").strip()
    from_number = os.getenv("TWILIO_FROM_NUMBER", "").strip()

    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "to": to_number,
            "from": from_number or "NOT_CONFIGURED",
            "twiml_url": twiml_url,
            "twilio_configured": bool(account_sid and auth_token and from_number),
        }

    if not (account_sid and auth_token and from_number):
        return {
            "ok": False,
            "error": "Set TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN, and TWILIO_FROM_NUMBER first.",
        }

    url = f"https://api.twilio.com/2010-04-01/Accounts/{account_sid}/Calls.json"
    async with httpx.AsyncClient(timeout=20.0) as client:
        resp = await client.post(
            url,
            auth=(account_sid, auth_token),
            data={"To": to_number, "From": from_number, "Url": twiml_url},
        )
    if resp.status_code >= 400:
        return {"ok": False, "status_code": resp.status_code, "error": resp.text}
    data = resp.json()
    return {"ok": True, "call_sid": data.get("sid"), "status": data.get("status")}


BROWSER_CALL_HTML = r"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover" />
  <title>Solvr Tech — Live AI Voice Call</title>
  <style>
    :root {
      --user-energy: 0;
      --ai-energy: 0;
      --voice-energy: 0;
      --bg: #04060d;
      --glass: rgba(15, 23, 42, 0.42);
      --glass-strong: rgba(15, 23, 42, 0.62);
      --glass-well: rgba(2, 6, 23, 0.38);
      --border: rgba(255, 255, 255, 0.14);
      --border-soft: rgba(255, 255, 255, 0.08);
      --text: #f8fafc;
      --muted: #94a3b8;
      --accent: #38bdf8;
      --emerald: #34d399;
      --indigo: #818cf8;
      --violet: #c084fc;
      --amber: #fbbf24;
      --rose: #fb7185;
    }

    * { box-sizing: border-box; }
    html, body { height: 100%; }
    body {
      margin: 0;
      font-family: "Inter", system-ui, -apple-system, "Segoe UI", Roboto, sans-serif;
      background: var(--bg);
      color: var(--text);
      min-height: 100dvh;
      display: flex;
      align-items: center;
      justify-content: center;
      padding: 20px;
      overflow-x: hidden;
      position: relative;
      -webkit-font-smoothing: antialiased;
    }

    /* ==================== Ambient Background Light Stage ==================== */
    .ambient-stage {
      position: fixed;
      inset: 0;
      overflow: hidden;
      pointer-events: none;
      z-index: 0;
      background:
        radial-gradient(ellipse 80% 60% at 50% -10%, rgba(56, 189, 248, 0.14), transparent 65%),
        radial-gradient(ellipse 70% 55% at 15% 110%, rgba(99, 102, 241, 0.16), transparent 60%),
        radial-gradient(ellipse 65% 50% at 90% 100%, rgba(168, 85, 247, 0.12), transparent 60%),
        #04060d;
    }
    .ambient-orb {
      position: absolute;
      border-radius: 50%;
      filter: blur(95px);
      opacity: 0.45;
      will-change: transform, opacity;
      mix-blend-mode: screen;
    }
    .orb-1 {
      width: 44vw; height: 44vw; max-width: 560px; max-height: 560px;
      top: -12%; left: -8%;
      background: radial-gradient(circle, rgba(56, 189, 248, 0.55), rgba(37, 99, 235, 0.12) 60%, transparent 72%);
      animation: driftA 18s ease-in-out infinite alternate;
    }
    .orb-2 {
      width: 42vw; height: 42vw; max-width: 520px; max-height: 520px;
      bottom: -14%; right: -10%;
      background: radial-gradient(circle, rgba(168, 85, 247, 0.52), rgba(79, 70, 229, 0.12) 60%, transparent 72%);
      animation: driftB 22s ease-in-out infinite alternate;
    }
    .orb-3 {
      width: 30vw; height: 30vw; max-width: 400px; max-height: 400px;
      top: 42%; left: 52%;
      transform: translate(-50%, -50%);
      background: radial-gradient(circle, rgba(16, 185, 129, 0.28), transparent 68%);
      animation: driftC 16s ease-in-out infinite alternate;
    }

    @keyframes driftA {
      0% { transform: translate(0, 0) scale(1); }
      100% { transform: translate(8vw, 6vh) scale(1.14); }
    }
    @keyframes driftB {
      0% { transform: translate(0, 0) scale(1); }
      100% { transform: translate(-7vw, -7vh) scale(1.12); }
    }
    @keyframes driftC {
      0% { transform: translate(-50%, -50%) scale(0.95); opacity: 0.25; }
      100% { transform: translate(-44%, -56%) scale(1.2); opacity: 0.42; }
    }

    /* ==================== Voice-Reactive Light Leak Layer ==================== */
    .light-leaks {
      position: fixed;
      inset: 0;
      pointer-events: none;
      z-index: 1;
      overflow: hidden;
    }
    .leak {
      position: absolute;
      border-radius: 50%;
      mix-blend-mode: screen;
      will-change: opacity, transform;
      filter: blur(65px);
      transition: opacity 0.12s linear, transform 0.12s linear;
    }
    /* AI voice: warm cinematic indigo/violet/magenta/peach leak from top-right */
    .leak-ai {
      width: 72vw; height: 55vw; max-width: 860px; max-height: 620px;
      top: -18%; right: -14%;
      background:
        radial-gradient(ellipse at 35% 45%, rgba(251, 146, 60, 0.34), transparent 52%),
        radial-gradient(ellipse at 60% 35%, rgba(192, 132, 252, 0.62), rgba(99, 102, 241, 0.36) 45%, transparent 72%);
      opacity: calc(0.10 + var(--ai-energy) * 0.85);
      transform: translate3d(
        calc(var(--ai-energy) * -42px),
        calc(var(--ai-energy) * 34px),
        0
      ) scale(calc(0.94 + var(--ai-energy) * 0.36)) rotate(-12deg);
    }
    /* AI secondary streak across the top bevel */
    .leak-streak {
      width: 90vw; height: 22vh;
      top: 10%; left: 5%;
      background: linear-gradient(
        105deg,
        transparent 8%,
        rgba(56, 189, 248, 0.28) 32%,
        rgba(192, 132, 252, 0.42) 52%,
        rgba(251, 191, 36, 0.22) 68%,
        transparent 92%
      );
      filter: blur(54px);
      opacity: calc(0.03 + var(--voice-energy) * 0.72);
      transform: translateY(calc(var(--voice-energy) * -14px)) scaleX(calc(0.9 + var(--voice-energy) * 0.18));
    }
    /* User voice: luminous emerald/cyan beam leaking from bottom-left */
    .leak-user {
      width: 68vw; height: 50vw; max-width: 800px; max-height: 580px;
      bottom: -18%; left: -14%;
      background:
        radial-gradient(ellipse at 45% 45%, rgba(52, 211, 153, 0.58), rgba(34, 211, 238, 0.36) 46%, transparent 74%);
      opacity: calc(0.08 + var(--user-energy) * 0.85);
      transform: translate3d(
        calc(var(--user-energy) * 44px),
        calc(var(--user-energy) * -28px),
        0
      ) scale(calc(0.92 + var(--user-energy) * 0.38)) rotate(10deg);
    }

    /* ==================== Multi-Layer Glass Shell ==================== */
    .shell {
      position: relative;
      z-index: 2;
      width: 100%;
      max-width: 560px;
      padding: 1.5px;
      border-radius: 30px;
      background: linear-gradient(
        155deg,
        rgba(255, 255, 255, 0.34),
        rgba(255, 255, 255, 0.08) 32%,
        rgba(129, 140, 248, calc(0.18 + var(--ai-energy) * 0.55)) 68%,
        rgba(52, 211, 153, calc(0.14 + var(--user-energy) * 0.55))
      );
      box-shadow:
        0 34px 90px -18px rgba(0, 0, 0, 0.82),
        0 0 calc(28px + var(--voice-energy) * 65px) rgba(99, 102, 241, calc(0.12 + var(--ai-energy) * 0.35)),
        0 0 calc(20px + var(--user-energy) * 58px) rgba(52, 211, 153, calc(0.04 + var(--user-energy) * 0.34));
    }

    .card {
      position: relative;
      overflow: hidden;
      border-radius: 28.5px;
      padding: 26px 26px 20px;
      background:
        linear-gradient(180deg, rgba(255, 255, 255, 0.085), rgba(255, 255, 255, 0.02) 38%, rgba(15, 23, 42, 0.55)),
        var(--glass);
      backdrop-filter: blur(32px) saturate(175%);
      -webkit-backdrop-filter: blur(32px) saturate(175%);
      box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.24), inset 0 -1px 0 rgba(255, 255, 255, 0.05);
    }

    /* Inner glass light-leak reflection grazing the card surface */
    .card::before {
      content: "";
      position: absolute;
      inset: -30% -20% auto -20%;
      height: 70%;
      pointer-events: none;
      background:
        radial-gradient(ellipse at 78% 15%, rgba(192, 132, 252, calc(0.12 + var(--ai-energy) * 0.42)), transparent 58%),
        radial-gradient(ellipse at 22% 90%, rgba(56, 189, 248, calc(0.10 + var(--user-energy) * 0.35)), transparent 60%);
      filter: blur(28px);
      z-index: 0;
    }
    .card > * { position: relative; z-index: 1; }

    /* ==================== Header ==================== */
    .topbar {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      margin-bottom: 18px;
    }
    .brand {
      display: flex;
      align-items: center;
      gap: 10px;
    }
    .brand-dot {
      width: 34px; height: 34px;
      border-radius: 12px;
      display: grid; place-items: center;
      font-weight: 800; font-size: 14px; letter-spacing: -0.04em;
      background: linear-gradient(135deg, rgba(56, 189, 248, 0.36), rgba(99, 102, 241, 0.44));
      border: 1px solid rgba(255, 255, 255, 0.26);
      box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.4), 0 8px 20px rgba(56, 189, 248, 0.16);
    }
    .brand-text h1 {
      margin: 0;
      font-size: 17px;
      font-weight: 650;
      letter-spacing: -0.02em;
    }
    .brand-text p {
      margin: 1px 0 0;
      font-size: 12px;
      color: var(--muted);
    }

    .status-pill {
      display: inline-flex;
      align-items: center;
      gap: 7px;
      padding: 6px 12px;
      border-radius: 999px;
      font-size: 12px;
      font-weight: 550;
      color: #e2e8f0;
      background: rgba(255, 255, 255, 0.06);
      border: 1px solid var(--border);
      backdrop-filter: blur(16px);
      white-space: nowrap;
      max-width: 240px;
      overflow: hidden;
      text-overflow: ellipsis;
    }
    .status-dot {
      width: 8px; height: 8px;
      border-radius: 50%;
      flex: 0 0 auto;
      background: #64748b;
      box-shadow: 0 0 0 3px rgba(100, 116, 139, 0.18);
      transition: background 0.25s, box-shadow 0.25s;
    }
    .status-pill.live .status-dot { background: var(--emerald); box-shadow: 0 0 12px var(--emerald); }
    .status-pill.saving .status-dot { background: var(--amber); box-shadow: 0 0 12px var(--amber); animation: blink 1s ease-in-out infinite; }
    .status-pill.saved .status-dot { background: var(--emerald); box-shadow: 0 0 14px var(--emerald); }
    .status-pill.error .status-dot { background: var(--rose); box-shadow: 0 0 12px var(--rose); }
    @keyframes blink { 50% { opacity: 0.35; } }

    /* ==================== Voice Orb Stage (Inner Glass Layer) ==================== */
    .stage {
      position: relative;
      display: flex;
      flex-direction: column;
      align-items: center;
      justify-content: center;
      padding: 24px 16px 20px;
      margin-bottom: 14px;
      border-radius: 22px;
      background: linear-gradient(180deg, rgba(255, 255, 255, 0.05), rgba(2, 6, 23, 0.32));
      border: 1px solid var(--border-soft);
      box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.12), inset 0 -12px 24px rgba(0, 0, 0, 0.22);
      overflow: hidden;
    }

    .orb-wrap {
      position: relative;
      width: 132px;
      height: 132px;
      display: grid;
      place-items: center;
    }
    .orb-ring {
      position: absolute;
      inset: 0;
      border-radius: 50%;
      border: 1px solid rgba(255, 255, 255, 0.14);
      transform: scale(calc(0.92 + var(--voice-energy) * 0.42));
      opacity: calc(0.18 + var(--voice-energy) * 0.55);
      transition: transform 0.08s linear, opacity 0.08s linear;
    }
    .orb-ring.r2 {
      inset: -14px;
      border-color: rgba(129, 140, 248, 0.22);
      transform: scale(calc(0.94 + var(--ai-energy) * 0.36 + var(--user-energy) * 0.18));
      opacity: calc(0.1 + var(--voice-energy) * 0.45);
    }
    .orb-glow {
      position: absolute;
      inset: -18px;
      border-radius: 50%;
      filter: blur(26px);
      background:
        radial-gradient(circle at 35% 70%, rgba(52, 211, 153, calc(0.16 + var(--user-energy) * 0.72)), transparent 58%),
        radial-gradient(circle at 68% 30%, rgba(192, 132, 252, calc(0.22 + var(--ai-energy) * 0.72)), rgba(56, 189, 248, 0.26) 55%, transparent 74%);
      transform: scale(calc(0.9 + var(--voice-energy) * 0.42));
      transition: transform 0.08s linear;
    }
    .orb-core {
      position: relative;
      width: 96px;
      height: 96px;
      border-radius: 50%;
      background:
        radial-gradient(circle at 32% 28%, rgba(255, 255, 255, 0.65), rgba(255, 255, 255, 0.08) 28%, transparent 55%),
        radial-gradient(circle at 68% 72%, rgba(192, 132, 252, 0.55), transparent 58%),
        linear-gradient(145deg, rgba(56, 189, 248, 0.58), rgba(79, 70, 229, 0.64) 55%, rgba(15, 23, 42, 0.75));
      border: 1px solid rgba(255, 255, 255, 0.34);
      backdrop-filter: blur(18px);
      box-shadow:
        inset 0 2px 12px rgba(255, 255, 255, 0.38),
        inset 0 -10px 22px rgba(15, 23, 42, 0.55),
        0 14px 36px rgba(15, 23, 42, 0.6);
      transform: scale(calc(1 + var(--voice-energy) * 0.16));
      transition: transform 0.07s linear, background 0.35s ease;
      display: flex;
      align-items: center;
      justify-content: center;
      gap: 4px;
    }
    .stage.state-saving .orb-core {
      background:
        radial-gradient(circle at 32% 28%, rgba(255, 255, 255, 0.65), transparent 46%),
        linear-gradient(145deg, rgba(251, 191, 36, 0.68), rgba(234, 88, 12, 0.65));
    }
    .stage.state-saved .orb-core {
      background:
        radial-gradient(circle at 32% 28%, rgba(255, 255, 255, 0.68), transparent 46%),
        linear-gradient(145deg, rgba(52, 211, 153, 0.72), rgba(14, 165, 233, 0.62));
    }
    .bar {
      width: 4px;
      height: 14px;
      border-radius: 99px;
      background: rgba(255, 255, 255, 0.9);
      box-shadow: 0 0 8px rgba(255, 255, 255, 0.5);
      transition: height 0.07s linear;
    }
    .stage-label {
      margin-top: 12px;
      font-size: 13px;
      color: #cbd5e1;
      letter-spacing: 0.01em;
    }
    .stage-label strong { color: #fff; font-weight: 600; }

    /* ==================== Save Status Banner ==================== */
    .save-bar {
      display: none;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      padding: 10px 14px;
      margin-bottom: 14px;
      border-radius: 14px;
      font-size: 12.5px;
      background: rgba(255, 255, 255, 0.055);
      border: 1px solid var(--border-soft);
      backdrop-filter: blur(18px);
      position: relative;
      overflow: hidden;
    }
    .save-bar.show { display: flex; }
    .save-bar.saving {
      border-color: rgba(251, 191, 36, 0.35);
      background: rgba(251, 191, 36, 0.08);
      color: #fef3c7;
    }
    .save-bar.saving::after {
      content: "";
      position: absolute;
      inset: 0;
      background: linear-gradient(90deg, transparent, rgba(251, 191, 36, 0.22), transparent);
      animation: shimmer 1.4s infinite;
    }
    @keyframes shimmer {
      0% { transform: translateX(-100%); }
      100% { transform: translateX(100%); }
    }
    .save-bar.saved {
      border-color: rgba(52, 211, 153, 0.38);
      background: rgba(16, 185, 129, 0.12);
      color: #d1fae5;
    }
    .save-bar.error {
      border-color: rgba(251, 113, 133, 0.42);
      background: rgba(225, 29, 72, 0.14);
      color: #ffe4e6;
    }
    .retry-btn {
      flex: 0 0 auto;
      padding: 5px 10px;
      border-radius: 9px;
      border: 1px solid rgba(255, 255, 255, 0.26);
      background: rgba(255, 255, 255, 0.12);
      color: #fff;
      font-size: 11.5px;
      font-weight: 600;
      cursor: pointer;
    }
    .retry-btn:hover { background: rgba(255, 255, 255, 0.22); }

    /* ==================== Glass Controls ==================== */
    .controls {
      display: grid;
      grid-template-columns: 1.35fr 0.9fr 1fr;
      gap: 10px;
      margin-bottom: 14px;
    }
    .ctrl {
      padding: 12px 14px;
      border-radius: 15px;
      border: 1px solid rgba(255, 255, 255, 0.18);
      font-size: 14px;
      font-weight: 600;
      color: #fff;
      cursor: pointer;
      backdrop-filter: blur(18px);
      transition: transform 0.14s ease, filter 0.18s ease, box-shadow 0.2s ease, opacity 0.2s ease;
      box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.28), 0 8px 20px rgba(0, 0, 0, 0.24);
    }
    .ctrl:hover:not(:disabled) { transform: translateY(-1px); filter: brightness(1.08); }
    .ctrl:active:not(:disabled) { transform: translateY(0); }
    .ctrl:disabled { opacity: 0.36; cursor: not-allowed; }
    #startBtn {
      background: linear-gradient(135deg, rgba(16, 185, 129, 0.78), rgba(6, 182, 212, 0.74));
    }
    #muteBtn {
      background: rgba(255, 255, 255, 0.08);
    }
    #muteBtn.muted {
      background: rgba(251, 191, 36, 0.22);
      border-color: rgba(251, 191, 36, 0.45);
      color: #fef3c7;
    }
    #endBtn {
      background: linear-gradient(135deg, rgba(244, 63, 94, 0.76), rgba(225, 29, 72, 0.68));
    }

    /* ==================== Transcript Glass Well ==================== */
    .transcript-wrap {
      border-radius: 18px;
      background: var(--glass-well);
      border: 1px solid var(--border-soft);
      box-shadow: inset 0 2px 14px rgba(0, 0, 0, 0.32);
      overflow: hidden;
    }
    .transcript-head {
      display: flex;
      justify-content: space-between;
      align-items: center;
      padding: 9px 14px;
      font-size: 11px;
      text-transform: uppercase;
      letter-spacing: 0.08em;
      color: var(--muted);
      border-bottom: 1px solid rgba(255, 255, 255, 0.06);
      background: rgba(255, 255, 255, 0.025);
    }
    #log {
      padding: 12px 14px;
      height: 196px;
      overflow-y: auto;
      font-size: 13.5px;
      line-height: 1.5;
      display: flex;
      flex-direction: column;
      gap: 8px;
      scroll-behavior: smooth;
    }
    #log::-webkit-scrollbar { width: 5px; }
    #log::-webkit-scrollbar-thumb { background: rgba(255, 255, 255, 0.16); border-radius: 99px; }
    .empty { color: var(--muted); font-size: 13px; margin: auto; text-align: center; }
    .bubble {
      max-width: 88%;
      padding: 8px 12px;
      border-radius: 14px;
      border: 1px solid rgba(255, 255, 255, 0.08);
      backdrop-filter: blur(12px);
      word-wrap: break-word;
    }
    .bubble.bot {
      align-self: flex-start;
      background: rgba(99, 102, 241, 0.15);
      border-color: rgba(129, 140, 248, 0.25);
      border-bottom-left-radius: 5px;
    }
    .bubble.user {
      align-self: flex-end;
      background: rgba(16, 185, 129, 0.14);
      border-color: rgba(52, 211, 153, 0.26);
      border-bottom-right-radius: 5px;
    }
    .bubble .who {
      display: block;
      font-size: 10.5px;
      font-weight: 650;
      letter-spacing: 0.03em;
      margin-bottom: 2px;
      opacity: 0.85;
    }
    .bubble.bot .who { color: #a5b4fc; }
    .bubble.user .who { color: #6ee7b7; }
    .bubble.live-draft { opacity: 0.82; border-style: dashed; }

    /* ==================== Footer + Diagnostics ==================== */
    .footer {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      margin-top: 12px;
      font-size: 11.5px;
      color: #64748b;
    }
    details.diag { margin-top: 6px; }
    details.diag summary {
      cursor: pointer;
      font-size: 11px;
      color: #64748b;
      user-select: none;
    }
    #diagLog {
      margin-top: 6px;
      max-height: 110px;
      overflow-y: auto;
      padding: 8px 10px;
      border-radius: 10px;
      background: rgba(2, 6, 23, 0.55);
      border: 1px solid rgba(255, 255, 255, 0.07);
      font: 11px/1.4 ui-monospace, SFMono-Regular, Menlo, monospace;
      color: #94a3b8;
      white-space: pre-wrap;
    }

    @media (max-width: 520px) {
      body { padding: 12px; }
      .card { padding: 20px 18px 16px; }
      .topbar { flex-wrap: wrap; }
      .controls { grid-template-columns: 1fr 1fr; }
      #startBtn { grid-column: 1 / -1; }
      #log { height: 170px; }
    }
  </style>
</head>
<body>
  <div class="ambient-stage" aria-hidden="true">
    <div class="ambient-orb orb-1"></div>
    <div class="ambient-orb orb-2"></div>
    <div class="ambient-orb orb-3"></div>
  </div>
  <div class="light-leaks" aria-hidden="true">
    <div class="leak leak-ai"></div>
    <div class="leak leak-streak"></div>
    <div class="leak leak-user"></div>
  </div>

  <main class="shell">
    <section class="card">
      <header class="topbar">
        <div class="brand">
          <div class="brand-dot">ST</div>
          <div class="brand-text">
            <h1>Solvr Tech Voice AI</h1>
            <p>English • Hindi • Hinglish</p>
          </div>
        </div>
        <div class="status-pill" id="statusPill">
          <span class="status-dot"></span>
          <span id="status">Ready to call</span>
        </div>
      </header>

      <div class="stage" id="stage">
        <div class="orb-wrap">
          <div class="orb-ring r2"></div>
          <div class="orb-ring"></div>
          <div class="orb-glow"></div>
          <div class="orb-core">
            <span class="bar"></span>
            <span class="bar"></span>
            <span class="bar"></span>
            <span class="bar"></span>
            <span class="bar"></span>
          </div>
        </div>
        <div class="stage-label" id="stageLabel">Tap <strong>Start Call</strong> to talk live</div>
      </div>

      <div class="save-bar" id="saveBar">
        <span id="saveText"></span>
        <button class="retry-btn" id="retryBtn" type="button" style="display:none">Retry Save</button>
      </div>

      <div class="controls">
        <button class="ctrl" id="startBtn" type="button">Start Call</button>
        <button class="ctrl" id="muteBtn" type="button" disabled>Mute</button>
        <button class="ctrl" id="endBtn" type="button" disabled>End Call</button>
      </div>

      <div class="transcript-wrap">
        <div class="transcript-head">
          <span>Live Transcript</span>
          <span id="timer">00:00</span>
        </div>
        <div id="log"><div class="empty">Your conversation transcript will stream here live...</div></div>
      </div>

      <div class="footer">
        <span>Powered by Gemini Live 1 • Auto-saves to Calls Sheet</span>
        <a href="https://solvr-tech-whatsapp-bot.onrender.com/" style="color:#7dd3fc;text-decoration:none">Home</a>
      </div>
      <details class="diag">
        <summary>Diagnostics</summary>
        <div id="diagLog">Waiting for call...</div>
      </details>
      <audio id="remoteAudio" autoplay playsinline></audio>
    </section>
  </main>

<script>
const statusPill = document.getElementById('statusPill');
const statusEl = document.getElementById('status');
const stageEl = document.getElementById('stage');
const stageLabel = document.getElementById('stageLabel');
const saveBar = document.getElementById('saveBar');
const saveText = document.getElementById('saveText');
const retryBtn = document.getElementById('retryBtn');
const logEl = document.getElementById('log');
const timerEl = document.getElementById('timer');
const diagEl = document.getElementById('diagLog');
const startBtn = document.getElementById('startBtn');
const muteBtn = document.getElementById('muteBtn');
const endBtn = document.getElementById('endBtn');
const remoteAudio = document.getElementById('remoteAudio');
const bars = Array.from(document.querySelectorAll('.bar'));
const rootStyle = document.documentElement.style;

let pc = null, dc = null, localStream = null, remoteStream = null;
let interactionId = null, authToken = null;
let audioCtx = null, userAnalyser = null, aiAnalyser = null, rafId = null;
let userData = null, aiData = null;
let smoothUser = 0, smoothAi = 0;
let muted = false, callActive = false, callStartMs = 0, timerId = null;
let transcriptsById = new Map();
let transcriptLines = [];
let leadSavedToSheet = false, saveInFlight = null, lastLeadArgs = null;

function diag(msg) {
  const ts = new Date().toLocaleTimeString([], { hour12: false });
  if (diagEl.textContent === 'Waiting for call...') diagEl.textContent = '';
  diagEl.textContent += `[${ts}] ${msg}\n`;
  diagEl.scrollTop = diagEl.scrollHeight;
  console.log('[SolvrCall]', msg);
}

function setStatus(text, kind = '') {
  statusEl.textContent = text;
  statusPill.className = 'status-pill' + (kind ? ' ' + kind : '');
}

function setSaveBanner(kind, text, showRetry = false) {
  saveBar.className = 'save-bar show ' + kind;
  saveText.textContent = text;
  retryBtn.style.display = showRetry ? 'inline-block' : 'none';
  stageEl.classList.remove('state-saving', 'state-saved');
  if (kind === 'saving') stageEl.classList.add('state-saving');
  if (kind === 'saved') stageEl.classList.add('state-saved');
}

function hideSaveBanner() {
  saveBar.className = 'save-bar';
  retryBtn.style.display = 'none';
  stageEl.classList.remove('state-saving', 'state-saved');
}

function clearEmpty() {
  const empty = logEl.querySelector('.empty');
  if (empty) empty.remove();
}

function escapeHtml(text) {
  return String(text || '').replace(/[<>&]/g, c => ({ '<': '&lt;', '>': '&gt;', '&': '&amp;' }[c]));
}

function upsertTranscriptBubble(tid, source, text, isDraft) {
  clearEmpty();
  let rec = transcriptsById.get(tid);
  if (!rec) {
    const el = document.createElement('div');
    el.className = 'bubble ' + (source === 'user' ? 'user' : 'bot') + (isDraft ? ' live-draft' : '');
    logEl.appendChild(el);
    rec = { source, finalText: '', interimText: '', el, committed: false };
    transcriptsById.set(tid, rec);
  }
  rec.source = source;
  rec.el.className = 'bubble ' + (source === 'user' ? 'user' : 'bot') + (isDraft ? ' live-draft' : '');
  const who = source === 'user' ? 'You' : 'Solvr Tech AI';
  rec.el.innerHTML = `<span class="who">${who}</span>${escapeHtml(text)}`;
  logEl.scrollTop = logEl.scrollHeight;
  return rec;
}

function rebuildTranscriptLines() {
  const lines = [];
  for (const rec of transcriptsById.values()) {
    const full = (rec.finalText + (rec.interimText ? ' ' + rec.interimText : '')).trim();
    if (full) lines.push((rec.source === 'user' ? 'Caller: ' : 'Solvr Tech AI: ') + full);
  }
  transcriptLines = lines;
  return lines;
}

function startTimer() {
  callStartMs = Date.now();
  clearInterval(timerId);
  timerId = setInterval(() => {
    const s = Math.floor((Date.now() - callStartMs) / 1000);
    timerEl.textContent = String(Math.floor(s / 60)).padStart(2, '0') + ':' + String(s % 60).padStart(2, '0');
  }, 500);
}

function stopTimer() {
  clearInterval(timerId);
  timerId = null;
}

function setupAudioMeter(stream, target) {
  try {
    if (!audioCtx) {
      const AC = window.AudioContext || window.webkitAudioContext;
      if (!AC) return;
      audioCtx = new AC();
    }
    if (audioCtx.state === 'suspended') audioCtx.resume().catch(() => {});
    const src = audioCtx.createMediaStreamSource(stream);
    const analyser = audioCtx.createAnalyser();
    analyser.fftSize = 256;
    analyser.smoothingTimeConstant = 0.72;
    src.connect(analyser); // Read-only: never connect to destination (no echo/feedback).
    if (target === 'user') {
      userAnalyser = analyser;
      userData = new Uint8Array(analyser.frequencyBinCount);
    } else {
      aiAnalyser = analyser;
      aiData = new Uint8Array(analyser.frequencyBinCount);
    }
    if (!rafId) animateVoiceLeaks();
  } catch (err) {
    diag('Audio meter skipped: ' + err.message);
  }
}

function readRms(analyser, buf) {
  if (!analyser || !buf) return 0;
  analyser.getByteTimeDomainData(buf);
  let sum = 0;
  for (let i = 0; i < buf.length; i++) {
    const v = (buf[i] - 128) / 128;
    sum += v * v;
  }
  const rms = Math.sqrt(sum / buf.length);
  return Math.min(1, Math.max(0, (rms - 0.012) * 5.2));
}

function animateVoiceLeaks() {
  rafId = requestAnimationFrame(animateVoiceLeaks);
  const rawUser = muted ? 0 : readRms(userAnalyser, userData);
  const rawAi = readRms(aiAnalyser, aiData);
  smoothUser += (rawUser - smoothUser) * (rawUser > smoothUser ? 0.34 : 0.12);
  smoothAi += (rawAi - smoothAi) * (rawAi > smoothAi ? 0.34 : 0.11);
  const energy = Math.min(1, Math.max(smoothUser, smoothAi));

  rootStyle.setProperty('--user-energy', smoothUser.toFixed(3));
  rootStyle.setProperty('--ai-energy', smoothAi.toFixed(3));
  rootStyle.setProperty('--voice-energy', energy.toFixed(3));

  const t = performance.now() * 0.005;
  bars.forEach((b, i) => {
    const centerBias = 1 - Math.abs(i - 2) * 0.22;
    const wave = 0.55 + 0.45 * Math.sin(t + i * 1.15);
    const h = 10 + energy * 42 * centerBias * wave;
    b.style.height = h.toFixed(1) + 'px';
  });

  if (callActive && !saveBar.classList.contains('saving')) {
    if (smoothAi > 0.14) stageLabel.innerHTML = '<strong>Solvr Tech AI</strong> is speaking…';
    else if (smoothUser > 0.14) stageLabel.innerHTML = '<strong>Listening</strong> to you…';
    else if (!muted) stageLabel.innerHTML = 'Connected • <strong>Speak naturally</strong>';
  }
}

function stopAudioMeters() {
  if (rafId) { cancelAnimationFrame(rafId); rafId = null; }
  userAnalyser = null; aiAnalyser = null; userData = null; aiData = null;
  smoothUser = 0; smoothAi = 0;
  rootStyle.setProperty('--user-energy', '0');
  rootStyle.setProperty('--ai-energy', '0');
  rootStyle.setProperty('--voice-energy', '0');
  bars.forEach(b => b.style.height = '14px');
  if (audioCtx) { audioCtx.close().catch(() => {}); audioCtx = null; }
}

function normalizeArgs(raw) {
  if (!raw) return {};
  if (typeof raw === 'string') {
    try { const parsed = JSON.parse(raw); return (parsed && typeof parsed === 'object') ? parsed : { executive_summary: raw }; }
    catch { return { project_type: 'Browser AI Call', executive_summary: raw }; }
  }
  return (typeof raw === 'object') ? raw : {};
}

async function fetchWithTimeout(url, opts, timeoutMs = 15000) {
  const ctrl = new AbortController();
  const id = setTimeout(() => ctrl.abort(), timeoutMs);
  try {
    return await fetch(url, { ...opts, signal: ctrl.signal });
  } finally {
    clearTimeout(id);
  }
}

async function saveLeadToServer(rawArgs, opts = {}) {
  const args = normalizeArgs(rawArgs);
  lastLeadArgs = args;
  const lines = rebuildTranscriptLines();
  const payload = {
    caller_phone: 'browser-webrtc',
    channel: 'Browser WebRTC',
    lead_args: args,
    transcript: lines.join('\n'),
  };

  setStatus('Saving to Sheet…', 'saving');
  setSaveBanner('saving', 'Saving call details to Google Sheet (Calls tab)…', false);
  diag(`POST /call/lead (${lines.length} transcript lines)`);

  let lastErr = null;
  for (let attempt = 1; attempt <= 2; attempt++) {
    try {
      const resp = await fetchWithTimeout('/call/lead', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
        keepalive: Boolean(opts.keepalive),
      }, 15000);
      const text = await resp.text();
      let data = {};
      try { data = JSON.parse(text); } catch { data = { raw: text }; }
      diag(`/call/lead attempt ${attempt}: HTTP ${resp.status} ${text.slice(0, 180)}`);

      if (!resp.ok) throw new Error(data.detail || `HTTP ${resp.status}`);
      if (data.sheet_sent) {
        leadSavedToSheet = true;
        const label = data.row ? `${data.sheet || 'Calls'} row ${data.row}` : (data.sheet || 'Calls');
        setStatus('Lead saved', 'saved');
        setSaveBanner('saved', `Saved to ${label} (${data.lead_id || 'OK'}) ✓`, false);
        return { ok: true, data };
      }
      throw new Error(data.sheet_reason || 'Google Sheet did not confirm save');
    } catch (err) {
      lastErr = err.name === 'AbortError' ? new Error('Save timed out after 15s') : err;
      diag(`/call/lead attempt ${attempt} failed: ${lastErr.message}`);
      if (attempt < 2) await new Promise(r => setTimeout(r, 900));
    }
  }
  setStatus('Save failed', 'error');
  setSaveBanner('error', `Couldn't confirm Sheet save: ${lastErr.message}`, true);
  return { ok: false, error: lastErr.message };
}

function sendDcJson(obj) {
  if (!dc || dc.readyState !== 'open') {
    diag('DataChannel not open for send: ' + (dc ? dc.readyState : 'null'));
    return false;
  }
  try {
    dc.send(JSON.stringify(obj));
    return true;
  } catch (err) {
    diag('dc.send error: ' + err.message);
    return false;
  }
}

async function handleDataEvent(rawData) {
  let msg;
  try { msg = JSON.parse(rawData); } catch { return; }
  const et = msg.event_type || '';

  if (et === 'output.transcript.start') {
    const tid = msg.transcript_id || ('t_' + Date.now());
    const source = msg.source === 'user' ? 'user' : 'model';
    transcriptsById.set(tid, {
      source, finalText: '', interimText: '',
      el: upsertTranscriptBubble(tid, source, '…', true).el,
    });
  } else if (et === 'output.transcript.delta') {
    const tid = msg.transcript_id || 'default';
    let rec = transcriptsById.get(tid);
    const source = msg.source ? (msg.source === 'user' ? 'user' : 'model') : (rec ? rec.source : 'model');
    if (!rec) rec = upsertTranscriptBubble(tid, source, '', true);
    const chunk = msg.text || '';
    if (msg.transcription_type === 'interim') {
      rec.interimText = chunk;
    } else {
      rec.finalText += chunk;
      rec.interimText = '';
    }
    const display = (rec.finalText + (rec.interimText ? ' ' + rec.interimText : '')).trim();
    if (display) upsertTranscriptBubble(tid, rec.source, display, Boolean(rec.interimText));
  } else if (et === 'output.transcript.stop') {
    const tid = msg.transcript_id || 'default';
    const rec = transcriptsById.get(tid);
    if (rec) {
      const display = (rec.finalText || rec.interimText || '').trim();
      rec.interimText = '';
      if (display) {
        rec.finalText = display;
        upsertTranscriptBubble(tid, rec.source, display, false);
      } else {
        rec.el.remove();
        transcriptsById.delete(tid);
      }
      rebuildTranscriptLines();
    }
  } else if (et === 'function_call') {
    diag(`function_call: ${msg.name} call_id=${msg.call_id || msg.id || 'missing'}`);
    if (msg.name === 'submit_call_lead') {
      const callId = msg.call_id || msg.id;
      saveInFlight = saveLeadToServer(msg.arguments);
      const outcome = await saveInFlight;
      saveInFlight = null;
      // Always respond to Gemini so the session never hangs on requires_action.
      const sent = sendDcJson({
        event_type: 'function_result',
        call_id: callId,
        name: msg.name,
        is_error: !outcome.ok,
        result: JSON.stringify(outcome.ok ? outcome.data : { ok: false, error: outcome.error }),
      });
      diag(`function_result sent=${sent} ok=${outcome.ok}`);
      if (outcome.ok && callActive) {
        stageLabel.innerHTML = 'Saved! <strong>Say anything else or End Call</strong>';
      }
    }
  } else if (et === 'interaction.status_update') {
    diag(`status_update: ${msg.status}`);
    if (msg.status === 'idle' && callActive && !saveInFlight && !leadSavedToSheet) {
      setStatus('Live — speak now', 'live');
    }
  } else if (et === 'error') {
    diag(`server error: ${JSON.stringify(msg)}`);
    setStatus('Live API error', 'error');
  }
}

function wireDataChannel(channel) {
  dc = channel;
  dc.onopen = () => diag('DataChannel open');
  dc.onclose = () => diag('DataChannel closed');
  dc.onerror = (e) => diag('DataChannel error: ' + (e.message || 'unknown'));
  dc.onmessage = (ev) => { handleDataEvent(ev.data).catch(err => diag('Event error: ' + err.message)); };
}

async function startCall() {
  startBtn.disabled = true;
  hideSaveBanner();
  diagEl.textContent = '';
  logEl.innerHTML = '<div class="empty">Connecting to Solvr Tech AI…</div>';
  transcriptsById.clear();
  transcriptLines = [];
  leadSavedToSheet = false;
  saveInFlight = null;
  lastLeadArgs = null;
  timerEl.textContent = '00:00';
  setStatus('Starting…', 'saving');
  stageLabel.innerHTML = 'Requesting microphone & live session…';

  try {
    const sResp = await fetchWithTimeout('/call/session', { method: 'POST' }, 15000);
    if (!sResp.ok) throw new Error('Session failed: ' + (await sResp.text()));
    const sess = await sResp.json();
    interactionId = sess.interaction_id;
    authToken = sess.auth_token;
    diag(`Session created: ${interactionId} (${sess.model} / ${sess.voice})`);

    localStream = await navigator.mediaDevices.getUserMedia({
      audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true }
    });
    setupAudioMeter(localStream, 'user');

    pc = new RTCPeerConnection();
    pc.ondatachannel = (e) => { diag('Remote DataChannel received'); wireDataChannel(e.channel); };
    pc.onconnectionstatechange = () => {
      diag('WebRTC state: ' + pc.connectionState);
      if (pc.connectionState === 'failed' || pc.connectionState === 'disconnected') {
        if (callActive) setStatus('Connection lost', 'error');
      }
    };
    localStream.getTracks().forEach(t => pc.addTrack(t, localStream));
    pc.ontrack = (e) => {
      remoteStream = e.streams[0];
      remoteAudio.srcObject = remoteStream;
      setupAudioMeter(remoteStream, 'ai');
      diag('Remote AI audio track attached');
    };
    wireDataChannel(pc.createDataChannel('events'));

    const offer = await pc.createOffer();
    await pc.setLocalDescription(offer);
    const webrtcResp = await fetchWithTimeout(
      `https://generativelanguage.googleapis.com/v1beta/interactions/${interactionId}:webrtc`,
      {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          'x-goog-api-key': authToken
        },
        body: JSON.stringify({ offer_sdp: offer.sdp })
      },
      15000
    );
    if (!webrtcResp.ok) throw new Error('WebRTC handshake failed: ' + (await webrtcResp.text()));
    const { answer_sdp } = await webrtcResp.json();
    await pc.setRemoteDescription({ type: 'answer', sdp: answer_sdp });

    callActive = true;
    startTimer();
    setStatus('Live — speak now', 'live');
    stageLabel.innerHTML = 'Connected • <strong>Speak naturally</strong>';
    muteBtn.disabled = false;
    endBtn.disabled = false;
    diag('WebRTC connected');
  } catch (err) {
    diag('Start error: ' + err.message);
    setStatus('Error', 'error');
    setSaveBanner('error', err.message, false);
    endCall(false);
  }
}

function toggleMute() {
  if (!localStream) return;
  muted = !muted;
  localStream.getAudioTracks().forEach(t => { t.enabled = !muted; });
  muteBtn.textContent = muted ? 'Unmute' : 'Mute';
  muteBtn.classList.toggle('muted', muted);
  stageLabel.innerHTML = muted ? '<strong>Microphone muted</strong>' : 'Connected • <strong>Speak naturally</strong>';
}

async function endCall(resetStatus = true) {
  const wasActive = callActive;
  callActive = false;
  stopTimer();
  sendDcJson({ event_type: 'interaction.complete' });

  const lines = rebuildTranscriptLines();
  if (wasActive && lines.length > 0 && !leadSavedToSheet && !saveInFlight) {
    diag('Fallback save triggered on End Call');
    saveLeadToServer(lastLeadArgs || {
      project_type: 'Browser AI Call (Ended)',
      executive_summary: 'Call ended before final confirmation. Review full call transcript.',
    }, { keepalive: true });
  } else if (saveInFlight) {
    diag('Waiting for in-flight save to finish...');
    await saveInFlight.catch(() => {});
  }

  if (pc) { pc.close(); pc = null; }
  if (localStream) { localStream.getTracks().forEach(t => t.stop()); localStream = null; }
  remoteStream = null;
  dc = null;
  stopAudioMeters();

  startBtn.disabled = false;
  muteBtn.disabled = true;
  endBtn.disabled = true;
  muted = false;
  muteBtn.textContent = 'Mute';
  muteBtn.classList.remove('muted');
  if (resetStatus && !leadSavedToSheet && !saveBar.classList.contains('error') && !saveBar.classList.contains('saving')) {
    setStatus('Call ended', '');
  }
  stageLabel.innerHTML = 'Tap <strong>Start Call</strong> to start a new call';
}

retryBtn.onclick = () => {
  saveLeadToServer(lastLeadArgs || {
    project_type: 'Browser AI Call (Manual Retry)',
    executive_summary: 'Saved via manual retry from browser call UI. Review transcript.',
  });
};
startBtn.onclick = startCall;
muteBtn.onclick = toggleMute;
endBtn.onclick = () => endCall(true);

window.addEventListener('pagehide', () => {
  const lines = rebuildTranscriptLines();
  if (callActive && lines.length > 0 && !leadSavedToSheet && navigator.sendBeacon) {
    const blob = new Blob([JSON.stringify({
      caller_phone: 'browser-webrtc',
      channel: 'Browser WebRTC',
      lead_args: lastLeadArgs || {
        project_type: 'Browser AI Call (Closed Tab)',
        executive_summary: 'Caller closed the tab before confirmation. Review transcript.',
      },
      transcript: lines.join('\n'),
    })], { type: 'application/json' });
    navigator.sendBeacon('/call/lead', blob);
  }
});
</script>
</body>
</html>
"""
