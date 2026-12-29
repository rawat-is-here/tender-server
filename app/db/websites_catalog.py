import json
from dataclasses import dataclass, field

from sqlalchemy import false, or_, select
from sqlalchemy.orm import Session
from sqlalchemy.sql.elements import ColumnElement

from app.db.models import AppSetting, Source, Tender, User, utc_now
from app.db.users import get_or_create_user_preference

SELECTED_WEBSITES_KEY = "selected_websites"


@dataclass(frozen=True, slots=True)
class WebsiteEntry:
    sno: int
    slug: str
    sector: str
    name: str
    url: str
    source_codes: tuple[str, ...]
    coverage_note: str
    badge_label: str = ""
    authority_prefixes: dict[str, tuple[str, ...]] = field(default_factory=dict)


WEBSITES_CATALOG: tuple[WebsiteEntry, ...] = (
    WebsiteEntry(1, "cppp", "Multi-sector", "Central Public Procurement Portal (CPPP)", "https://eprocure.gov.in", ("etenders",), "Live via CPPP", badge_label="CPPP"),
    WebsiteEntry(2, "gem", "Multi-sector", "Government e-Marketplace (GeM)", "https://gem.gov.in", ("gem",), "Live via GeM Bids", badge_label="GeM"),
    WebsiteEntry(3, "nhai", "Roads – NH / Expressway", "National Highways Authority of India (NHAI)", "https://nhai.gov.in", ("etenders",), "Live via CPPP", badge_label="NHAI", authority_prefixes={"etenders": ("National Highways Authority of India",)}),
    WebsiteEntry(4, "morth", "Roads – NH", "Ministry of Road Transport & Highways (MoRTH)", "https://morth.nic.in", ("etenders",), "Live via CPPP", badge_label="MoRTH", authority_prefixes={"etenders": ("Ministry of Road Transport",)}),
    WebsiteEntry(5, "nhidcl", "Roads – NH (North-East & strategic)", "NHIDCL", "https://nhidcl.com", ("nhidcl",), "Live direct", badge_label="NHIDCL"),
    WebsiteEntry(6, "upeida", "Roads – SH / Expressway", "UP Expressways Industrial Development Authority (UPEIDA)", "https://upeida.up.gov.in", ("up", "upeida_web"), "Live direct + UP Portal", badge_label="UPEIDA", authority_prefixes={"up": ("U.P. Expressways Industrial Development Authority",)}),
    WebsiteEntry(7, "mahatenders", "Roads – SH (State portals)", "Maharashtra e-Tendering", "https://mahatenders.gov.in", ("maha",), "Live direct", badge_label="MahaTenders"),
    WebsiteEntry(8, "ireps", "Railways", "Indian Railways e-Procurement System (IREPS)", "https://www.ireps.gov.in", (), "CAPTCHA-gated (manual link)", badge_label="IREPS"),
    WebsiteEntry(9, "rvnl", "Railways", "Rail Vikas Nigam Ltd (RVNL)", "https://rvnl.org", (), "Manual / IREPS", badge_label="RVNL"),
    WebsiteEntry(10, "dfccil", "Railways – Freight Corridor", "DFCCIL", "https://dfccil.com", ("dfccil",), "Live direct", badge_label="DFCCIL"),
    WebsiteEntry(11, "nhsrcl", "Railways – High Speed", "National High Speed Rail Corp. (NHSRCL)", "https://nhsrcl.in", ("etenders",), "Live via CPPP", badge_label="NHSRCL", authority_prefixes={"etenders": ("National High Speed Rail",)}),
    WebsiteEntry(12, "ncrtc", "Metro / RRTS", "National Capital Region Transport Corp. (NCRTC)", "https://ncrtc.in", ("etenders",), "Routed via CPPP", badge_label="NCRTC", authority_prefixes={"etenders": ("National Capital Region Transport", "NCRTC")}),
    WebsiteEntry(13, "dmrc", "Metro", "Delhi Metro Rail Corporation (DMRC)", "https://www.delhimetrorail.com", ("etenders",), "Live via CPPP", badge_label="DMRC", authority_prefixes={"etenders": ("Delhi Metro Rail",)}),
    WebsiteEntry(14, "aai", "Airport", "Airports Authority of India (AAI)", "https://www.aai.aero", ("etenders",), "Live via CPPP", badge_label="AAI", authority_prefixes={"etenders": ("Airports Authority of India",)}),
    WebsiteEntry(15, "coalindia", "Coal", "Coal India Ltd – tenders", "https://coalindiatenders.nic.in", ("coalindia",), "Live direct", badge_label="Coal India"),
    WebsiteEntry(16, "mstc", "Coal / Mining – Auctions", "MSTC e-Commerce", "https://www.mstcecommerce.com", (), "CAPTCHA-gated (manual link)", badge_label="MSTC"),
    WebsiteEntry(17, "nmdc", "Mining", "NMDC Ltd", "https://www.nmdc.co.in", ("nmdc",), "Live direct", badge_label="NMDC"),
    WebsiteEntry(18, "seci", "Solar / Renewable", "Solar Energy Corporation of India (SECI)", "https://www.seci.co.in", ("seci",), "Live direct", badge_label="SECI"),
    WebsiteEntry(19, "ntpc", "Solar / Power", "NTPC Ltd", "https://www.ntpc.co.in", ("ntpc",), "Live direct", badge_label="NTPC"),
    WebsiteEntry(20, "powergrid", "Transmission", "Power Grid Corporation of India (POWERGRID)", "https://www.powergrid.in", ("etenders",), "Live via CPPP", badge_label="POWERGRID", authority_prefixes={"etenders": ("POWERGRID", "Power Grid")}),
    WebsiteEntry(21, "pfccl", "Transmission – TBCB", "PFC Consulting Ltd (PFCCL)", "https://www.pfcclindia.com", ("pfccl",), "Live direct", badge_label="PFCCL"),
    WebsiteEntry(22, "recpdcl", "Transmission – TBCB", "REC Power Development & Consultancy (RECPDCL)", "https://www.recpdcl.in", ("recpdcl",), "Live direct", badge_label="RECPDCL"),
    WebsiteEntry(23, "jjm", "Water", "Jal Jeevan Mission", "https://jaljeevanmission.gov.in", ("up", "mp"), "Live via State Portals", badge_label="JJM", authority_prefixes={"up": ("State Water And Sanitation Mission", "UP Jal Nigam", "U P Jal Nigam", "Construction and Design Services  UP Jal Nigam", "Construction and Design Services UP Jal Nigam"), "mp": ("Madhya Pradesh Jal Nigam",)}),
    WebsiteEntry(24, "nmcg", "Water", "National Mission for Clean Ganga (NMCG)", "https://nmcg.nic.in", ("nmcg", "etenders"), "Live direct + CPPP", badge_label="NMCG", authority_prefixes={"etenders": ("National Ganga River Basin Project", "National Mission for Clean Ganga")}),
    WebsiteEntry(25, "bse", "Competitor credentials", "BSE India – Corporate Announcements", "https://www.bseindia.com", ("bse_notices",), "Live BSE Notices RSS", badge_label="BSE"),
)

_BY_SLUG = {w.slug: w for w in WEBSITES_CATALOG}


def get_website_by_slug(slug: str) -> WebsiteEntry | None:
    return _BY_SLUG.get(slug)


def get_selected_website_slugs(db: Session, *, user: User | None = None) -> list[str]:
    """Return currently saved website slugs (defaults to all 25 if not yet configured)."""
    if user is not None:
        pref = get_or_create_user_preference(db, user)
        if pref.selected_websites_json:
            valid = [s for s in pref.selected_websites_json if s in _BY_SLUG]
            if valid:
                return valid
        return [w.slug for w in WEBSITES_CATALOG]

    row = db.scalar(select(AppSetting).where(AppSetting.key == SELECTED_WEBSITES_KEY))
    if row is None or not row.value_json:
        return [w.slug for w in WEBSITES_CATALOG]
    try:
        parsed = json.loads(row.value_json)
        if isinstance(parsed, list):
            return [s for s in parsed if s in _BY_SLUG]
    except ValueError:
        pass
    return [w.slug for w in WEBSITES_CATALOG]


def get_selected_websites(db: Session, *, user: User | None = None) -> list[WebsiteEntry]:
    """Return WebsiteEntry objects for the user's selected websites in catalog order."""
    selected = set(get_selected_website_slugs(db, user=user))
    return [w for w in WEBSITES_CATALOG if w.slug in selected]


def matches_website_entry(entry: WebsiteEntry, source_code: str, authority: str | None) -> bool:
    """Return True if a tender from (source_code, authority) belongs to the given WebsiteEntry."""
    if source_code not in entry.source_codes:
        return False
    prefixes = entry.authority_prefixes.get(source_code)
    if not prefixes:
        return True
    auth_lower = (authority or "").strip().lower()
    return any(auth_lower.startswith(p.lower()) for p in prefixes)


def resolve_display_website(
    selected_entries: list[WebsiteEntry],
    source_code: str,
    authority: str | None,
) -> WebsiteEntry | None:
    """Pick the most specific selected WebsiteEntry matching (source_code, authority)."""
    specific = [
        w for w in selected_entries
        if w.authority_prefixes.get(source_code) and matches_website_entry(w, source_code, authority)
    ]
    if specific:
        return specific[0]
    broad = [
        w for w in selected_entries
        if not w.authority_prefixes.get(source_code) and matches_website_entry(w, source_code, authority)
    ]
    return broad[0] if broad else None


def build_website_sql_filter(entries: list[WebsiteEntry]) -> ColumnElement[bool]:
    """Build a SQLAlchemy filter matching tenders belonging to any entry in `entries`."""
    clauses: list[ColumnElement[bool]] = []
    for entry in entries:
        for src_code in entry.source_codes:
            prefixes = entry.authority_prefixes.get(src_code)
            if prefixes:
                auth_or = or_(*(Tender.authority.ilike(f"{p}%") for p in prefixes))
                clauses.append((Source.code == src_code) & auth_or)
            else:
                clauses.append(Source.code == src_code)
    if not clauses:
        return false()
    return or_(*clauses)


def apply_selected_websites(
    db: Session,
    selected_slugs: list[str],
    *,
    user: User | None = None,
) -> list[str]:
    """Persist selected website slugs for UI/alert filtering while keeping all sources enabled for fetching."""
    valid_slugs = [s for s in selected_slugs if s in _BY_SLUG]
    now = utc_now()

    if user is not None:
        pref = get_or_create_user_preference(db, user, now=now)
        pref.selected_websites_json = valid_slugs
        pref.updated_at = now
    else:
        row = db.scalar(select(AppSetting).where(AppSetting.key == SELECTED_WEBSITES_KEY))
        encoded = json.dumps(valid_slugs)
        if row is None:
            db.add(AppSetting(key=SELECTED_WEBSITES_KEY, value_json=encoded, updated_at=now))
        else:
            row.value_json = encoded
            row.updated_at = now

    all_sources = db.scalars(select(Source)).all()
    for src in all_sources:
        src.enabled = True

    db.commit()
    return valid_slugs
