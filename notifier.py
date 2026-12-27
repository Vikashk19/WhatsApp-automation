"""Google Sheets logging, optional SMTP email notification, and local archive for Solvr Tech leads."""

from __future__ import annotations

import html
import json
import logging
import os
import re
import smtplib
from datetime import datetime, timezone
from email.message import EmailMessage
from pathlib import Path
from typing import Any

import httpx

logger = logging.getLogger(__name__)


def _join_list(value: Any) -> str:
    if isinstance(value, list):
        return ", ".join(str(v).strip() for v in value if str(v).strip())
    return str(value or "").strip()


def _build_sheet_row(
    wa_id: str,
    profile_name: str | None,
    lead: dict[str, Any],
    transcript: str,
    lead_id: int | None = None,
    client_note: str = "",
) -> dict[str, Any]:
    return {
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "lead_id": lead_id if lead_id is not None else "",
        "whatsapp_number": wa_id,
        "whatsapp_name": profile_name or "",
        "client_name": str(lead.get("client_name") or ""),
        "business_name": str(lead.get("business_name") or ""),
        "business_type": str(lead.get("business_type") or ""),
        "location": str(lead.get("location") or ""),
        "contact_email": str(lead.get("contact_email") or ""),
        "website_goal": str(lead.get("website_goal") or ""),
        "pages_needed": _join_list(lead.get("pages_needed")),
        "required_features": _join_list(lead.get("required_features")),
        "existing_assets": str(lead.get("existing_assets") or ""),
        "design_preferences": str(lead.get("design_preferences") or ""),
        "budget_range": str(lead.get("budget_range") or ""),
        "timeline": str(lead.get("timeline") or ""),
        "executive_summary": str(lead.get("executive_summary") or ""),
        "additional_notes": str(lead.get("additional_notes") or ""),
        "conversation_transcript": transcript,
        "voice_note": client_note or "",
    }


def _send_to_google_sheet(row_payload: dict[str, Any]) -> dict[str, Any]:
    webhook_url = os.getenv("GOOGLE_SHEETS_WEBHOOK_URL", "").strip()
    if not webhook_url:
        logger.warning(
            "GOOGLE_SHEETS_WEBHOOK_URL is not configured. Skipping Google Sheet append."
        )
        return {"sheet_sent": False, "reason": "sheet_url_not_configured"}

    secret = os.getenv("GOOGLE_SHEETS_SECRET", "").strip()
    body = dict(row_payload)
    if secret:
        body["secret"] = secret

    try:
        # Apps Script Web Apps respond with a 302 redirect after executing doPost, so follow_redirects=True.
        with httpx.Client(timeout=20.0, follow_redirects=True) as client:
            resp = client.post(webhook_url, json=body)
        if resp.status_code >= 400:
            logger.error(
                "Google Sheets webhook failed (%s): %s", resp.status_code, resp.text
            )
            return {"sheet_sent": False, "reason": f"http_{resp.status_code}"}

        # Apps Script returns JSON {"ok": true} on success.
        try:
            data = resp.json()
            if isinstance(data, dict) and data.get("ok") is False:
                logger.error("Google Sheets script returned error: %s", data)
                return {"sheet_sent": False, "reason": str(data.get("error", "script_error"))}
        except ValueError:
            pass

        logger.info(
            "Appended lead %s (%s) to Google Sheet.",
            row_payload.get("lead_id"),
            row_payload.get("whatsapp_number"),
        )
        return {"sheet_sent": True}
    except Exception as exc:
        logger.exception("Failed to send lead to Google Sheets webhook")
        return {"sheet_sent": False, "reason": str(exc)}


def _format_summary_text(
    wa_id: str,
    profile_name: str | None,
    lead: dict[str, Any],
    transcript: str,
) -> str:
    features = lead.get("required_features") or []
    pages = lead.get("pages_needed") or []
    lines = [
        "Solvr Tech — New Website Project Lead (WhatsApp)",
        "=" * 48,
        f"WhatsApp Number: {wa_id}",
        f"WhatsApp Name: {profile_name or 'N/A'}",
        f"Client Name: {lead.get('client_name', 'N/A')}",
        f"Business Name: {lead.get('business_name', 'N/A')}",
        f"Business Type / Industry: {lead.get('business_type', 'N/A')}",
        f"Location: {lead.get('location', 'N/A')}",
        f"Email / Callback: {lead.get('contact_email', 'N/A')}",
        f"Website Goal: {lead.get('website_goal', 'N/A')}",
        f"Pages Needed: {', '.join(pages) if pages else 'Not specified'}",
        f"Required Features: {', '.join(features) if features else 'Not specified'}",
        f"Existing Website / Branding: {lead.get('existing_assets', 'Not specified')}",
        f"Reference Sites / Style: {lead.get('design_preferences', 'Not specified')}",
        f"Budget Range: {lead.get('budget_range', 'Not specified')}",
        f"Target Timeline: {lead.get('timeline', 'Not specified')}",
        "",
        "Executive Summary:",
        str(lead.get("executive_summary", "")).strip(),
    ]
    if lead.get("additional_notes"):
        lines.extend(["", "Additional Notes:", str(lead["additional_notes"]).strip()])
    if transcript:
        lines.extend(["", "Conversation Transcript:", transcript])
    return "\n".join(lines)


def _format_summary_html(
    wa_id: str,
    profile_name: str | None,
    lead: dict[str, Any],
    transcript: str,
) -> str:
    def esc(val: Any) -> str:
        return html.escape(str(val)) if val not in (None, "") else "Not specified"

    def esc_list(val: Any) -> str:
        if isinstance(val, list) and val:
            return "".join(f"<li>{html.escape(str(item))}</li>" for item in val)
        return "<em>Not specified</em>"

    rows = [
        ("WhatsApp Number", esc(wa_id)),
        ("WhatsApp Profile", esc(profile_name)),
        ("Client Name", esc(lead.get("client_name"))),
        ("Business Name", esc(lead.get("business_name"))),
        ("Business Type", esc(lead.get("business_type"))),
        ("Location", esc(lead.get("location"))),
        ("Email / Callback", esc(lead.get("contact_email"))),
        ("Website Goal", esc(lead.get("website_goal"))),
        ("Existing Assets", esc(lead.get("existing_assets"))),
        ("Design Preferences", esc(lead.get("design_preferences"))),
        ("Budget Range", esc(lead.get("budget_range"))),
        ("Target Timeline", esc(lead.get("timeline"))),
    ]
    table_rows = "".join(
        f"<tr><td style='padding:8px 12px;border:1px solid #e5e7eb;font-weight:600;background:#f9fafb;width:190px'>{label}</td>"
        f"<td style='padding:8px 12px;border:1px solid #e5e7eb'>{value}</td></tr>"
        for label, value in rows
    )
    notes_html = (
        f"<h3 style='margin-top:16px'>Additional Notes</h3><p>{esc(lead.get('additional_notes'))}</p>"
        if lead.get("additional_notes")
        else ""
    )
    transcript_html = (
        f"<h3 style='margin-top:16px'>Conversation Transcript</h3>"
        f"<pre style='background:#f9fafb;border:1px solid #e5e7eb;padding:12px;white-space:pre-wrap;font-size:13px'>"
        f"{html.escape(transcript)}</pre>"
        if transcript
        else ""
    )
    return f"""<!doctype html>
<html>
  <body style="font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;color:#111827;line-height:1.5;max-width:680px;margin:0 auto;padding:16px">
    <h2 style="margin-bottom:4px">Solvr Tech — New Website Lead</h2>
    <p style="color:#4b5563;margin-top:0">Captured automatically by your Gemini WhatsApp assistant.</p>
    <div style="background:#eff6ff;border-left:4px solid #2563eb;padding:12px 14px;margin:16px 0">
      <strong>Executive Summary:</strong><br>{esc(lead.get("executive_summary"))}
    </div>
    <table style="border-collapse:collapse;width:100%;font-size:14px">{table_rows}</table>
    <h3 style="margin-top:16px">Pages Needed</h3>
    <ul>{esc_list(lead.get("pages_needed"))}</ul>
    <h3>Required Features</h3>
    <ul>{esc_list(lead.get("required_features"))}</ul>
    {notes_html}
    {transcript_html}
  </body>
</html>"""


def _save_local_copy(
    leads_dir: str,
    wa_id: str,
    profile_name: str | None,
    lead: dict[str, Any],
    transcript: str,
    plain_text: str,
    html_body: str,
) -> Path:
    out_dir = Path(leads_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    slug_raw = str(lead.get("business_name") or wa_id).lower()
    slug = re.sub(r"[^a-z0-9]+", "-", slug_raw).strip("-") or "lead"
    base = out_dir / f"{ts}_{slug}"
    base.with_suffix(".json").write_text(
        json.dumps(
            {
                "created_at": datetime.now(timezone.utc).isoformat(),
                "wa_id": wa_id,
                "profile_name": profile_name,
                "lead": lead,
                "transcript": transcript,
            },
            indent=2,
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    base.with_suffix(".html").write_text(html_body, encoding="utf-8")
    base.with_suffix(".txt").write_text(plain_text, encoding="utf-8")
    return base.with_suffix(".json")


def _send_optional_email(
    wa_id: str,
    lead: dict[str, Any],
    plain_text: str,
    html_body: str,
) -> bool:
    smtp_host = os.getenv("SMTP_HOST", "").strip()
    smtp_port = int(os.getenv("SMTP_PORT", "587").strip() or "587")
    smtp_user = os.getenv("SMTP_USER", "").strip()
    smtp_password = os.getenv("SMTP_PASSWORD", "").strip()
    smtp_from = os.getenv("SMTP_FROM", "").strip() or smtp_user
    notify_to = os.getenv("LEAD_NOTIFY_EMAIL", "").strip()

    if not (smtp_host and notify_to and smtp_from):
        return False

    business_label = lead.get("business_name") or lead.get("business_type") or wa_id
    msg = EmailMessage()
    msg["Subject"] = f"Solvr Tech Lead: {business_label} ({wa_id})"
    msg["From"] = smtp_from
    msg["To"] = notify_to
    msg.set_content(plain_text)
    msg.add_alternative(html_body, subtype="html")

    try:
        if smtp_port == 465:
            with smtplib.SMTP_SSL(smtp_host, smtp_port, timeout=20) as server:
                if smtp_user and smtp_password:
                    server.login(smtp_user, smtp_password)
                server.send_message(msg)
        else:
            with smtplib.SMTP(smtp_host, smtp_port, timeout=20) as server:
                server.ehlo()
                server.starttls()
                server.ehlo()
                if smtp_user and smtp_password:
                    server.login(smtp_user, smtp_password)
                server.send_message(msg)
        logger.info("Sent optional lead summary email for %s to %s", wa_id, notify_to)
        return True
    except Exception:
        logger.exception("Failed to send optional lead summary email for %s", wa_id)
        return False


def notify_team_of_lead(
    wa_id: str,
    profile_name: str | None,
    lead: dict[str, Any],
    transcript: str = "",
    lead_id: int | None = None,
    leads_dir: str = "leads",
    client_note: str = "",
) -> dict[str, Any]:
    """Archive locally, append to Google Sheet (if configured), and optionally email."""
    plain_text = _format_summary_text(wa_id, profile_name, lead, transcript)
    html_body = _format_summary_html(wa_id, profile_name, lead, transcript)
    saved_path = _save_local_copy(
        leads_dir, wa_id, profile_name, lead, transcript, plain_text, html_body
    )

    row_payload = _build_sheet_row(
        wa_id, profile_name, lead, transcript, lead_id=lead_id, client_note=client_note
    )
    sheet_result = _send_to_google_sheet(row_payload)
    email_sent = _send_optional_email(wa_id, lead, plain_text, html_body)

    return {
        "sheet_sent": bool(sheet_result.get("sheet_sent")),
        "sheet_reason": sheet_result.get("reason"),
        "email_sent": email_sent,
        "saved_path": str(saved_path),
    }
