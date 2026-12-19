import smtplib
import ssl
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from email.message import EmailMessage


@dataclass(slots=True)
class EmailMessagePayload:
    to: str
    subject: str
    text_body: str
    html_body: str


class EmailSender(ABC):
    """Transport abstraction for outgoing notification emails."""

    @abstractmethod
    def send(self, message: EmailMessagePayload) -> None:
        """Deliver a single email message or raise on failure."""


class SmtpEmailSender(EmailSender):
    """Send emails via standard SMTP with optional STARTTLS and auth."""

    def __init__(
        self,
        *,
        host: str,
        port: int = 587,
        use_tls: bool = True,
        username: str = "",
        password: str = "",
        sender_address: str,
        timeout_seconds: int = 20,
    ) -> None:
        self.host = host
        self.port = port
        self.use_tls = use_tls
        self.username = username
        self.password = password
        self.sender_address = sender_address
        self.timeout_seconds = timeout_seconds

    def _send_once(self, msg: EmailMessage) -> None:
        tls_ctx = ssl.create_default_context()
        if self.port == 465:
            with smtplib.SMTP_SSL(
                self.host, self.port, timeout=self.timeout_seconds, context=tls_ctx
            ) as smtp:
                if self.username:
                    smtp.login(self.username, self.password)
                smtp.send_message(msg)
            return

        with smtplib.SMTP(self.host, self.port, timeout=self.timeout_seconds) as smtp:
            if self.use_tls:
                smtp.starttls(context=tls_ctx)
            if self.username:
                smtp.login(self.username, self.password)
            smtp.send_message(msg)

    def send(self, message: EmailMessagePayload) -> None:
        msg = EmailMessage()
        msg["Subject"] = message.subject
        msg["From"] = self.sender_address
        msg["To"] = message.to
        msg.set_content(message.text_body)
        msg.add_alternative(message.html_body, subtype="html")

        try:
            self._send_once(msg)
        except (smtplib.SMTPServerDisconnected, smtplib.SMTPConnectError, TimeoutError, OSError):
            # Retry once on transient connection drops or timeouts
            self._send_once(msg)


@dataclass
class InMemoryEmailSender(EmailSender):
    """Test and dry-run email sender that captures emails in memory."""

    sent_messages: list[EmailMessagePayload] = field(default_factory=list)
    fail_on_recipient: str | None = None

    def send(self, message: EmailMessagePayload) -> None:
        if self.fail_on_recipient and message.to == self.fail_on_recipient:
            raise RuntimeError(f"Simulated SMTP failure for {message.to}")
        self.sent_messages.append(message)
