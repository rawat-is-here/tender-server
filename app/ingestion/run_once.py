import argparse

from sqlalchemy import select

from app.config import settings
from app.connectors.registry import build_connector_for_source
from app.db.models import Source
from app.db.seed import seed_from_configs
from app.db.session import SessionLocal, init_db
from app.ingestion.pipeline import run_source_poll
from app.notifications.mailer import EmailSender, InMemoryEmailSender, SmtpEmailSender
from app.notifications.service import parse_recipients


def _build_sender(dry_run: bool) -> EmailSender:
    if dry_run:
        return InMemoryEmailSender()
    return SmtpEmailSender(
        host=settings.smtp_host,
        port=settings.smtp_port,
        use_tls=settings.smtp_use_tls,
        username=settings.smtp_username,
        password=settings.smtp_password,
        sender_address=settings.email_from,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Run a single portal poll end-to-end.")
    parser.add_argument("--source", default="etenders", help="Source code from config/portals.json")
    parser.add_argument("--dry-run", action="store_true", help="Capture emails in memory instead of SMTP")
    parser.add_argument("--max-pages", type=int, default=1, help="Max pages per organisation")
    args = parser.parse_args()

    init_db()
    with SessionLocal() as db:
        seed_from_configs(db)
        source = db.scalar(select(Source).where(Source.code == args.source))
        if source is None:
            raise SystemExit(f"Unknown source code: {args.source}")

        connector = build_connector_for_source(
            source,
            max_pages_per_org=args.max_pages,
            timeout_seconds=settings.request_timeout_seconds,
        )
        sender = _build_sender(args.dry_run)
        recipients = parse_recipients(settings.email_recipients) or ["dryrun@example.com"]

        summary = run_source_poll(
            db,
            source=source,
            connector=connector,
            email_sender=sender,
            recipients=recipients,
        )
        print(
            f"Run [{summary.source_code}] status={summary.status} found={summary.records_found} "
            f"new={summary.new_count} updated={summary.updated_count} unchanged={summary.unchanged_count} "
            f"high={summary.high_matches} possible={summary.possible_matches} ignored={summary.ignored_count} "
            f"emails_sent={summary.emails_sent}"
        )
        if summary.error_message:
            print(f"Error: {summary.error_message}")
        if isinstance(sender, InMemoryEmailSender) and sender.sent_messages:
            print(f"\nSample dry-run email subject:\n  {sender.sent_messages[0].subject}")


if __name__ == "__main__":
    main()
