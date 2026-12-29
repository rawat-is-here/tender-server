# PNC Tender Portal — Tender Notifier Lite

Internal tender discovery, filtering, and instant alerting platform built for **PNC Infratech Pvt. Ltd.**.  
It continuously monitors **25 Indian public procurement portals** (22 automated across 16 live sources every 5 minutes + 3 CAPTCHA/login-gated manual portals) and sends instant email alerts whenever new tenders or title/deadline updates match configured criteria.

---

## 1. Architecture

```mermaid
flowchart TB
    subgraph PORTALS["25 Catalog Portals"]
        GEP["6 NIC GePNIC 2X JSON APIs<br/>(etenders, up, maha, mp, coalindia, ntpc)"]
        API["2 Direct JSON APIs<br/>(gem, nmdc)"]
        HTML["8 Direct HTML / RSS Feeds<br/>(nhidcl, dfccil, seci, nmcg, upeida_web, recpdcl, pfccl, bse_notices)"]
        GATED["3 Gated Portals (Manual)<br/>(IREPS, MSTC, RVNL)"]
    end

    subgraph CORE["Backend Pipeline (FastAPI + APScheduler)"]
        SCHED["APScheduler (5-min interval per source, staggered + jitter)"]
        CONN["Connectors (app/connectors/)<br/>Retry, 401 session refresh, block & DOM detection"]
        DEDUP["Dedup & History (app/ingestion/dedup.py)<br/>NEW / UPDATED (title & closing date) / UNCHANGED"]
        RULES["Smart Checks & Filters (app/rules/, tender_filters.py)<br/>VALID & EXPIRED classification"]
    end

    subgraph DB["Storage (SQLite WAL / PostgreSQL)"]
        TABLES["sources, source_runs, tenders, tender_history,<br/>notification_logs, tender_feedback, filter_rules, app_settings"]
    end

    subgraph DELIVERY["Alerting & Web UI"]
        EMAIL["SMTP Email Alerts (SmtpEmailSender)<br/>Post-commit dispatch + auto-retry (up to 3x)"]
        WA["WhatsApp Cloud API (Optional, off by default)"]
        UI["FastAPI + Jinja2 Web Portal<br/>/, /alerts, /notifications, /sources, /emails, /websites"]
    end

    SCHED --> CONN
    GEP & API & HTML --> CONN
    CONN --> DEDUP --> RULES --> TABLES
    TABLES --> EMAIL & WA & UI
```

### Key Modules
- **`app/connectors/`**: Portal-specific fetchers (`gepnic.py`, `gem.py`, `nmdc.py`, `html_sites.py`) built on `base.py` (`request_with_retry`, `detect_block_or_error_page`, typed `ConnectorBlockedError` / `ConnectorParseError`).
- **`app/ingestion/`**:
  - `pipeline.py`: Runs network fetch/parse **before** opening a DB write transaction, commits `SourceRun` + `Tender` updates, and sends notifications **after** `db.commit()` (`commit_per_log=True`) to prevent SQLite lock contention.
  - `dedup.py`: Deduplicates by `(source_id, original_tender_id)`, records `TenderHistory` for title/deadline changes, and preserves existing `closing_date` if a flaky scrape temporarily omits it.
  - `normalize.py`: IST-to-UTC parsing, `sanitize_http_url()` (XSS guard), `validate_safe_fetch_url()` (SSRF guard), and `redact_secrets()`.
- **`app/db/`**: SQLAlchemy 2.0 ORM (`models.py`), SQLite WAL + auto-column migration (`session.py`), 25-portal catalog mapping (`websites_catalog.py`), and dynamic SQL/regex filtering (`tender_filters.py`).
- **`app/scheduler/jobs.py`**: Staggered 5-minute polling per source, `recover_stale_runs()` on startup, and `retry_failed_notifications()` after each poll.
- **`app/notifications/`**: Idempotent SMTP delivery (`mailer.py`, `service.py`, `templates.py`) and optional Meta WhatsApp Cloud API (`whatsapp.py`).
- **`app/web/`**: FastAPI routes (`routes.py`), HMAC-signed cookie session onboarding (`auth.py`), and Jinja2 templates (`templates/`).

See [portal_sources_map.md](portal_sources_map.md) for the complete 25-portal source mapping diagram.

---

## 2. Specialties of the Project

- **25-Portal Mapping Over 16 Live Sources:** Maps multi-org portals like CPPP (`etenders`) to individual authorities (`NHAI`, `MoRTH`, `NHSRCL`, `NCRTC`, `DMRC`, `AAI`, `POWERGRID`, `NMCG`) and state portals (`up`, `mp`) to `UPEIDA` and `Jal Jeevan Mission`.
- **UI Selection Never Silences Alerts:** Selecting specific websites in `/websites` only filters the **Tenders Feed** (`/`) showcase. All 16 active sources remain enabled in the background, and **Set Alert** (`/alerts`) monitors all 25 portals.
- **Anti-Noise & Anti-Sliding-Window Design:**
  - **Stale slide suppression:** Old tenders that slide back into a portal's top-150 page are recorded in the DB (`skipped_count`) without triggering fake "new tender" alerts or cluttering the Notification Center (`/notifications`).
  - **Outage-recovery window:** Uses `min(now - 24h, last_success_at - 2h)` so tenders published during extended downtime are still caught on recovery.
  - **GeM Reverse Bids Excluded:** `GEM/.../R/...` reverse auctions (`b_bid_type=2`) are filtered out from ingestion, feeds, Notification Center, and alerts.
  - **Focused Alert Triggers:** Instant alerts fire only on **New Tenders** (unified `[NEW TENDER]` — no separate `URGENT` tag) and **Title / Deadline Updates** (`[UPDATED DEADLINE]` / `[UPDATED TENDER]`). Daily digests and 7/3/1-day deadline reminder emails are disabled.
  - **Unified Valid / Expired Model:** Open tenders are classified as `VALID` (and automatically transition to `EXPIRED` when their closing date passes); all `VALID` tenders trigger instant alerts when Set Alert criteria match.
- **Partial-Org Fault Tolerance (GePNIC):** If one department inside a GePNIC portal (e.g. `etenders` or `up`) fails, working departments still ingest and the run is recorded as `PARTIAL` without advancing `last_success_at`.
- **Safe Cache Clearing & Backups:** `scripts/clear_cache.py` wipes `notification_logs`, `source_runs`, `tender_feedback`, and `app_settings` while preserving discovered `tenders` and `sources` (preventing email re-floods).

---

## 3. Known Shortcomings & Limitations

1. **3 CAPTCHA / Login-Gated Portals (`IREPS`, `MSTC`, `RVNL`):**  
   These portals enforce image/audio CAPTCHAs (`captchaVerification.js`), bidder logins, or JS shells routed through IREPS. They are marked manual-only in the catalog and are not polled automatically.
2. **No Automated Tender Budget / Amount Extraction in Live Polling:**  
   Many government portals gate NIT/BOQ PDFs behind CAPTCHAs or expose broken/404 direct PDF links. Because reliable PDF amounts cannot be fetched across all portals, the Amount column and amount filter were removed from the UI (`app/ingestion/budget_extractor.py` and `app/ingestion/ai_guard.py` remain standalone utilities, not wired into the live pipeline).
3. **HTML Connectors Depend on `<table>` Structure:**  
   HTML portals (`nhidcl`, `dfccil`, `seci`, `nmcg`, `upeida_web`) raise `PARSE_ERROR` if no `<table>` is found. This catches broken/blocked pages accurately, but if a portal removes its `<table>` completely on 0-tender days or switches to `<div>` cards, it will report `FAILED` (`PARSE_ERROR`) until tenders reappear in a table.
4. **Single-Account SMTP Rate Limits:**  
   Sending via a single Gmail App Password is subject to Google's daily sending limits if very broad alert filters match large bursts of tenders.
5. **BSE Corporate Announcements WAF:**  
   `api.bseindia.com` blocks automated clients via Akamai WAF (`403`), so BSE monitoring relies on the public `bse_notices` RSS feed instead.

---

## 4. Future Plans

1. **Production-Scale Monitoring (changedetection.io-inspired):**  
   Adopt finer-grained change diffing, snapshot archiving, and scalable worker/queue separation for high-frequency polling.
2. **WhatsApp & Multi-Channel Alerts:**  
   Enable live WhatsApp Cloud API notifications (`app/notifications/whatsapp.py` is already scaffolded behind `WHATSAPP_ENABLED`) alongside Email and in-app Notification Center alerts.
3. **Gated Portals & PDF Budget Pipeline:**  
   Add sanctioned handling for CAPTCHA-gated portals (`IREPS`, `MSTC`, `RVNL`) and re-enable regex/OCR + AI-guarded budget extraction (`budget_extractor.py` + `ai_guard.py`) once reliable PDF retrieval is in place.

---

## 5. How to Run It for the Company

### Prerequisites
- Python **3.11+** (tested on Python 3.14)
- A Gmail account with **2-Step Verification** enabled and a **Google App Password** for SMTP

### Option A: Run Locally on Windows (Recommended for Office PC / Server)

1. **Install dependencies:**
   ```powershell
   pip install -e .
   ```

2. **Create and configure `.env`:**
   ```powershell
   copy .env.example .env
   ```
   Edit `.env` with your company SMTP credentials and a random `SESSION_SECRET`:
   ```env
   DATABASE_URL=sqlite:///./tender_notifier.db

   SMTP_HOST=smtp.gmail.com
   SMTP_PORT=587
   SMTP_USE_TLS=true
   SMTP_USERNAME=your-alert-email@gmail.com
   SMTP_PASSWORD=your-16-char-google-app-password
   EMAIL_FROM=PNC Tender Portal <your-alert-email@gmail.com>
   EMAIL_RECIPIENTS=
   ADMIN_ALERT_EMAILS=admin@pncinfratech.com

   SESSION_SECRET=replace-with-a-long-random-secret
   ```
   *(Leave `EMAIL_RECIPIENTS` blank if you want recipients managed dynamically from the **Set Alert** page in the web UI.)*

3. **Start the application (web UI + 5-minute background scheduler):**
   - For this PC only:
     ```powershell
     uvicorn app.main:app --host 127.0.0.1 --port 8000
     ```
   - To make it accessible to the team on the office LAN:
     ```powershell
     uvicorn app.main:app --host 0.0.0.0 --port 8000
     ```
   *(On startup, `app.main` automatically creates/migrates SQLite tables, recovers any interrupted runs, seeds the 16 sources from `config/portals.json`, and starts polling.)*

4. **First-time UI setup:**
   - Open `http://127.0.0.1:8000` (or `http://<server-ip>:8000`).
   - Enter your name on the onboarding screen and choose the websites to display on the **Tenders Feed** (`/`).
   - Go to **Set Alert** (`/alerts`), enter comma-separated recipient emails, configure any keyword/portal filters, and click **Save Alert Filters**.

### Option B: Run with Docker Compose (PostgreSQL Production)

```bash
cp .env.example .env   # Configure POSTGRES_PASSWORD, SMTP_*, SESSION_SECRET
docker compose up -d --build
```
See [deployment/Caddyfile](deployment/Caddyfile) for HTTPS reverse-proxy setup.

### Useful Operations & Maintenance Commands

```powershell
# Run full automated test suite (offline against saved fixtures)
python -m pytest -v

# Manually poll all enabled portals once (dry-run without sending emails)
python -m app.ingestion.run_all --dry-run --max-pages 1

# Clear cache (logs, runs, feedback, saved UI settings) while keeping tenders & sources
python -m scripts.clear_cache

# Backup / restore SQLite database
python -m scripts.backup_db
python -m scripts.restore_db backups/<backup_file>.db
```
