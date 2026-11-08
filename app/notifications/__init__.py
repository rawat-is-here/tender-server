from app.notifications.mailer import EmailMessagePayload, EmailSender, InMemoryEmailSender, SmtpEmailSender
from app.notifications.service import (
    parse_recipients,
    send_daily_digest,
    send_deadline_reminders,
    send_instant_alert,
    send_source_error_alert,
)
from app.notifications.templates import (
    render_daily_digest,
    render_deadline_reminder,
    render_instant_alert,
    render_source_error,
)

__all__ = [
    "EmailMessagePayload",
    "EmailSender",
    "InMemoryEmailSender",
    "SmtpEmailSender",
    "parse_recipients",
    "render_daily_digest",
    "render_deadline_reminder",
    "render_instant_alert",
    "render_source_error",
    "send_daily_digest",
    "send_deadline_reminders",
    "send_instant_alert",
    "send_source_error_alert",
]
