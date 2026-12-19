from datetime import timedelta
from math import ceil
from pathlib import Path
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.config import settings
from app.db.models import Source, SourceRun, Tender, TenderFeedback, utc_now
from app.db.session import get_db
from app.db.tender_filters import (
    AlertConfig,
    TenderFilterCriteria,
    format_inr,
    get_alert_config,
    non_reverse_bid_filter,
    paginate_filtered_tenders,
    parse_ist_date,
    parse_optional_int,
    save_alert_config,
)
from app.db.websites_catalog import (
    WEBSITES_CATALOG,
    apply_selected_websites,
    build_website_sql_filter,
    get_selected_website_slugs,
    get_selected_websites,
    resolve_display_website,
)
from app.ingestion.normalize import ensure_utc
from app.notifications.mailer import EmailSender, SmtpEmailSender
from app.notifications.service import parse_recipients, validate_recipients
from app.web.auth import (
    DISPLAY_NAME_COOKIE_NAME,
    SESSION_COOKIE_NAME,
    create_name_cookie,
    create_session_cookie,
    read_name_cookie,
    require_web_auth,
)

IST = ZoneInfo("Asia/Kolkata")
TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

router = APIRouter()

_VALID_VERDICTS = {"RELEVANT", "NOT_RELEVANT"}


def get_alert_email_sender() -> EmailSender:
    """Provide SMTP sender for manual alert dispatch (overridable in tests)."""
    return SmtpEmailSender(
        host=settings.smtp_host,
        port=settings.smtp_port,
        use_tls=settings.smtp_use_tls,
        username=settings.smtp_username,
        password=settings.smtp_password,
        sender_address=settings.email_from,
    )


def _fmt_ist(dt) -> str:
    utc_dt = ensure_utc(dt)
    if utc_dt is None:
        return "-"
    return utc_dt.astimezone(IST).strftime("%d %b %Y, %I:%M %p")


def _build_tender_rows(
    results: list[tuple[Tender, str]],
    selected_websites,
    now,
    latest_feedback: dict[int, str] | None = None,
) -> list[dict]:
    fb_map = latest_feedback or {}
    rows: list[dict] = []
    for t, src_code in results:
        reasons = t.match_reasons if isinstance(t.match_reasons, dict) else {}
        publish_utc = ensure_utc(t.publish_date)
        closing_utc = ensure_utc(t.closing_date)
        days_left = (closing_utc - now).days if closing_utc is not None else None
        display_site = resolve_display_website(selected_websites, src_code, t.authority)
        portal_label = display_site.badge_label if display_site and display_site.badge_label else src_code
        rows.append(
            {
                "id": t.id,
                "source_code": src_code,
                "portal_label": portal_label,
                "authority": t.authority,
                "original_tender_id": t.original_tender_id,
                "reference_no": t.reference_no,
                "title": t.title,
                "official_url": t.official_url,
                "publish_ist": _fmt_ist(t.publish_date),
                "publish_label": "Starts" if (publish_utc is not None and publish_utc > now) else "Announced",
                "closing_ist": _fmt_ist(t.closing_date),
                "days_left": days_left,
                "amount_display": format_inr(t.estimated_value),
                "match_outcome": t.match_outcome,
                "reason_summary": reasons.get("summary", ""),
                "feedback": fb_map.get(t.id),
            }
        )
    return rows


def _filter_context(
    criteria: TenderFilterCriteria,
    selected_websites,
    expiry_error: str,
    *,
    all_websites_label: str = "All Selected Websites",
) -> dict:
    return {
        "websites_filter": selected_websites,
        "all_websites_label": all_websites_label,
        "selected_source": criteria.source,
        "selected_outcome": criteria.outcome,
        "q": criteria.q,
        "dept": criteria.dept,
        "include_kw": criteria.include_kw,
        "exclude_kw": criteria.exclude_kw,
        "pub_from": criteria.pub_from,
        "pub_to": criteria.pub_to,
        "exp_lt": criteria.exp_lt,
        "closing_days": criteria.closing_days,
        "expiry_error": expiry_error,
        "amt_min": criteria.amt_min,
        "amt_max": criteria.amt_max,
        "include_expired": criteria.include_expired,
    }


ALLOWED_PER_PAGE = (50, 100, 150, 200, 500)


def _page_url(base_params: list[tuple[str, str]], page_num: int) -> str:
    params = [(k, v) for k, v in base_params if k != "page"]
    params.append(("page", str(page_num)))
    return f"/?{urlencode(params)}"


def _build_pagination_context(
    request: Request,
    *,
    page: int,
    per_page: int,
    total_count: int,
    shown_count: int,
) -> dict:
    total_pages = max(1, ceil(total_count / per_page)) if total_count > 0 else 1
    safe_page = min(max(1, page), total_pages)
    base_params = [(k, v) for k, v in request.query_params.multi_items() if k != "page"]
    if not any(k == "per_page" for k, _ in base_params):
        base_params.append(("per_page", str(per_page)))

    showing_start = ((safe_page - 1) * per_page + 1) if shown_count > 0 else 0
    showing_end = ((safe_page - 1) * per_page + shown_count) if shown_count > 0 else 0

    # Windowed page numbers: always show 1, last, and current +/- 2
    pages_to_show: set[int] = {1, total_pages}
    for p in range(max(1, safe_page - 2), min(total_pages, safe_page + 2) + 1):
        pages_to_show.add(p)
    sorted_pages = sorted(pages_to_show)

    page_items: list[dict] = []
    prev_p: int | None = None
    for p in sorted_pages:
        if prev_p is not None and p - prev_p > 1:
            page_items.append({"type": "ellipsis"})
        page_items.append(
            {
                "type": "page",
                "num": p,
                "active": p == safe_page,
                "url": _page_url(base_params, p),
            }
        )
        prev_p = p

    return {
        "page": safe_page,
        "per_page": per_page,
        "per_page_options": ALLOWED_PER_PAGE,
        "total_count": total_count,
        "total_pages": total_pages,
        "showing_start": showing_start,
        "showing_end": showing_end,
        "page_items": page_items,
        "prev_url": _page_url(base_params, safe_page - 1) if safe_page > 1 else "",
        "next_url": _page_url(base_params, safe_page + 1) if safe_page < total_pages else "",
    }


def _safe_redirect_target(raw_url: str | None, default: str = "/") -> str:
    if raw_url and raw_url.startswith("/") and not raw_url.startswith("//"):
        return raw_url
    return default


# --- Public Onboarding Routes: Splash -> Name (Step 1) -> Websites (Step 2) ---


@router.get("/welcome", response_class=HTMLResponse)
def splash_page(request: Request) -> HTMLResponse:
    return templates.TemplateResponse(
        request=request,
        name="onboarding/splash.html",
        context={"page_title": "Welcome — PNC Tender Portal"},
    )


@router.get("/onboarding/name", response_class=HTMLResponse)
def onboarding_name_page(request: Request) -> HTMLResponse:
    return templates.TemplateResponse(
        request=request,
        name="onboarding/name.html",
        context={
            "page_title": "Your Name — PNC Tender Portal",
            "onboarding_step": 1,
            "display_name": read_name_cookie(request),
            "error": "",
        },
    )


@router.post("/onboarding/name")
def onboarding_name_submit(
    request: Request,
    display_name: str = Form(...),
) -> Response:
    cleaned = " ".join(display_name.split())
    if not cleaned:
        return templates.TemplateResponse(
            request=request,
            name="onboarding/name.html",
            context={
                "page_title": "Your Name — PNC Tender Portal",
                "onboarding_step": 1,
                "display_name": "",
                "error": "Please enter your name to continue.",
            },
            status_code=400,
        )
    resp = RedirectResponse(url="/onboarding/sites", status_code=303)
    resp.set_cookie(
        key=DISPLAY_NAME_COOKIE_NAME,
        value=create_name_cookie(cleaned),
        httponly=True,
        samesite="lax",
    )
    resp.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=create_session_cookie(cleaned),
        httponly=True,
        samesite="lax",
        max_age=60 * 60 * 24,
    )
    return resp


@router.get("/logout")
def logout() -> RedirectResponse:
    resp = RedirectResponse(url="/welcome", status_code=303)
    resp.delete_cookie(SESSION_COOKIE_NAME)
    resp.delete_cookie(DISPLAY_NAME_COOKIE_NAME)
    return resp


# --- Protected Onboarding Step 2: 25-Website Dropdown ---


@router.get("/onboarding/sites", response_class=HTMLResponse, dependencies=[Depends(require_web_auth)])
def onboarding_sites_page(request: Request, db: Session = Depends(get_db)) -> HTMLResponse:
    selected_slugs = get_selected_website_slugs(db)
    return templates.TemplateResponse(
        request=request,
        name="onboarding/sites.html",
        context={
            "page_title": "Select Websites — PNC Tender Portal",
            "onboarding_step": 2,
            "websites": WEBSITES_CATALOG,
            "selected_slugs": selected_slugs,
        },
    )


@router.post("/onboarding/sites", dependencies=[Depends(require_web_auth)])
def onboarding_sites_submit(
    selected_sites: list[str] = Form(default=[]),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    apply_selected_websites(db, selected_sites)
    return RedirectResponse(url="/", status_code=303)


# --- Protected Dashboard Routes ---


@router.get("/websites", response_class=HTMLResponse, dependencies=[Depends(require_web_auth)])
def websites_page(
    request: Request,
    saved: int = Query(default=0),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    selected_slugs = get_selected_website_slugs(db)
    return templates.TemplateResponse(
        request=request,
        name="websites.html",
        context={
            "page_title": "Websites — PNC Tender Portal",
            "active_nav": "sites",
            "display_name": read_name_cookie(request),
            "websites": WEBSITES_CATALOG,
            "selected_slugs": selected_slugs,
            "saved": bool(saved),
        },
    )


@router.post("/websites", dependencies=[Depends(require_web_auth)])
def websites_submit(
    selected_sites: list[str] = Form(default=[]),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    apply_selected_websites(db, selected_sites)
    return RedirectResponse(url="/", status_code=303)


@router.get("/", response_class=HTMLResponse, dependencies=[Depends(require_web_auth)])
def tenders_page(
    request: Request,
    source: str = Query(default=""),
    outcome: str = Query(default="ALL"),
    q: str = Query(default=""),
    dept: str = Query(default=""),
    include_kw: str = Query(default=""),
    exclude_kw: str = Query(default=""),
    pub_from: str = Query(default=""),
    pub_to: str = Query(default=""),
    exp_lt: str = Query(default=""),
    closing_days: str = Query(default=""),
    amt_min: str = Query(default=""),
    amt_max: str = Query(default=""),
    table_dept: str = Query(default=""),
    table_q: str = Query(default=""),
    include_expired: bool = Query(default=False),
    page: int = Query(default=1, ge=1),
    per_page: int = Query(default=50),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    now = utc_now()
    selected_websites = get_selected_websites(db)
    base_scope = build_website_sql_filter(selected_websites) & non_reverse_bid_filter()

    raw_authorities = db.scalars(
        select(Tender.authority)
        .join(Source, Tender.source_id == Source.id)
        .where(base_scope, Tender.authority.is_not(None))
        .distinct()
    ).all()
    dept_entries: dict[str, str] = {}
    for auth in raw_authorities:
        if not auth or not auth.strip():
            continue
        parts = [p.strip() for p in auth.split("||") if p.strip()]
        if not parts:
            continue
        dept_entries[parts[0]] = parts[0]
        if len(parts) > 1:
            two_level = f"{parts[0]}||{parts[1]}"
            dept_entries[two_level] = f"{parts[0]} — {parts[1]}"
    department_options = sorted(
        [{"value": val, "label": lbl} for val, lbl in dept_entries.items()],
        key=lambda item: item["label"].lower(),
    )

    if include_expired:
        expired_count = db.scalar(
            select(func.count(Tender.id))
            .join(Source, Tender.source_id == Source.id)
            .where(
                base_scope,
                Tender.match_outcome == "IGNORED",
                Tender.closing_date.is_not(None),
                Tender.closing_date < now,
            )
        ) or 0
    else:
        expired_count = 0

    count_rows = db.execute(
        select(Tender.match_outcome, func.count(Tender.id))
        .join(Source, Tender.source_id == Source.id)
        .where(base_scope)
        .group_by(Tender.match_outcome)
    ).all()
    counts = {"MATCHED": 0, "IGNORED": 0}
    for k, v in count_rows:
        if k in ("HIGH_MATCH", "POSSIBLE_MATCH"):
            counts["MATCHED"] += v
        elif k == "IGNORED":
            counts["IGNORED"] += v

    if include_expired and expired_count:
        counts["MATCHED"] += expired_count
        counts["IGNORED"] = max(0, counts["IGNORED"] - expired_count)

    criteria = TenderFilterCriteria(
        source=source,
        outcome=outcome,
        q=q,
        dept=dept,
        include_kw=include_kw,
        exclude_kw=exclude_kw,
        pub_from=pub_from,
        pub_to=pub_to,
        exp_lt=exp_lt,
        closing_days=closing_days,
        amt_min=amt_min,
        amt_max=amt_max,
        include_expired=include_expired,
        table_dept=table_dept,
        table_q=table_q,
    )
    safe_per_page = per_page if per_page in ALLOWED_PER_PAGE else 50
    results, total_count, expiry_error = paginate_filtered_tenders(
        db,
        selected_websites,
        criteria,
        now=now,
        page=page,
        per_page=safe_per_page,
    )
    total_pages = max(1, ceil(total_count / safe_per_page)) if total_count > 0 else 1
    safe_page = min(max(1, page), total_pages)
    if safe_page != page:
        results, total_count, expiry_error = paginate_filtered_tenders(
            db,
            selected_websites,
            criteria,
            now=now,
            page=safe_page,
            per_page=safe_per_page,
        )

    tender_ids = [t.id for t, _ in results]
    latest_feedback: dict[int, str] = {}
    if tender_ids:
        fb_rows = db.scalars(
            select(TenderFeedback)
            .where(TenderFeedback.tender_id.in_(tender_ids))
            .order_by(TenderFeedback.id.asc())
        ).all()
        for fb in fb_rows:
            latest_feedback[fb.tender_id] = fb.verdict

    rows = _build_tender_rows(results, selected_websites, now, latest_feedback)
    pagination = _build_pagination_context(
        request,
        page=safe_page,
        per_page=safe_per_page,
        total_count=total_count,
        shown_count=len(rows),
    )

    current_url = str(request.url.path)
    if request.url.query:
        current_url = f"{current_url}?{request.url.query}"

    return templates.TemplateResponse(
        request=request,
        name="tenders.html",
        context={
            "page_title": "Tenders Feed — PNC Tender Portal",
            "active_nav": "tenders",
            "display_name": read_name_cookie(request),
            **_filter_context(criteria, selected_websites, expiry_error),
            "table_dept": table_dept,
            "table_q": table_q,
            "department_options": department_options,
            "counts": counts,
            "rows": rows,
            "pagination": pagination,
            "per_page": safe_per_page,
            "current_url": current_url,
        },
    )


def _validate_expiry_inputs(exp_lt: str, closing_days: str) -> str:
    has_exp_lt = parse_ist_date(exp_lt, end_of_day=False) is not None
    closing_days_val = parse_optional_int(closing_days)
    has_closing_days = closing_days_val is not None and closing_days_val >= 0
    if has_exp_lt and has_closing_days:
        return "Choose either Expiry Before (<) date or Closing Within (X Days) — both cannot be filled together."
    return ""


@router.get("/alerts", response_class=HTMLResponse, dependencies=[Depends(require_web_auth)])
def alerts_page(
    request: Request,
    saved: int = Query(default=0),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    all_websites = list(WEBSITES_CATALOG)
    cfg = get_alert_config(db)
    expiry_error = _validate_expiry_inputs(cfg.filters.exp_lt, cfg.filters.closing_days)

    status_msg = ""
    if saved:
        active_recipients = cfg.recipients or settings.email_recipients
        if cfg.enabled and active_recipients:
            status_msg = (
                f"Alert filters saved for {active_recipients}. "
                "New matching tenders across all 25 portals will be emailed within 5 minutes of discovery."
            )
        else:
            status_msg = "Alert filters saved."

    return templates.TemplateResponse(
        request=request,
        name="alerts.html",
        context={
            "page_title": "Set Email Alert — PNC Tender Portal",
            "active_nav": "alerts",
            "display_name": read_name_cookie(request),
            "recipients": cfg.recipients or settings.email_recipients,
            "alerts_enabled": cfg.enabled,
            **_filter_context(cfg.filters, all_websites, expiry_error, all_websites_label="All 25 Portals"),
            "status_msg": status_msg,
            "alert_error": "",
        },
    )


@router.post("/alerts", response_class=HTMLResponse, dependencies=[Depends(require_web_auth)])
def alerts_submit(
    request: Request,
    recipients: str = Form(default=""),
    alerts_enabled: bool = Form(default=False),
    source: str = Form(default=""),
    outcome: str = Form(default="ALL"),
    q: str = Form(default=""),
    dept: str = Form(default=""),
    include_kw: str = Form(default=""),
    exclude_kw: str = Form(default=""),
    pub_from: str = Form(default=""),
    pub_to: str = Form(default=""),
    exp_lt: str = Form(default=""),
    closing_days: str = Form(default=""),
    amt_min: str = Form(default=""),
    amt_max: str = Form(default=""),
    include_expired: bool = Form(default=False),
    db: Session = Depends(get_db),
) -> Response:
    all_websites = list(WEBSITES_CATALOG)
    criteria = TenderFilterCriteria(
        source=source,
        outcome=outcome,
        q=q,
        dept=dept,
        include_kw=include_kw,
        exclude_kw=exclude_kw,
        pub_from=pub_from,
        pub_to=pub_to,
        exp_lt=exp_lt,
        closing_days=closing_days,
        amt_min=amt_min,
        amt_max=amt_max,
        include_expired=include_expired,
    )
    expiry_error = _validate_expiry_inputs(exp_lt, closing_days)

    if expiry_error:
        return templates.TemplateResponse(
            request=request,
            name="alerts.html",
            context={
                "page_title": "Set Email Alert — PNC Tender Portal",
                "active_nav": "alerts",
                "display_name": read_name_cookie(request),
                "recipients": recipients,
                "alerts_enabled": alerts_enabled,
                **_filter_context(criteria, all_websites, expiry_error, all_websites_label="All 25 Portals"),
                "status_msg": "",
                "alert_error": expiry_error,
            },
            status_code=400,
        )

    parsed_recipients, recipient_error = validate_recipients(recipients)
    if recipient_error:
        return templates.TemplateResponse(
            request=request,
            name="alerts.html",
            context={
                "page_title": "Set Email Alert — PNC Tender Portal",
                "active_nav": "alerts",
                "display_name": read_name_cookie(request),
                "recipients": recipients,
                "alerts_enabled": alerts_enabled,
                **_filter_context(criteria, all_websites, "", all_websites_label="All 25 Portals"),
                "status_msg": "",
                "alert_error": recipient_error,
            },
            status_code=400,
        )

    normalized_recipients = ", ".join(parsed_recipients)
    cfg = AlertConfig(enabled=alerts_enabled, recipients=normalized_recipients, filters=criteria)
    save_alert_config(db, cfg)
    return RedirectResponse(url="/alerts?saved=1", status_code=303)


@router.post("/tenders/{tender_id}/feedback", dependencies=[Depends(require_web_auth)])
def submit_feedback(
    tender_id: int,
    verdict: str = Form(...),
    next_url: str = Form(default="/"),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    if verdict not in _VALID_VERDICTS:
        raise HTTPException(status_code=400, detail="Invalid verdict")
    tender = db.get(Tender, tender_id)
    if tender is None:
        raise HTTPException(status_code=404, detail="Tender not found")
    db.add(TenderFeedback(tender_id=tender.id, verdict=verdict))
    db.commit()
    return RedirectResponse(url=_safe_redirect_target(next_url, "/"), status_code=303)


ALLOWED_NOTIFICATION_HOURS = (1, 5, 12, 24)


@router.get("/notifications", response_class=HTMLResponse, dependencies=[Depends(require_web_auth)])
def notifications_center_page(
    request: Request,
    hours: int = Query(default=12),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    now = utc_now()
    safe_hours = hours if hours in ALLOWED_NOTIFICATION_HOURS else 12
    cutoff = now - timedelta(hours=safe_hours)
    all_websites = list(WEBSITES_CATALOG)
    recent = list(
        db.execute(
            select(Tender, Source.code)
            .join(Source, Tender.source_id == Source.id)
            .where(
                non_reverse_bid_filter(),
                Tender.first_seen_at >= cutoff,
                or_(Tender.publish_date.is_(None), Tender.publish_date >= cutoff),
            )
            .order_by(Tender.first_seen_at.desc(), Tender.id.desc())
            .limit(500)
        ).all()
    )
    rows = _build_tender_rows(recent, all_websites, now)
    for row_dict, (t, _src) in zip(rows, recent):
        row_dict["discovered_ist"] = _fmt_ist(t.first_seen_at)

    return templates.TemplateResponse(
        request=request,
        name="notifications.html",
        context={
            "page_title": "Notification Center — PNC Tender Portal",
            "active_nav": "notifications",
            "display_name": read_name_cookie(request),
            "selected_hours": safe_hours,
            "hours_options": ALLOWED_NOTIFICATION_HOURS,
            "rows": rows,
        },
    )


@router.get("/sources", response_class=HTMLResponse, dependencies=[Depends(require_web_auth)])
def sources_page(request: Request, db: Session = Depends(get_db)) -> HTMLResponse:
    sources_raw = db.scalars(select(Source).order_by(Source.id.asc())).all()
    sources_ctx = [
        {
            "code": s.code,
            "name": s.name,
            "base_url": s.base_url,
            "poll_interval_mins": s.poll_interval_mins,
            "org_count": len(s.target_organisations or []),
            "enabled": s.enabled,
            "consecutive_failures": s.consecutive_failures,
            "last_success_ist": _fmt_ist(s.last_success_at),
            "last_error": s.last_error,
        }
        for s in sources_raw
    ]

    run_rows = db.execute(
        select(SourceRun, Source.code)
        .join(Source, SourceRun.source_id == Source.id)
        .order_by(SourceRun.id.desc())
        .limit(50)
    ).all()
    runs_ctx = [
        {
            "started_ist": _fmt_ist(run.started_at),
            "source_code": src_code,
            "status": run.status,
            "records_found": run.records_found,
            "new_count": run.new_count,
            "updated_count": run.updated_count,
            "error_message": run.error_message,
        }
        for run, src_code in run_rows
    ]

    return templates.TemplateResponse(
        request=request,
        name="sources.html",
        context={
            "page_title": "Sources Health — PNC Tender Portal",
            "active_nav": "sources",
            "display_name": read_name_cookie(request),
            "sources": sources_ctx,
            "runs": runs_ctx,
        },
    )
