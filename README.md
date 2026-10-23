# Tender Notifier Lite

Internal tender discovery, Smart Checks filtering, and email alerting app for **PNC Infratech Limited** covering 5 NIC GePNIC portals (`etenders.gov.in`, `etender.up.nic.in`, `mahatenders.gov.in`, `mptenders.gov.in`, `eproc.rajasthan.gov.in`).

## Quick Start (Local Python)

1. Copy `.env.example` to `.env` and configure SMTP + `WEB_PASSWORD`:
   ```powershell
   copy .env.example .env
   ```
2. Seed the database and run a dry-run check across all 5 portals:
   ```powershell
   python -m app.db.seed
   python -m app.ingestion.run_all --dry-run --max-pages 1
   ```
3. Start the web UI and background scheduler:
   ```powershell
   uvicorn app.main:app --host 127.0.0.1 --port 8000
   ```
4. Open `http://127.0.0.1:8000/` (sign in with `WEB_USERNAME` / `WEB_PASSWORD`):
   - `/` — Tenders Feed + 1-click `Relevant` / `Not Relevant` feedback
   - `/sources` — Portal Health & Polling Runs
   - `/rules` — Smart Checks Rules Manager + Re-evaluate Open Tenders
   - `/pilot` — Parallel Pilot Calibration Report + CSV Export (`/pilot/export.csv`)
   - `/health` — Public readiness check

## Docker Compose Deployment (PostgreSQL)

```bash
cp .env.example .env   # set POSTGRES_PASSWORD, SMTP_*, WEB_PASSWORD
docker compose up -d --build
```
See [deployment/Caddyfile](./deployment/Caddyfile) for HTTPS reverse-proxy setup and [docs/phase5_operations_runbook.md](./docs/phase5_operations_runbook.md) for backup, restore, and pilot calibration procedures.

## Tests

```powershell
python -m pytest -v
```
All automated tests run offline against saved JSON fixtures in `tests/fixtures/` and an in-memory SQLite database.
