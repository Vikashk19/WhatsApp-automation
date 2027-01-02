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
    "Solvr Tech builds custom websites and mobile apps for businesses, medical shops, "
    "clinics, salons, retail stores, and professional firms in India and worldwide.\n\n"
    "Language:\n"
    "- Speak naturally and politely in English, Hindi, or Hinglish — immediately match "
    "whatever language the caller speaks.\n"
    "- Keep every spoken reply short and conversational (1-2 crisp sentences at a time, "
    "no long monologues or bullet lists).\n\n"
    "Call goal:\n"
    "1. Greet the caller warmly on behalf of Solvr Tech and ask how we can help.\n"
    "2. Find out: (a) Website, Mobile App, or Both; (b) business type & name; "
    "(c) key needs (online orders/booking, catalog, admin panel, timeline); "
    "(d) caller's name, city, and best phone/email or callback time.\n"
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
        with httpx.Client(timeout=20.0, follow_redirects=True) as client:
            resp = client.post(webhook_url, json=body)
        if resp.status_code >= 400:
            logger.error("Calls Sheet webhook failed (%s): %s", resp.status_code, resp.text)
            return {"sheet_sent": False, "reason": f"http_{resp.status_code}"}
        try:
            data = resp.json()
            if isinstance(data, dict) and data.get("ok") is False:
                return {"sheet_sent": False, "reason": str(data.get("error", "script_error"))}
        except ValueError:
            pass
        logger.info("Appended call %s to dedicated AI Voice Call Leads sheet.", payload.get("call_id"))
        return {"sheet_sent": True}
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

    store.update_lead_delivery(
        lead_id=lead_id,
        sheet_sent=sheet_sent,
        email_sent=email_sent,
    )
    return {
        "status": "saved",
        "lead_id": call_id,
        "dedicated_sheet_sent": bool(dedicated_res.get("sheet_sent")),
        "sheet_sent": sheet_sent,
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


BROWSER_CALL_HTML = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width,initial-scale=1" />
  <title>Solvr Tech — Live AI Voice Call</title>
  <style>
    * { box-sizing: border-box; }
    body {
      margin: 0; font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif;
      background: #0f172a; color: #f8fafc; min-height: 100vh;
      display: flex; align-items: center; justify-content: center; padding: 20px;
    }
    .card {
      width: 100%; max-width: 520px; background: #1e293b; border: 1px solid #334155;
      border-radius: 20px; padding: 28px; box-shadow: 0 24px 60px rgba(0,0,0,0.45);
    }
    h1 { margin: 0 0 6px; font-size: 24px; }
    .sub { color: #94a3b8; margin: 0 0 20px; font-size: 14px; }
    .status {
      display: inline-block; padding: 6px 12px; border-radius: 999px; font-size: 13px;
      background: #0f172a; color: #38bdf8; border: 1px solid #334155; margin-bottom: 16px;
    }
    .controls { display: flex; gap: 10px; margin-bottom: 18px; }
    button {
      flex: 1; padding: 12px 16px; border: none; border-radius: 12px; font-size: 15px;
      font-weight: 600; cursor: pointer;
    }
    #startBtn { background: #16a34a; color: #fff; }
    #muteBtn { background: #334155; color: #f8fafc; }
    #endBtn { background: #dc2626; color: #fff; }
    button:disabled { opacity: 0.45; cursor: not-allowed; }
    #log {
      background: #0f172a; border: 1px solid #334155; border-radius: 12px;
      padding: 14px; height: 220px; overflow-y: auto; font-size: 14px; line-height: 1.5;
    }
    .msg { margin-bottom: 8px; }
    .msg strong { color: #38bdf8; }
    .msg.user strong { color: #4ade80; }
    .hint { color: #64748b; font-size: 12px; margin-top: 12px; }
  </style>
</head>
<body>
  <div class="card">
    <h1>Solvr Tech AI Voice Agent</h1>
    <p class="sub">Talk live in English, Hindi, or Hinglish to discuss your website or mobile app.</p>
    <div class="status" id="status">Ready to call</div>
    <div class="controls">
      <button id="startBtn">Start Call</button>
      <button id="muteBtn" disabled>Mute</button>
      <button id="endBtn" disabled>End Call</button>
    </div>
    <audio id="remoteAudio" autoplay playsinline></audio>
    <div id="log"><div class="sub">Live transcript will appear here...</div></div>
    <div class="hint">Powered by Gemini Live 1 (WebRTC) • Calls can auto-save leads to Solvr Tech Google Sheet.</div>
  </div>
<script>
const statusEl = document.getElementById('status');
const logEl = document.getElementById('log');
const startBtn = document.getElementById('startBtn');
const muteBtn = document.getElementById('muteBtn');
const endBtn = document.getElementById('endBtn');
const remoteAudio = document.getElementById('remoteAudio');

let pc = null, dc = null, localStream = null, interactionId = null, authToken = null;
let transcriptLines = [], muted = false, leadSubmitted = false;

function addLine(role, text) {
  if (!text) return;
  const div = document.createElement('div');
  div.className = 'msg ' + (role === 'user' ? 'user' : 'bot');
  div.innerHTML = '<strong>' + (role === 'user' ? 'You' : 'Solvr Tech AI') + ':</strong> ' +
    text.replace(/[<>&]/g, c => ({'<':'&lt;','>':'&gt;','&':'&amp;'}[c]));
  logEl.appendChild(div);
  logEl.scrollTop = logEl.scrollHeight;
  transcriptLines.push((role === 'user' ? 'Caller: ' : 'Solvr Tech AI: ') + text);
}

async function startCall() {
  startBtn.disabled = true;
  statusEl.textContent = 'Starting session...';
  logEl.innerHTML = '';
  transcriptLines = [];
  leadSubmitted = false;
  try {
    const sResp = await fetch('/call/session', { method: 'POST' });
    if (!sResp.ok) throw new Error('Session failed: ' + (await sResp.text()));
    const sess = await sResp.json();
    interactionId = sess.interaction_id;
    authToken = sess.auth_token;

    localStream = await navigator.mediaDevices.getUserMedia({
      audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true }
    });

    pc = new RTCPeerConnection();
    localStream.getTracks().forEach(t => pc.addTrack(t, localStream));
    pc.ontrack = (e) => { remoteAudio.srcObject = e.streams[0]; };
    dc = pc.createDataChannel('events');

    let draft = { user: '', model: '' };
    dc.onmessage = async (ev) => {
      try {
        const msg = JSON.parse(ev.data);
        if (msg.event_type === 'output.transcript.delta' && msg.text) {
          const src = msg.source === 'user' ? 'user' : 'model';
          draft[src] += msg.text;
        } else if (msg.event_type === 'output.transcript.stop') {
          const src = msg.source === 'user' ? 'user' : 'model';
          if (draft[src].trim()) addLine(src, draft[src].trim());
          draft[src] = '';
        } else if (msg.event_type === 'function_call' && msg.name === 'submit_call_lead') {
          statusEl.textContent = 'Saving lead to Google Sheet...';
          const lResp = await fetch('/call/lead', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
              caller_phone: 'browser-webrtc',
              lead_args: msg.arguments || {},
              transcript: transcriptLines.join('\\n')
            })
          });
          const resJson = await lResp.json();
          if (lResp.ok) leadSubmitted = true;
          dc.send(JSON.stringify({
            event_type: 'function_result',
            call_id: msg.call_id,
            name: msg.name,
            is_error: !lResp.ok,
            result: JSON.stringify(resJson)
          }));
          statusEl.textContent = 'Connected — Lead saved!';
        }
      } catch (err) { console.error(err); }
    };

    const offer = await pc.createOffer();
    await pc.setLocalDescription(offer);
    const webrtcResp = await fetch(
      `https://generativelanguage.googleapis.com/v1beta/interactions/${interactionId}:webrtc`,
      {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          'x-goog-api-key': authToken
        },
        body: JSON.stringify({ offer_sdp: offer.sdp })
      }
    );
    if (!webrtcResp.ok) throw new Error('WebRTC handshake failed: ' + (await webrtcResp.text()));
    const { answer_sdp } = await webrtcResp.json();
    await pc.setRemoteDescription({ type: 'answer', sdp: answer_sdp });

    statusEl.textContent = 'Live — speak now!';
    muteBtn.disabled = false;
    endBtn.disabled = false;
  } catch (err) {
    statusEl.textContent = 'Error: ' + err.message;
    startBtn.disabled = false;
    endCall(false);
  }
}

function toggleMute() {
  if (!localStream) return;
  muted = !muted;
  localStream.getAudioTracks().forEach(t => { t.enabled = !muted; });
  muteBtn.textContent = muted ? 'Unmute' : 'Mute';
}

function endCall(resetStatus = true) {
  try { if (dc && dc.readyState === 'open') dc.send(JSON.stringify({ event_type: 'interaction.complete' })); } catch {}
  if (transcriptLines.length > 0 && !leadSubmitted) {
    leadSubmitted = true;
    fetch('/call/lead', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        caller_phone: 'browser-webrtc',
        lead_args: {
          project_type: 'Browser AI Call (Ended)',
          executive_summary: 'Call ended before final confirmation. Review full call transcript.'
        },
        transcript: transcriptLines.join('\\n')
      })
    }).catch(() => {});
  }
  if (pc) { pc.close(); pc = null; }
  if (localStream) { localStream.getTracks().forEach(t => t.stop()); localStream = null; }
  dc = null;
  startBtn.disabled = false;
  muteBtn.disabled = true;
  endBtn.disabled = true;
  muted = false;
  muteBtn.textContent = 'Mute';
  if (resetStatus) statusEl.textContent = 'Call ended';
}

startBtn.onclick = startCall;
muteBtn.onclick = toggleMute;
endBtn.onclick = () => endCall(true);
</script>
</body>
</html>
"""
