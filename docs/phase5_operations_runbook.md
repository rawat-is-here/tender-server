# Phase 5 Operations & Parallel Pilot Runbook

## 1. Pre-Pilot Hardening Checklist
- [ ] Copy `.env.example` to `.env` (never commit `.env` to Git).
- [ ] Replace `WEB_PASSWORD` (`change-me-ui-password`) with a strong password.
- [ ] Set real `SMTP_HOST`, `SMTP_PORT`, `SMTP_USERNAME`, `SMTP_PASSWORD`, `EMAIL_FROM`, `EMAIL_RECIPIENTS`, and `ADMIN_ALERT_EMAILS`.
- [ ] Serve behind HTTPS in production (see [deployment/Caddyfile](../deployment/Caddyfile)).
- [ ] Schedule daily database backups and verify one restore drill before pilot start.

---

## 2. Backup & Restore

### Create a Backup
Works for both SQLite (hot online `.backup()`) and PostgreSQL (`pg_dump`):
```powershell
python -m scripts.backup_db --backup-dir backups --keep 14
```

### Restore from a Backup
```powershell
python -m scripts.restore_db backups/tender_notifier_YYYYMMDD_HHMMSS.db
```

---

## 3. Parallel Pilot Protocol (1–2 Weeks)
Run the notifier alongside the tender team's normal daily portal checks:

1. **Daily:** Team receives instant `[NEW TENDER]` / `[UPDATED DEADLINE]` emails and the `09:00 AM IST` `[DAILY TENDER DIGEST]` + 7/3/1-day reminders.
2. **Feedback capture:** On `/`, team marks false-positive alerts as `Not Relevant` and checks `IGNORED` listings occasionally for any missed tenders (`Relevant`).
3. **Weekly calibration (every Friday):**
   - Open `/pilot` and review:
     - **Ignored False Negatives** (target: `0`). If `> 0`, add the missing work keyword or priority authority on `/rules` and click **Re-evaluate All Open Tenders**.
     - **High-Match False Positives** (e.g., toll-agency tenders like `"user fee agency"` if out of scope). Add the noise phrase as `EXCLUDE_KW` on `/rules`.
     - **Portal Uptime & Email Delivery Rate**.
   - Export `/pilot/export.csv` to compare against manual spreadsheets.

---

## 4. Incident Response
- **Repeated Portal Failure (`[SOURCE ERROR]` email):**
  1. Check `/sources` for the latest `error_message` and `last_success_at`.
  2. Test the single portal manually without affecting the other 4:
     ```powershell
     python -m app.ingestion.run_once --source <portal_code> --dry-run --max-pages 1
     ```
  3. If NIC changed an endpoint or a portal is in maintenance, disable only that portal in DB (`sources.enabled = false`) while fixing its connector so other portals keep running cleanly.
