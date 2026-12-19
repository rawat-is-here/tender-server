# Tender Portals Access & Automation Status

This document summarizes which procurement portals are completely public and automated without CAPTCHA, versus which portals require CAPTCHA (or manual access) even for watching new tenders, based on [config/portals.json](../config/portals.json) and [app/db/websites_catalog.py](../app/db/websites_catalog.py).

---

## 1. Completely Public Portals (Automated Polling Active - 16 Sources / 22 Catalog Websites)

These portals expose public JSON APIs, HTML tender tables, or RSS feeds with **no CAPTCHA** for discovering active tenders:

### A. NIC GePNIC 2X Portals (Public Org-wise JSON API)
| Source Code | Portal Name | Base URL | Catalog Websites Covered |
|---|---|---|---|
| `etenders` | CPPP / Central eProcurement | https://etenders.gov.in | CPPP, NHAI, MoRTH, NHSRCL, NCRTC, DMRC, AAI, POWERGRID, NMCG (CPPP) |
| `up` | UP e-Procurement | https://etender.up.nic.in | UPEIDA (UP Portal), Jal Jeevan Mission (UP Jal Nigam / SWSM) |
| `maha` | Maharashtra e-Tenders | https://mahatenders.gov.in | Maharashtra e-Tendering |
| `mp` | Madhya Pradesh e-Tenders | https://mptenders.gov.in | Jal Jeevan Mission (MP Jal Nigam) |
| `coalindia` | Coal India e-Procurement | https://coalindiatenders.nic.in | Coal India Ltd |
| `ntpc` | NTPC e-Procurement | https://eprocurentpc.nic.in | NTPC Ltd |

### B. Direct Public JSON / API Portals
| Source Code | Portal Name | Base URL | Catalog Website |
|---|---|---|---|
| `gem` | Government e-Marketplace (GeM) | https://bidplus.gem.gov.in | GeM |
| `nmdc` | NMDC Tender Portal | https://nmdcportals.nmdc.co.in/nmdctender | NMDC Ltd |

### C. Direct Public HTML Tables & RSS Feeds
| Source Code | Portal Name | Base URL | Catalog Website |
|---|---|---|---|
| `nhidcl` | NHIDCL Tenders | https://nhidcl.com/en/tender | NHIDCL |
| `dfccil` | DFCCIL Active Tenders | https://dfccil.com/Home/ActiveTender | DFCCIL |
| `seci` | SECI Tenders | https://www.seci.co.in/tenders | SECI |
| `nmcg` | National Mission for Clean Ganga | https://nmcg.nic.in/tenders.aspx | NMCG |
| `upeida_web` | UPEIDA Official e-Tenders Page | https://upeida.up.gov.in/en/page/e-tenders | UPEIDA |
| `recpdcl` | RECPDCL Tenders | https://www.recpdcl.in/tenders | RECPDCL |
| `pfccl` | PFCCL Tenders | https://www.pfcclindia.com/tender-new.php | PFCCL |
| `bse_notices` | BSE India Notices RSS | https://www.bseindia.com/data/xml/notices.xml | BSE India |

*(Note: The `api.bseindia.com` Corporate Announcements API is blocked by Akamai WAF `403`, so BSE is monitored via the public `bse_notices` RSS feed instead.)*

---

## 2. Portals Requiring CAPTCHA / Gated Even for Watching New Tenders (3 Catalog Websites)

Per strict no-CAPTCHA-bypass rules, these 3 portals are deferred from automated scraping and marked as manual-only in [app/db/websites_catalog.py](../app/db/websites_catalog.py):

| # | Portal | URL | Reason Automated Watching Is Blocked |
|---|---|---|---|
| 1 | **Indian Railways e-Procurement System (IREPS)** | https://www.ireps.gov.in | Public guest search (`/epsn/guestLogin.do`) enforces `captchaVerification.js` (image + audio CAPTCHA) even to view/search new tenders. |
| 2 | **MSTC e-Commerce** | https://www.mstcecommerce.com | CAPTCHA-protected access and requires bidder login for auctions/listings. |
| 3 | **Rail Vikas Nigam Ltd (RVNL)** | https://rvnl.org/active-tenders | Client-side JS shell with no static public tender table; RVNL tenders are routed through CAPTCHA-gated IREPS. |
