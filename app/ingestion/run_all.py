import argparse

from app.config import settings
from app.db.seed import seed_from_configs
from app.db.session import SessionLocal, init_db
from app.notifications.mailer import InMemoryEmailSender
from app.notifications.service import parse_recipients
from app.scheduler.jobs import build_smtp_sender, run_all_sources_once


def main() -> None:
    parser = argparse.ArgumentParser(description="Poll all enabled procurement portals once.")
    parser.add_argument("--dry-run", action="store_true", help="Capture emails in memory instead of SMTP")
    parser.add_argument("--max-pages", type=int, default=1, help="Max pages per organisation")
    args = parser.parse_args()

    init_db()
    with SessionLocal() as db:
        seed_from_configs(db)
        sender = InMemoryEmailSender() if args.dry_run else build_smtp_sender()
        recipients = parse_recipients(settings.email_recipients) or ["dryrun@example.com"]
        admin_recipients = parse_recipients(settings.admin_alert_emails)

        summaries = run_all_sources_once(
            db,
            email_sender=sender,
            recipients=recipients,
            admin_recipients=admin_recipients,
            max_pages_per_org=args.max_pages,
        )
        for s in summaries:
            print(
                f"[{s.source_code}] status={s.status} found={s.records_found} "
                f"new={s.new_count} updated={s.updated_count} unchanged={s.unchanged_count} "
                f"high={s.high_matches} possible={s.possible_matches} ignored={s.ignored_count} "
                f"emails={s.emails_sent}"
                + (f" err={s.error_message}" if s.error_message else "")
            )


if __name__ == "__main__":
    main()
