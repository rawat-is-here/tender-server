from pathlib import Path
from pydantic_settings import BaseSettings, SettingsConfigDict

BASE_DIR = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    """Application settings loaded from environment variables or .env."""

    model_config = SettingsConfigDict(
        env_file=str(BASE_DIR / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    database_url: str = f"sqlite:///{(BASE_DIR / 'tender_notifier.db').as_posix()}"

    smtp_host: str = "smtp.example.com"
    smtp_port: int = 587
    smtp_use_tls: bool = True
    smtp_username: str = ""
    smtp_password: str = ""
    email_from: str = "Tender Notifier <alerts@example.com>"
    email_recipients: str = ""
    admin_alert_emails: str = ""

    whatsapp_enabled: bool = False
    whatsapp_api_url: str = "https://graph.facebook.com/v20.0"
    whatsapp_phone_number_id: str = ""
    whatsapp_access_token: str = ""
    whatsapp_recipients: str = ""
    whatsapp_template_name: str = ""

    timezone: str = "Asia/Kolkata"
    daily_digest_hour: int = 9
    daily_digest_minute: int = 0
    request_timeout_seconds: int = 25
    enable_scheduler: bool = True
    max_pages_per_org: int = 3

    session_secret: str = "pnc-tender-notifier-session-secret-change-me"

    google_client_id: str = ""
    google_client_secret: str = ""
    google_redirect_uri: str = ""
    public_base_url: str = ""

    portals_config_path: Path = BASE_DIR / "config" / "portals.json"


settings = Settings()
