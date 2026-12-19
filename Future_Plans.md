# PNC Tender Portal - Future Plans

1. **`changedetection.io` Production Scale & Improvements**
   - Introduce `changedetection.io` in Docker to monitor static listing pages and shortlisted tender URLs for corrigendums, deadline extensions, and document updates.
   - Connect `changedetection.io` webhooks to the backend so diffs trigger targeted re-checks and update alerts without heavy custom scraping.

2. **WhatsApp & In-App Channel Notifications**
   - Complete end-to-end WhatsApp Business Cloud API integration (opt-in, approved templates, and recipient configuration on `/alerts`) alongside SMTP email.
   - Enhance the Notification Center (`/notifications`) with unread indicators and update/corrigendum badges.

3. **CAPTCHA-Gated Portals (IREPS, RVNL, MSTC)**
   - Cover CAPTCHA-protected portals without bypassing protections: ingest official portal alert emails into a dedicated mailbox, or connect a commercial aggregator API / manual CSV fallback.

4. **Reliable Tender PDF Links + Regex-Based Budget Extraction (`pypdf`)**
   - Audit and fix broken/placeholder tender links per portal (e.g., `recpdcl` `#` anchors, portal detail pages that host the PDF link, and handling GePNIC `tnid` link expiry).
   - Once valid PDF URLs are captured, download them safely (with SSRF and size checks) and extract estimated project cost / budget deterministically using `pypdf` + regex (`app/ingestion/budget_extractor.py` & `app/ingestion/normalize.py`):
     - **Corrigendum-first precedence:** Parse Corrigendum / Addendum PDFs before primary NITs and BOQ spreadsheets so revised budgets always override original figures.
     - **Indian currency & unit normalization:** Deterministically convert `Crore` / `Cr` (`x 10,000,000`), `Lakh` / `Lac` (`x 100,000`), and comma-formatted INR (`₹`, `Rs.`, `/-`) into exact integer rupees.
     - **Noise & fee rejection:** Ignore Tender Fee, Document Fee, and EMD lines when extracting project value (only using EMD 2%-5% back-calculation as a low-confidence fallback range when no explicit budget is disclosed).
     - **Scanned PDFs:** Optionally plug in an OCR callback only when `pypdf` extracts empty text.

5. **Resolving the 150-Tender Sliding Cap (Preventing Old Tenders from Resurfacing)**
   - **Current limitation:** `GePNICConnector` defaults to `max_pages_per_org = 3` (`50` rows/page = `150` rows per organisation). For large authorities with >150 active tenders (e.g., NHAI), when a top-150 tender closes, an older tender at rank 151 slides into rank 150 and is seen for the first time.
   - **Current mitigation:** `run_source_poll` suppresses `new_count` and instant alerts for newly seen tenders whose `publish_date` is older than the outage-aware cutoff (`min(now - 24h, last_success_at - 2h)`), while still saving them to the database.
   - **Future fix:**
     - Paginate through all pages (`totalCount` / `recordsTotal`) during an initial full sync or periodic nightly reconciliation sweep so rank 151+ tenders are already known in the database.
     - During 5-minute incremental polls, stop pagination as soon as a full page of already-known, unchanged tender IDs is encountered (cursor/watermark-assisted early stop) instead of relying on a hard 150-row cap.

6. **Distinguishing & Handling Reverse Bids (`GEM/.../R/...`)**
   - **Current state:** Reverse Bids / Reverse Auctions (`GEM/.../R/...`, `b_bid_type == 2` on GeM) are filtered out in `GeMBidsConnector.parse_listings`, `non_reverse_bid_filter()` in SQL queries, and `matches_alert_criteria()`.
   - **How to distinguish them cleanly if/when supported:**
     - **GeM JSON fields:** Check `b_bid_type == 2` (Reverse Auction) vs `b_bid_type == 1` (Standard Bid), `b_bid_to_ra == 1`, and the `b_bid_number` prefix (`GEM/<year>/R/<id>` vs `GEM/<year>/B/<id>`).
     - **Parent Bid Linkage:** GeM includes `b_bid_number_parent` (e.g., `GEM/2026/B/8340642`) and `b_id_parent` on Reverse Auction records. Store a `bid_type` (`STANDARD`, `REVERSE_AUCTION`) and `parent_tender_id` column on `Tender` so Reverse Auctions can be linked to their parent tender, shown with a dedicated `RA` badge, and toggled independently in filters/alerts instead of being mixed with new tenders.

7. **Deadline Reminder Emails (7 / 3 / 1 Days Before Closing)**
   - **Current state:** `send_deadline_reminders()` in `app/notifications/service.py` and `render_deadline_reminder()` in `app/notifications/templates.py` are already implemented and unit-tested (`tests/test_reminders.py`), using IST calendar-day milestones (`days_left in (7, 3, 1)`), feedback filtering (skipping `NOT_RELEVANT`, including `HIGH_MATCH` and `RELEVANT`), and idempotency keys (`DEADLINE_REMINDER:{tender_id}:{days_left}d:{closing_stamp}:{recipient}`).
   - **Future enablement:** Wire `send_deadline_reminders()` into the scheduled daily job (with user opt-in/toggle on `/alerts`) once the team wants automated pre-deadline reminder emails alongside instant alerts.

8. **Daily Digest Email**
   - **Current state:** `send_daily_digest()` in `app/notifications/service.py` and `render_daily_digest()` in `app/notifications/templates.py` are implemented and unit-tested (`tests/test_notifications.py`), summarizing the last 24h of `POSSIBLE_MATCH` tenders and upcoming `HIGH_MATCH` deadlines within 7 days, with once-per-IST-day idempotency (`DAILY_DIGEST:{YYYY-MM-DD}:{recipient}`). Currently `daily_digest_job()` in `app/scheduler/jobs.py` is a no-op (`return 0`).
   - **Future enablement:** Enable `daily_digest_job()` at `DAILY_DIGEST_HOUR` / `DAILY_DIGEST_MINUTE` (`09:00 IST` default) and add a `/alerts` toggle + digest recipient setting so users can receive a single morning summary email.
