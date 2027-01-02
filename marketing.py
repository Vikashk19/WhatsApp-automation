"""Compliant Meta WhatsApp outbound marketing engine (up to 1,000+ opted-in messages/day).

Enforces:
- Meta-approved Message Templates only (never free-form unsolicited text)
- Explicit opt-in required per contact
- Automatic STOP / opt-out suppression check
- Daily 24h cap & live Meta messaging_limit_tier check
- Smooth rate limiting (default 5 messages/second)
"""

from __future__ import annotations

import asyncio
import csv
import hashlib
import hmac
import io
import logging
import os
import uuid
from typing import Any

import httpx

from store import Store

logger = logging.getLogger(__name__)

# Map Meta messaging_limit_tier strings to numeric 24h business-initiated limits.
META_TIER_LIMITS: dict[str, int] = {
    "TIER_50": 50,
    "TIER_250": 250,
    "TIER_1K": 1000,
    "TIER_10K": 10000,
    "TIER_100K": 100000,
    "TIER_UNLIMITED": 1_000_000,
}

OPT_IN_TRUTHY = {"true", "yes", "y", "1", "opted_in", "opt_in", "haan"}
STOP_KEYWORDS = {"stop", "unsubscribe", "opt out", "optout", "cancel marketing", "रोकें", "band karo"}
START_KEYWORDS = {"start", "subscribe", "resubscribe", "shuru"}


def normalize_phone(raw: str, default_country_code: str = "91") -> str:
    """Normalize a phone number to E.164 digits without '+' (e.g., 919876543210)."""
    digits = "".join(ch for ch in str(raw or "") if ch.isdigit())
    if len(digits) == 10 and default_country_code:
        digits = f"{default_country_code}{digits}"
    return digits


def _appsecret_proof(token: str) -> dict[str, str]:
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


def parse_contacts_csv(csv_text: str, default_country_code: str = "91") -> list[dict[str, Any]]:
    """Parse CSV with columns: phone, name (optional), business_name (optional), opt_in, params (optional '|' separated)."""
    reader = csv.DictReader(io.StringIO(csv_text.strip()))
    contacts: list[dict[str, Any]] = []
    for row in reader:
        # Case-insensitive header lookup
        lower = {str(k).strip().lower(): (v or "").strip() for k, v in row.items() if k is not None}
        phone = normalize_phone(lower.get("phone") or lower.get("whatsapp") or lower.get("mobile") or "", default_country_code)
        if not phone:
            continue
        opt_raw = (lower.get("opt_in") or lower.get("opted_in") or lower.get("consent") or "").lower()
        opt_in = opt_raw in OPT_IN_TRUTHY
        params_raw = lower.get("params") or ""
        params = [p.strip() for p in params_raw.split("|") if p.strip()] if params_raw else []
        if not params and lower.get("name"):
            params = [lower["name"]]
            if lower.get("business_name"):
                params.append(lower["business_name"])
        contacts.append(
            {
                "phone": phone,
                "name": lower.get("name", ""),
                "business_name": lower.get("business_name", ""),
                "opt_in": opt_in,
                "body_params": params,
            }
        )
    return contacts


async def fetch_meta_phone_tier() -> dict[str, Any]:
    """Fetch live Meta phone status, quality rating, and messaging_limit_tier."""
    token = os.getenv("WHATSAPP_TOKEN", "").strip()
    phone_id = os.getenv("WHATSAPP_PHONE_NUMBER_ID", "").strip()
    ver = os.getenv("WHATSAPP_GRAPH_VERSION", "v21.0").strip() or "v21.0"
    if not (token and phone_id):
        return {"ok": False, "error": "WHATSAPP_TOKEN or WHATSAPP_PHONE_NUMBER_ID not configured"}

    url = f"https://graph.facebook.com/{ver}/{phone_id}"
    params = {
        **_appsecret_proof(token),
        "fields": "id,display_phone_number,verified_name,status,quality_rating,account_mode,messaging_limit_tier",
    }
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.get(url, headers={"Authorization": f"Bearer {token}"}, params=params)
    if resp.status_code >= 400:
        return {"ok": False, "status_code": resp.status_code, "error": resp.text}
    data = resp.json()
    tier = str(data.get("messaging_limit_tier") or "TIER_250")
    return {
        "ok": True,
        "tier": tier,
        "tier_daily_limit": META_TIER_LIMITS.get(tier, 250),
        "display_phone_number": data.get("display_phone_number"),
        "verified_name": data.get("verified_name"),
        "status": data.get("status"),
        "quality_rating": data.get("quality_rating"),
        "account_mode": data.get("account_mode"),
    }


def _build_template_payload(
    to_phone: str,
    template_name: str,
    language_code: str,
    body_params: list[str] | None = None,
) -> dict[str, Any]:
    template: dict[str, Any] = {
        "name": template_name,
        "language": {"code": language_code},
    }
    if body_params:
        template["components"] = [
            {
                "type": "body",
                "parameters": [{"type": "text", "text": str(p)[:1024]} for p in body_params],
            }
        ]
    return {
        "messaging_product": "whatsapp",
        "to": to_phone,
        "type": "template",
        "template": template,
    }


class MarketingEngine:
    def __init__(self, store: Store) -> None:
        self.store = store

    def effective_daily_limit(self, meta_tier_limit: int | None = None) -> int:
        configured = int(os.getenv("DAILY_MARKETING_LIMIT", "1000").strip() or "1000")
        if meta_tier_limit is not None and meta_tier_limit > 0:
            return min(configured, meta_tier_limit)
        return configured

    def handle_opt_keyword(self, wa_id: str, text: str) -> str | None:
        """If the user sends STOP / START, immediately update suppression list and return reply."""
        norm = " ".join((text or "").strip().lower().split())
        if norm in STOP_KEYWORDS:
            self.store.add_suppression(wa_id, reason="user_stop")
            return (
                "You've been unsubscribed from Solvr Tech promotional messages. "
                "Reply START anytime if you'd like to hear from us again."
            )
        if norm in START_KEYWORDS and self.store.is_suppressed(wa_id):
            self.store.remove_suppression(wa_id)
            return (
                "Welcome back! You've been re-subscribed to Solvr Tech updates. "
                "Send Hi anytime to start a website or mobile app project."
            )
        return None

    def plan_campaign(
        self,
        contacts: list[dict[str, Any]],
        meta_tier_limit: int | None = None,
    ) -> dict[str, Any]:
        """Deduplicate, enforce opt-in + STOP suppressions, and compute remaining 24h budget."""
        limit = self.effective_daily_limit(meta_tier_limit)
        sent_last_24h = self.store.count_marketing_sent_last_24h()
        remaining = max(0, limit - sent_last_24h)

        seen: set[str] = set()
        eligible: list[dict[str, Any]] = []
        skipped: list[dict[str, str]] = []

        for c in contacts:
            phone = normalize_phone(c.get("phone", ""))
            name = str(c.get("name") or "")
            if not phone or phone in seen:
                skipped.append({"phone": phone, "name": name, "reason": "skipped_duplicate_or_invalid"})
                continue
            seen.add(phone)

            if not c.get("opt_in"):
                skipped.append({"phone": phone, "name": name, "reason": "skipped_no_opt_in"})
                continue

            if self.store.is_suppressed(phone):
                skipped.append({"phone": phone, "name": name, "reason": "skipped_opted_out"})
                continue

            if len(eligible) >= remaining:
                skipped.append({"phone": phone, "name": name, "reason": "skipped_daily_limit"})
                continue

            eligible.append(
                {
                    "phone": phone,
                    "name": name,
                    "body_params": list(c.get("body_params") or []),
                }
            )

        return {
            "effective_daily_limit": limit,
            "sent_last_24h": sent_last_24h,
            "remaining_today": remaining,
            "eligible": eligible,
            "skipped": skipped,
        }

    async def execute_campaign(
        self,
        campaign_id: str,
        name: str,
        template_name: str,
        language_code: str,
        plan: dict[str, Any],
    ) -> None:
        """Background worker that sends approved WhatsApp templates smoothly within rate limits."""
        token = os.getenv("WHATSAPP_TOKEN", "").strip()
        phone_id = os.getenv("WHATSAPP_PHONE_NUMBER_ID", "").strip()
        ver = os.getenv("WHATSAPP_GRAPH_VERSION", "v21.0").strip() or "v21.0"
        rate_per_sec = max(0.5, float(os.getenv("MARKETING_RATE_PER_SEC", "5").strip() or "5"))
        delay = 1.0 / rate_per_sec

        eligible = plan["eligible"]
        skipped = plan["skipped"]
        self.store.create_campaign(
            campaign_id=campaign_id,
            name=name,
            template_name=template_name,
            language_code=language_code,
            total_contacts=len(eligible) + len(skipped),
            status="running",
        )

        for item in skipped:
            self.store.log_campaign_message(
                campaign_id=campaign_id,
                phone=item["phone"],
                name=item["name"],
                status=item["reason"],
            )

        if not (token and phone_id):
            logger.error("Cannot run campaign %s: WhatsApp credentials missing", campaign_id)
            self.store.finish_campaign(campaign_id, status="failed_missing_credentials")
            return

        url = f"https://graph.facebook.com/{ver}/{phone_id}/messages"
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        params = _appsecret_proof(token)

        async with httpx.AsyncClient(timeout=20.0) as client:
            for item in eligible:
                payload = _build_template_payload(
                    to_phone=item["phone"],
                    template_name=template_name,
                    language_code=language_code,
                    body_params=item.get("body_params"),
                )
                try:
                    resp = await client.post(url, headers=headers, params=params, json=payload)
                    if resp.status_code < 400:
                        data = resp.json()
                        msg_id = ""
                        msgs = data.get("messages") or []
                        if msgs and isinstance(msgs[0], dict):
                            msg_id = str(msgs[0].get("id") or "")
                        self.store.log_campaign_message(
                            campaign_id=campaign_id,
                            phone=item["phone"],
                            name=item["name"],
                            status="sent",
                            meta_message_id=msg_id,
                        )
                    else:
                        self.store.log_campaign_message(
                            campaign_id=campaign_id,
                            phone=item["phone"],
                            name=item["name"],
                            status="failed",
                            error=f"HTTP {resp.status_code}: {resp.text[:300]}",
                        )
                except Exception as exc:
                    self.store.log_campaign_message(
                        campaign_id=campaign_id,
                        phone=item["phone"],
                        name=item["name"],
                        status="failed",
                        error=str(exc)[:300],
                    )
                await asyncio.sleep(delay)

        self.store.finish_campaign(campaign_id, status="completed")
        logger.info("Campaign %s completed.", campaign_id)


def new_campaign_id() -> str:
    return f"cmp_{uuid.uuid4().hex[:10]}"
