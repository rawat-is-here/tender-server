# 25 Tender Portals — Source & Access Map

This map shows how all **25 catalog portals** in [app/db/websites_catalog.py](app/db/websites_catalog.py) are fetched from [config/portals.json](config/portals.json) and [app/connectors/registry.py](app/connectors/registry.py), split into **Open (Automated)** vs **Gated (CAPTCHA / Login / Deferred)**.

- **Open & Automated:** **22 portals** fetched every 5 minutes via **16 active source connectors** (no CAPTCHA needed for listing discovery).
- **Gated / Manual-Only:** **3 portals** (`IREPS`, `MSTC`, `RVNL`) blocked by CAPTCHA, bidder login, or client-side JS routing through IREPS.

---

## Visual Map (Mermaid)

```mermaid
flowchart LR
    %% ===== ACCESS CATEGORIES =====
    subgraph OPEN["OPEN / AUTOMATED (22 Portals via 16 Sources)"]
        direction LR

        subgraph GEPNIC["NIC GePNIC 2X JSON API (6 Sources -> 13 Portals)"]
            direction TB
            S_ET["etenders (etenders.gov.in)"]
            S_UP["up (etender.up.nic.in)"]
            S_MAHA["maha (mahatenders.gov.in)"]
            S_MP["mp (mptenders.gov.in)"]
            S_CIL["coalindia (coalindiatenders.nic.in)"]
            S_NTPC["ntpc (eprocurentpc.nic.in)"]

            P1["1. CPPP"]
            P3["3. NHAI"]
            P4["4. MoRTH"]
            P11["11. NHSRCL"]
            P12["12. NCRTC"]
            P13["13. DMRC"]
            P14["14. AAI"]
            P20["20. POWERGRID"]
            P24["24. NMCG"]

            P6["6. UPEIDA"]
            P23["23. Jal Jeevan Mission"]
            P7["7. MahaTenders"]
            P15["15. Coal India"]
            P19["19. NTPC"]

            S_ET --> P1 & P3 & P4 & P11 & P12 & P13 & P14 & P20 & P24
            S_UP --> P6 & P23
            S_MP --> P23
            S_MAHA --> P7
            S_CIL --> P15
            S_NTPC --> P19
        end

        subgraph JSON_API["Direct Public JSON API (2 Sources -> 2 Portals)"]
            direction TB
            S_GEM["gem (bidplus.gem.gov.in)"] --> P2["2. GeM"]
            S_NMDC["nmdc (nmdcportals.nmdc.co.in)"] --> P17["17. NMDC"]
        end

        subgraph HTML_RSS["Direct Public HTML Tables & RSS (8 Sources -> 9 Portals, incl. dual-source UPEIDA & NMCG)"]
            direction TB
            S_NHIDCL["nhidcl (nhidcl.com/en/tender)"] --> P5["5. NHIDCL"]
            S_UPEIDA["upeida_web (upeida.up.gov.in)"] --> P6
            S_DFCCIL["dfccil (dfccil.com/Home/ActiveTender)"] --> P10["10. DFCCIL"]
            S_SECI["seci (seci.co.in/tenders)"] --> P18["18. SECI"]
            S_PFCCL["pfccl (pfcclindia.com/tender-new.php)"] --> P21["21. PFCCL"]
            S_RECPDCL["recpdcl (recpdcl.in/tenders)"] --> P22["22. RECPDCL"]
            S_NMCG["nmcg (nmcg.nic.in/tenders.aspx)"] --> P24
            S_BSE["bse_notices RSS (bseindia.com/data/xml/notices.xml)"] --> P25["25. BSE India"]
        end
    end

    subgraph GATED["GATED / MANUAL-ONLY (3 Portals)"]
        direction TB
        G_CAP["CAPTCHA: captchaVerification.js"] --> P8["8. IREPS (ireps.gov.in)"]
        G_LOG["CAPTCHA + Bidder Login"] --> P16["16. MSTC (mstcecommerce.com)"]
        G_JS["JS Shell + Routed via IREPS"] --> P9["9. RVNL (rvnl.org)"]
    end

    classDef openSrc fill:#eff6ff,stroke:#1d4ed8,color:#1e3a8a
    classDef portalOpen fill:#ecfdf5,stroke:#059669,color:#065f46
    classDef portalGated fill:#fef2f2,stroke:#dc2626,color:#991b1b
    classDef gateReason fill:#fff7ed,stroke:#d97706,color:#92400e

    class S_ET,S_UP,S_MAHA,S_MP,S_CIL,S_NTPC,S_GEM,S_NMDC,S_NHIDCL,S_UPEIDA,S_DFCCIL,S_SECI,S_PFCCL,S_RECPDCL,S_NMCG,S_BSE openSrc
    class P1,P2,P3,P4,P5,P6,P7,P10,P11,P12,P13,P14,P15,P17,P18,P19,P20,P21,P22,P23,P24,P25 portalOpen
    class P8,P9,P16 portalGated
    class G_CAP,G_LOG,G_JS gateReason
```

---

## Complete 25-Portal Breakdown

| # | Portal | Sector | Status | Source Code(s) | Fetch Method / Gate Reason |
|---:|---|---|---|---|---|
| 1 | **CPPP** (`eprocure.gov.in`) | Multi-sector | Open | `etenders` | GePNIC 2X JSON API (`etenders.gov.in`) |
| 2 | **GeM** (`gem.gov.in`) | Multi-sector | Open | `gem` | Public JSON API (`bidplus.gem.gov.in`) — reverse bids `/R/` excluded |
| 3 | **NHAI** (`nhai.gov.in`) | Roads – NH / Expressway | Open | `etenders` | GePNIC 2X JSON API filtered by NHAI org |
| 4 | **MoRTH** (`morth.nic.in`) | Roads – NH | Open | `etenders` | GePNIC 2X JSON API filtered by MoRTH org |
| 5 | **NHIDCL** (`nhidcl.com`) | Roads – NH (North-East) | Open | `nhidcl` | Public HTML table (`nhidcl.com/en/tender`) |
| 6 | **UPEIDA** (`upeida.up.gov.in`) | Roads – SH / Expressway | Open | `up`, `upeida_web` | GePNIC UP JSON API + direct HTML table (`upeida.up.gov.in/en/page/e-tenders`) |
| 7 | **MahaTenders** (`mahatenders.gov.in`) | Roads – SH | Open | `maha` | GePNIC 2X JSON API (`mahatenders.gov.in`) |
| 8 | **IREPS** (`ireps.gov.in`) | Railways | **Gated** | *(none)* | Image + audio CAPTCHA (`captchaVerification.js`) on guest search |
| 9 | **RVNL** (`rvnl.org`) | Railways | **Gated** | *(none)* | Client-side JS shell; tenders routed via CAPTCHA-gated IREPS |
| 10 | **DFCCIL** (`dfccil.com`) | Railways – Freight Corridor | Open | `dfccil` | Public HTML table (`dfccil.com/Home/ActiveTender`) |
| 11 | **NHSRCL** (`nhsrcl.in`) | Railways – High Speed | Open | `etenders` | GePNIC 2X JSON API filtered by NHSRCL org |
| 12 | **NCRTC** (`ncrtc.in`) | Metro / RRTS | Open | `etenders` | GePNIC 2X JSON API filtered by NCRTC org |
| 13 | **DMRC** (`delhimetrorail.com`) | Metro | Open | `etenders` | GePNIC 2X JSON API filtered by DMRC org |
| 14 | **AAI** (`aai.aero`) | Airport | Open | `etenders` | GePNIC 2X JSON API filtered by AAI org |
| 15 | **Coal India** (`coalindiatenders.nic.in`) | Coal | Open | `coalindia` | GePNIC 2X JSON API (`coalindiatenders.nic.in`) |
| 16 | **MSTC** (`mstcecommerce.com`) | Coal / Mining – Auctions | **Gated** | *(none)* | CAPTCHA-protected access + bidder login required |
| 17 | **NMDC** (`nmdc.co.in`) | Mining | Open | `nmdc` | Public JSON API (`nmdcportals.nmdc.co.in/nmdctender`) |
| 18 | **SECI** (`seci.co.in`) | Solar / Renewable | Open | `seci` | Public HTML table (`seci.co.in/tenders`) |
| 19 | **NTPC** (`ntpc.co.in`) | Solar / Power | Open | `ntpc` | GePNIC 2X JSON API (`eprocurentpc.nic.in`) |
| 20 | **POWERGRID** (`powergrid.in`) | Transmission | Open | `etenders` | GePNIC 2X JSON API filtered by POWERGRID org |
| 21 | **PFCCL** (`pfcclindia.com`) | Transmission – TBCB | Open | `pfccl` | Public HTML links (`pfcclindia.com/tender-new.php`) |
| 22 | **RECPDCL** (`recpdcl.in`) | Transmission – TBCB | Open | `recpdcl` | Public HTML links (`recpdcl.in/tenders`) |
| 23 | **Jal Jeevan Mission** (`jaljeevanmission.gov.in`) | Water | Open | `up`, `mp` | GePNIC UP & MP JSON APIs filtered by UP Jal Nigam / SWSM / MP Jal Nigam |
| 24 | **NMCG** (`nmcg.nic.in`) | Water | Open | `nmcg`, `etenders` | Direct HTML table (`nmcg.nic.in/tenders.aspx`) + CPPP GePNIC API |
| 25 | **BSE India** (`bseindia.com`) | Competitor credentials | Open *(via RSS)* | `bse_notices` | Public RSS XML (`bseindia.com/data/xml/notices.xml`); `api.bseindia.com` is Akamai WAF `403`-gated |
