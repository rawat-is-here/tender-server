# Phase 0 Discovery & Verification Report

**Date:** 18 December 2026  
**Scope:** Live public access check, offline fixture capture, and initial rule freeze for [Tender_Notifier_Lite_Plan.md](../../Tender_Notifier_Lite_Plan.md).

---

## 1. Key Technical Discovery

All five NIC GePNIC portals now run the **`GePNIC_2X_Home_UI`** Vue single-page app backed by `/nggepnic_home_service/...` JSON endpoints:

- **Session initialization:** `GET /nggepnic_home_service/home/getToken` (with `Origin` and `Referer` headers) returns `200 Server is up` and sets `JSESSIONID`.
- **Organisation-filtered active tenders (NO CAPTCHA):**  
  `POST /nggepnic_home_service/home/front-end-latest-active-tenders-orgwise`  
  Payload: `{"limit": 10, "offset": 0, "isCountRequest": true, "org": "<Exact Organisation Name>"}`  
  Returns paginated records with `tenderId`, `tenderRefNo`, `tenderTitle`, `orgDept`, `publishDate`, `closingDate`, `openingDate`, `tenderBasicId`, and `workItemId`.
- **Active organisation directory (NO CAPTCHA):**  
  `POST /nggepnic_home_service/activesearch/get-org-list-active` returns the exact active organisation dropdown names (`dropdownList`).
- **Portal homepage feed (NO CAPTCHA):**  
  `POST /nggepnic_home_service/home/get-home-page-active-tenders` returns the latest 10 active tenders and latest corrigendums.
- **Detail / Document boundary (CAPTCHA-protected):**  
  Opening `/TenderInfoDetails` on the portal sets `captchaShow = true`, and document downloads require CAPTCHA/auth. Therefore, alerts embed the direct portal deep link (`https://<portal>/FrontEndTenderDetailsExternal?tnid={workItemId}`) for 1-click human review without any CAPTCHA bypassing.

---

## 2. Pilot Portals Verified

| # | Portal | URL | Status | Sample Org Checked | Active Tenders Count Observed |
|---|---|---|---|---|---:|
| 1 | CPPP / Central | `https://etenders.gov.in` | **Verified (No CAPTCHA)** | `National Highways Authority of India` | 432 |
| 2 | UP e-Procurement | `https://etender.up.nic.in` | **Verified (No CAPTCHA)** | `Chief Engineer Agra Zone PWD Agra UP` | 222 |
| 3 | Maharashtra e-Tenders | `https://mahatenders.gov.in` | **Verified (No CAPTCHA)** | `Maharashtra State Road Development Corporation` | 26 |
| 4 | MP e-Tenders | `https://mptenders.gov.in` | **Verified (No CAPTCHA)** | `Madhya Pradesh Road Development Corporation Limited` | 30 |
| 5 | Rajasthan e-Procurement | `https://eproc.rajasthan.gov.in` | **Verified (No CAPTCHA)** | `PWD - CE AND AS` | 1,107 |

### Deferred Portal
- **IREPS (`https://www.ireps.gov.in`):** `POST /epsn/guestLogin.do` returned `captchaVerification.js` (image + audio CAPTCHA) even for guest tender search. Per the no-CAPTCHA-bypass rule, IREPS is deferred from automated polling and Rajasthan (`eproc.rajasthan.gov.in`) takes slot #5.

---

## 3. Environment Notes
- **Python:** 3.14.6 (`httpx`, `bs4`, `fastapi`, `sqlalchemy`, `apscheduler`, `pydantic`, `playwright` installed).
- **Git:** 2.54.0 installed.
- **Docker:** Not currently installed on this machine (`docker` command not found). Phase 1 will support both Docker Compose (for deployment) and local Python + SQLite/PostgreSQL so development is not blocked.

---

## 4. Phase 0 Deliverables Created
- Offline portal fixtures (`tests/fixtures/*_active_tenders.json`, `*_org_list.json`, `*_orgwise_sample.json` — 15 files)
- Verified portal & target organisation config: [config/portals.json](../config/portals.json)
- Initial Smart Checks rules: [config/smart_checks_rules.json](../config/smart_checks_rules.json)
- Environment template (SMTP / DB / schedule): [.env.example](../.env.example)

## 5. Remaining Human Inputs Before Phase 2 Email Live Test
1. Confirm any additional UP PWD zones / organisations from `tests/fixtures/up_org_list.json` that the team wants watched.
2. Review `config/smart_checks_rules.json` with your father's team (adjust include/exclude keywords).
3. Supply real SMTP credentials and recipient emails in `.env` (copied from `.env.example`).
