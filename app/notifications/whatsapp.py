from __future__ import annotations

import logging
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass, field

import httpx

from app.db.models import Tender
from app.ingestion.normalize import ensure_utc, sanitize_http_url
from app.notifications.templates import IST

logger = logging.getLogger(__name__)

_PHONE_CLEAN_RE = re.compile(r"[^\d+]")
_E164_RE = re.compile(r"^\+?[1-9]\d{7,14}$")


@dataclass(slots=True)
class WhatsAppMessagePayload:
    to: str
    body_text: str


class WhatsAppSender(ABC):
    """Transport abstraction for outgoing WhatsApp tender notifications."""

    @abstractmethod
    def send(self, message: WhatsAppMessagePayload) -> str | None:
        """Send a WhatsApp message and return provider message ID if available, or raise on failure."""


def parse_whatsapp_recipients(raw: str | list[str]) -> list[str]:
    """Parse and normalize comma-separated phone numbers into unique recipients."""
    items = raw if isinstance(raw, list) else raw.split(",")
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        cleaned = _PHONE_CLEAN_RE.sub("", item.strip())
        if not cleaned:
            continue
        if cleaned not in seen:
            seen.add(cleaned)
            out.append(cleaned)
    return out


def validate_whatsapp_recipient(phone: str) -> bool:
    cleaned = _PHONE_CLEAN_RE.sub("", phone.strip())
    return bool(_E164_RE.match(cleaned))


def render_whatsapp_alert(
    tender: Tender,
    source_name: str,
    *,
    is_updated: bool = False,
    changed_fields: list[str] | None = None,
) -> str:
    """Render a concise WhatsApp alert message within provider length limits."""
    closing_utc = ensure_utc(tender.closing_date)
    closing_str = (
        closing_utc.astimezone(IST).strftime("%d %b %Y, %I:%M %p IST")
        if closing_utc is not None
        else (tender.raw_closing_date or "Unknown")
    )
    fields = changed_fields or []
    if is_updated:
        if "status" in fields and (tender.status or "").upper() == "CANCELLED":
            tag = "[CANCELLED TENDER]"
        elif "closing_date" in fields:
            prev_utc = ensure_utc(tender.previous_closing_date)
            if prev_utc and closing_utc and closing_utc > prev_utc:
                tag = "[DEADLINE EXTENDED]"
            elif prev_utc and closing_utc and closing_utc < prev_utc:
                tag = "[DEADLINE REDUCED]"
            else:
                tag = "[UPDATED DEADLINE]"
        else:
            tag = "[UPDATED TENDER]"
    else:
        tag = "[NEW TENDER]"

    safe_url = sanitize_http_url(tender.official_url)
    lines = [
        f"*{tag}* {source_name}",
        f"Title: {tender.title[:220]}",
        f"Authority: {tender.authority or 'Unknown'}",
        f"ID: {tender.original_tender_id}",
        f"Closing: {closing_str}",
        f"Link: {safe_url}",
    ]
    return "\n".join(lines)[:3800]


class MetaCloudWhatsAppSender(WhatsAppSender):
    """WhatsApp Cloud API transport for sending template or text messages."""

    def __init__(
        self,
        *,
        api_url: str,
        phone_number_id: str,
        access_token: str,
        template_name: str = "",
        timeout_seconds: int = 15,
        client: httpx.Client | None = None,
    ) -> None:
        self.api_url = api_url.rstrip("/")
        self.phone_number_id = phone_number_id.strip()
        self.access_token = access_token.strip()
        self.template_name = template_name.strip()
        self.timeout_seconds = timeout_seconds
        self._injected_client = client

    def send(self, message: WhatsAppMessagePayload) -> str | None:
        if not self.phone_number_id or not self.access_token:
            raise RuntimeError("WhatsApp Cloud API credentials are not configured.")
        if not validate_whatsapp_recipient(message.to):
            raise ValueError(f"Invalid WhatsApp recipient phone number: {message.to}")

        to_digits = message.to.lstrip("+")
        endpoint = f"{self.api_url}/{self.phone_number_id}/messages"
        if self.template_name:
            payload: dict = {
                "messaging_product": "whatsapp",
                "to": to_digits,
                "type": "template",
                "template": {
                    "name": self.template_name,
                    "language": {"code": "en"},
                    "components": [
                        {"type": "body", "parameters": [{"type": "text", "text": message.body_text[:1024]}]}
                    ],
                },
            }
        else:
            payload = {
                "messaging_product": "whatsapp",
                "to": to_digits,
                "type": "text",
                "text": {"preview_url": False, "body": message.body_text},
            }

        headers = {
            "Authorization": f"Bearer {self.access_token}",
            "Content-Type": "application/json",
        }
        client = self._injected_client or httpx.Client(timeout=self.timeout_seconds)
        close_after = self._injected_client is None
        try:
            resp = client.post(endpoint, json=payload, headers=headers)
            resp.raise_for_status()
            data = resp.json()
            messages = data.get("messages") if isinstance(data, dict) else None
            if isinstance(messages, list) and messages and isinstance(messages[0], dict):
                msg_id = messages[0].get("id")
                return str(msg_id) if msg_id else None
            return None
        finally:
            if close_after:
                client.close()


@dataclass
class InMemoryWhatsAppSender(WhatsAppSender):
    """Test and dry-run WhatsApp sender that records messages in memory."""

    sent_messages: list[WhatsAppMessagePayload] = field(default_factory=list)
    fail_on_recipient: str | None = None
    fail_all: bool = False

    def send(self, message: WhatsAppMessagePayload) -> str | None:
        if self.fail_all or (self.fail_on_recipient and message.to == self.fail_on_recipient):
            raise RuntimeError(f"Simulated WhatsApp API failure for {message.to}")
        self.sent_messages.append(message)
        return f"wamid.test.{len(self.sent_messages)}"
