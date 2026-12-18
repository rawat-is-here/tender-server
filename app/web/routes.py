from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import settings
from app.db.models import Source, SourceRun, Tender, TenderFeedback, utc_now
from app.db.session import get_db
from app.db.tender_filters import (
    AlertConfig,
    TenderFilterCriteria,
    format_inr,
    get_alert_config,
    query_filtered_tenders,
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
from app.notifications.service import parse_recipients, send_filtered_alert_email
from app.web.auth import (
    DISPLAY_NAME_COOKIE_NAME,
    SESSION_COOKIE_NAME,
    create_name_cookie,
    create_session_cookie,
    read_name_cookie,
    require_web_auth,
    verify_credentials,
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


def _safe_redirect_target(raw_url: str | None, default: str = "/") -> str:
    if raw_url and raw_url.startswith("/") and not raw_url.startswith("//"):
        return raw_url
    return default


# --- Public Onboarding Routes: Splash -> Name (Page 1) -> Login (Page 2) ---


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
    resp = RedirectResponse(url="/onboarding/login", status_code=303)
    resp.set_cookie(
        key=DISPLAY_NAME_COOKIE_NAME,
        value=create_name_cookie(cleaned),
        httponly=True,
        samesite="lax",
    )
    return resp


@router.get("/onboarding/login", response_class=HTMLResponse)
def onboarding_login_page(request: Request) -> Response:
    display_name = read_name_cookie(request).strip()
    if not display_name:
        return RedirectResponse(url="/onboarding/name", status_code=303)
    return templates.TemplateResponse(
        request=request,
        name="onboarding/login.html",
        context={
            "page_title": "Authorised Sign In — PNC Tender Portal",
            "onboarding_step": 2,
            "display_name": display_name,
            "username": "",
            "error": "",
        },
    )


@router.post("/onboarding/login")
def onboarding_login_submit(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
) -> Response:
    display_name = read_name_cookie(request).strip()
    if not display_name:
        return RedirectResponse(url="/onboarding/name", status_code=303)
    cleaned_user = username.strip()
    if not verify_credentials(cleaned_user, password):
        return templates.TemplateResponse(
            request=request,
            name="onboarding/login.html",
            context={
                "page_title": "Authorised Sign In — PNC Tender Portal",
                "onboarding_step": 2,
                "display_name": display_name,
                "username": cleaned_user,
                "error": "Invalid authorised username or password.",
            },
            status_code=401,
        )
    resp = RedirectResponse(url="/onboarding/sites", status_code=303)
    resp.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=create_session_cookie(cleaned_user),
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


# --- Protected Onboarding Page 3: 25-Website Dropdown ---


@router.get("/onboarding/sites", response_class=HTMLResponse, dependencies=[Depends(require_web_auth)])
def onboarding_sites_page(request: Request, db: Session = Depends(get_db)) -> HTMLResponse:
    selected_slugs = get_selected_website_slugs(db)
    return templates.TemplateResponse(
        request=request,
        name="onboarding/sites.html",
        context={
            "page_title": "Select Websites — PNC Tender Portal",
            "onboarding_step": 3,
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
    db: Session = Depends(get_db),
) -> HTMLResponse:
    now = utc_now()
    selected_websites = get_selected_websites(db)
    base_scope = build_website_sql_filter(selected_websites)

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
    results, expiry_error = query_filtered_tenders(db, selected_websites, criteria, now=now, limit=200)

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
            "current_url": current_url,
        },
    )


@router.get("/alerts", response_class=HTMLResponse, dependencies=[Depends(require_web_auth)])
def alerts_page(
    request: Request,
    saved: int = Query(default=0),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    now = utc_now()
    all_websites = list(WEBSITES_CATALOG)
    cfg = get_alert_config(db)
    results, expiry_error = query_filtered_tenders(db, None, cfg.filters, now=now, limit=50)
    preview_rows = _build_tender_rows(results, all_websites, now)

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
            "preview_rows": preview_rows,
            "status_msg": "Alert filters saved." if saved else "",
            "alert_error": "",
        },
    )


@router.post("/alerts", response_class=HTMLResponse, dependencies=[Depends(require_web_auth)])
def alerts_submit(
    request: Request,
    recipients: str = Form(default=""),
    alerts_enabled: bool = Form(default=False),
    action: str = Form(default="save"),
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
    email_sender: EmailSender = Depends(get_alert_email_sender),
) -> Response:
    now = utc_now()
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
    results, expiry_error = query_filtered_tenders(db, None, criteria, now=now, limit=50)
    preview_rows = _build_tender_rows(results, all_websites, now)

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
                "preview_rows": preview_rows,
                "status_msg": "",
                "alert_error": expiry_error,
            },
            status_code=400,
        )

    cfg = AlertConfig(enabled=alerts_enabled, recipients=recipients, filters=criteria)
    save_alert_config(db, cfg)

    if action == "send_now":
        parsed_recipients = parse_recipients(cfg.recipients)
        if not parsed_recipients:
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
                    "preview_rows": preview_rows,
                    "status_msg": "",
                    "alert_error": "Please enter at least one recipient email address before sending.",
                },
                status_code=400,
            )
        if not results:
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
                    "preview_rows": preview_rows,
                    "status_msg": "Alert filters saved. No open tenders matched to send.",
                    "alert_error": "",
                },
            )
        email_pairs = []
        for t, src_code in results:
            site = resolve_display_website(all_websites, src_code, t.authority)
            label = site.badge_label if site and site.badge_label else src_code
            email_pairs.append((t, label))

        sent = send_filtered_alert_email(
            db,
            tenders=email_pairs,
            recipients=parsed_recipients,
            sender=email_sender,
            now=now,
        )
        db.commit()
        if sent == 0:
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
                    "preview_rows": preview_rows,
                    "status_msg": "",
                    "alert_error": "Saved alert filters, but SMTP email delivery failed. Check SMTP settings.",
                },
                status_code=500,
            )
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
                "preview_rows": preview_rows,
                "status_msg": f"Alert email sent to {', '.join(parsed_recipients)} with {len(email_pairs)} matching tender(s).",
                "alert_error": "",
            },
        )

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
