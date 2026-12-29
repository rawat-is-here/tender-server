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
from app.db.models import NotificationLog, Source, SourceRun, Tender, TenderFeedback, User, UserPreference, utc_now
from app.db.session import get_db
from app.db.tender_filters import (
    AlertConfig,
    TenderFilterCriteria,
    clear_saved_feed_filters,
    count_filtered_outcomes,
    get_alert_config,
    get_saved_feed_filters,
    join_source_filters,
    join_table_dept_filters,
    non_reverse_bid_filter,
    paginate_filtered_tenders,
    parse_ist_date,
    parse_optional_int,
    parse_source_filters,
    parse_table_dept_filters,
    save_alert_config,
    save_saved_feed_filters,
)
from app.db.websites_catalog import (
    WEBSITES_CATALOG,
    apply_selected_websites,
    build_website_sql_filter,
    get_selected_website_slugs,
    get_selected_websites,
    get_website_by_slug,
    resolve_display_website,
)
from app.ingestion.normalize import ensure_utc, sanitize_http_url
from app.notifications.mailer import EmailSender, SmtpEmailSender
from app.notifications.service import parse_recipients, validate_recipients
from app.rules.engine import expire_closed_tenders
from app.web.auth import (
    DISPLAY_NAME_COOKIE_NAME,
    OAUTH_STATE_COOKIE_NAME,
    SESSION_COOKIE_NAME,
    GoogleOAuthError,
    build_google_authorize_url,
    create_name_cookie,
    create_oauth_state_cookie,
    create_session_cookie,
    exchange_google_code_for_userinfo,
    generate_oauth_state,
    get_current_user,
    is_google_oauth_configured,
    read_name_cookie,
    require_web_auth,
    resolve_google_redirect_uri,
    verify_oauth_state_cookie,
    verify_session_cookie,
)
from app.db.users import upsert_google_user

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
                "official_url": sanitize_http_url(t.official_url, fallback="#"),
                "publish_ist": _fmt_ist(t.publish_date),
                "publish_label": "Starts" if (publish_utc is not None and publish_utc > now) else "Announced",
                "closing_ist": _fmt_ist(t.closing_date),
                "previous_closing_ist": _fmt_ist(t.previous_closing_date) if t.previous_closing_date else "",
                "days_left": days_left,
                "is_expired": closing_utc is not None and closing_utc < now,
                "status": t.status or "ACTIVE",
                "is_updated": bool(
                    t.previous_closing_date is not None
                    or (
                        t.last_updated_at is not None
                        and t.first_seen_at is not None
                        and ensure_utc(t.last_updated_at) > ensure_utc(t.first_seen_at)  # type: ignore[operator]
                    )
                ),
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
        "selected_sources": parse_source_filters(criteria.source),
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
        "include_expired": criteria.include_expired,
    }


ALLOWED_PER_PAGE = (50, 100, 150, 200, 500)


def _page_url(base_params: list[tuple[str, str]], page_num: int, *, base_path: str = "/") -> str:
    params = [(k, v) for k, v in base_params if k != "page"]
    params.append(("page", str(page_num)))
    return f"{base_path}?{urlencode(params)}"


def _build_pagination_context(
    request: Request,
    *,
    page: int,
    per_page: int,
    total_count: int,
    shown_count: int,
    explicit_params: list[tuple[str, str]] | None = None,
) -> dict:
    total_pages = max(1, ceil(total_count / per_page)) if total_count > 0 else 1
    safe_page = min(max(1, page), total_pages)
    if explicit_params is not None:
        base_params = [(k, v) for k, v in explicit_params if k != "page"]
    else:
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
                "url": _page_url(base_params, p, base_path=request.url.path),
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
        "prev_url": _page_url(base_params, safe_page - 1, base_path=request.url.path) if safe_page > 1 else "",
        "next_url": _page_url(base_params, safe_page + 1, base_path=request.url.path) if safe_page < total_pages else "",
    }


def _safe_redirect_target(raw_url: str | None, default: str = "/") -> str:
    if raw_url and raw_url.startswith("/") and not raw_url.startswith("//"):
        return raw_url
    return default


def _nav_user_context(request: Request, user: User | None) -> dict[str, str]:
    if user is not None:
        avatar = sanitize_http_url(user.avatar_url or "", fallback="")
        return {
            "display_name": user.display_name or read_name_cookie(request) or user.email,
            "user_email": user.email,
            "user_avatar": avatar,
        }
    return {
        "display_name": read_name_cookie(request),
        "user_email": "",
        "user_avatar": "",
    }


# --- Public Onboarding Routes: Splash -> Name (Step 1) -> Websites (Step 2) ---


@router.get("/welcome", response_class=HTMLResponse)
def splash_page(request: Request) -> HTMLResponse:
    next_url = "/login" if is_google_oauth_configured() else "/onboarding/name"
    return templates.TemplateResponse(
        request=request,
        name="onboarding/splash.html",
        context={
            "page_title": "Welcome - PNC Tender Portal",
            "next_url": next_url,
        },
    )


@router.get("/login", response_class=HTMLResponse)
def login_page(
    request: Request,
    error: str = Query(default=""),
) -> Response:
    if verify_session_cookie(request.cookies.get(SESSION_COOKIE_NAME)) is not None:
        return RedirectResponse(url="/", status_code=303)
    return templates.TemplateResponse(
        request=request,
        name="onboarding/login.html",
        context={
            "page_title": "Sign In - PNC Tender Portal",
            "auth_pill": "Google Sign-In",
            "google_configured": is_google_oauth_configured(),
            "error": error.strip(),
        },
    )


@router.get("/auth/google/start")
def google_auth_start(request: Request) -> RedirectResponse:
    if not is_google_oauth_configured():
        return RedirectResponse(
            url="/login?" + urlencode({"error": "Google Sign-In is not configured on this server yet."}),
            status_code=303,
        )
    state = generate_oauth_state()
    redirect_uri = resolve_google_redirect_uri(request)
    auth_url = build_google_authorize_url(redirect_uri, state)
    is_https = (
        request.url.scheme == "https"
        or (request.headers.get("x-forwarded-proto") or "").lower() == "https"
    )
    resp = RedirectResponse(url=auth_url, status_code=302)
    resp.set_cookie(
        key=OAUTH_STATE_COOKIE_NAME,
        value=create_oauth_state_cookie(state),
        httponly=True,
        samesite="lax",
        secure=is_https,
        max_age=600,
    )
    return resp


@router.get("/auth/google/callback", name="google_auth_callback")
def google_auth_callback(
    request: Request,
    code: str = Query(default=""),
    state: str = Query(default=""),
    error: str = Query(default=""),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    if error:
        resp = RedirectResponse(
            url="/login?" + urlencode({"error": f"Google Sign-In cancelled: {error}"}),
            status_code=303,
        )
        resp.delete_cookie(OAUTH_STATE_COOKIE_NAME)
        return resp

    if not verify_oauth_state_cookie(request.cookies.get(OAUTH_STATE_COOKIE_NAME), state):
        resp = RedirectResponse(
            url="/login?" + urlencode({"error": "Invalid or expired Google sign-in state. Please try again."}),
            status_code=303,
        )
        resp.delete_cookie(OAUTH_STATE_COOKIE_NAME)
        return resp

    try:
        redirect_uri = resolve_google_redirect_uri(request)
        info = exchange_google_code_for_userinfo(code, redirect_uri)
        user = upsert_google_user(
            db,
            google_sub=info.sub,
            email=info.email,
            display_name=info.name,
            avatar_url=info.picture,
            email_verified=info.email_verified,
        )
        db.commit()
    except GoogleOAuthError as exc:
        resp = RedirectResponse(
            url="/login?" + urlencode({"error": str(exc)}),
            status_code=303,
        )
        resp.delete_cookie(OAUTH_STATE_COOKIE_NAME)
        return resp

    is_https = (
        request.url.scheme == "https"
        or (request.headers.get("x-forwarded-proto") or "").lower() == "https"
    )
    has_sites = bool(user.preference and user.preference.selected_websites_json)
    target = "/" if has_sites else "/onboarding/sites"
    resp = RedirectResponse(url=target, status_code=303)
    resp.delete_cookie(OAUTH_STATE_COOKIE_NAME)
    resp.set_cookie(
        key=DISPLAY_NAME_COOKIE_NAME,
        value=create_name_cookie(user.display_name),
        httponly=True,
        samesite="lax",
        secure=is_https,
        max_age=60 * 60 * 24 * 7,
    )
    resp.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=create_session_cookie(user.display_name, user_id=user.id),
        httponly=True,
        samesite="lax",
        secure=is_https,
        max_age=60 * 60 * 24 * 7,
    )
    return resp


@router.get("/onboarding/name", response_class=HTMLResponse)
def onboarding_name_page(request: Request) -> HTMLResponse:
    return templates.TemplateResponse(
        request=request,
        name="onboarding/name.html",
        context={
            "page_title": "Your Name - PNC Tender Portal",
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
                "page_title": "Your Name - PNC Tender Portal",
                "onboarding_step": 1,
                "display_name": "",
                "error": "Please enter your name to continue.",
            },
            status_code=400,
        )
    is_https = (
        request.url.scheme == "https"
        or (request.headers.get("x-forwarded-proto") or "").lower() == "https"
    )
    resp = RedirectResponse(url="/onboarding/sites", status_code=303)
    resp.set_cookie(
        key=DISPLAY_NAME_COOKIE_NAME,
        value=create_name_cookie(cleaned),
        httponly=True,
        samesite="lax",
        secure=is_https,
    )
    resp.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=create_session_cookie(cleaned),
        httponly=True,
        samesite="lax",
        secure=is_https,
        max_age=60 * 60 * 24,
    )
    return resp


@router.get("/logout")
def logout() -> RedirectResponse:
    target = "/login" if is_google_oauth_configured() else "/welcome"
    resp = RedirectResponse(url=target, status_code=303)
    resp.delete_cookie(SESSION_COOKIE_NAME)
    resp.delete_cookie(DISPLAY_NAME_COOKIE_NAME)
    resp.delete_cookie(OAUTH_STATE_COOKIE_NAME)
    return resp


# --- Protected Onboarding Step 2: 25-Website Dropdown ---


@router.get("/onboarding/sites", response_class=HTMLResponse, dependencies=[Depends(require_web_auth)])
def onboarding_sites_page(request: Request, db: Session = Depends(get_db)) -> HTMLResponse:
    current_user = get_current_user(request, db)
    selected_slugs = get_selected_website_slugs(db, user=current_user)
    return templates.TemplateResponse(
        request=request,
        name="onboarding/sites.html",
        context={
            "page_title": "Select Websites - PNC Tender Portal",
            "onboarding_step": 2,
            "websites": WEBSITES_CATALOG,
            "selected_slugs": selected_slugs,
        },
    )


@router.post("/onboarding/sites", dependencies=[Depends(require_web_auth)])
def onboarding_sites_submit(
    request: Request,
    selected_sites: list[str] = Form(default=[]),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    current_user = get_current_user(request, db)
    apply_selected_websites(db, selected_sites, user=current_user)
    return RedirectResponse(url="/", status_code=303)


# --- Protected Dashboard Routes ---


@router.get("/websites", response_class=HTMLResponse, dependencies=[Depends(require_web_auth)])
def websites_page(
    request: Request,
    saved: int = Query(default=0),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    current_user = get_current_user(request, db)
    selected_slugs = get_selected_website_slugs(db, user=current_user)
    return templates.TemplateResponse(
        request=request,
        name="websites.html",
        context={
            "page_title": "Websites - PNC Tender Portal",
            "active_nav": "sites",
            **_nav_user_context(request, current_user),
            "websites": WEBSITES_CATALOG,
            "selected_slugs": selected_slugs,
            "saved": bool(saved),
        },
    )


@router.post("/websites", dependencies=[Depends(require_web_auth)])
def websites_submit(
    request: Request,
    selected_sites: list[str] = Form(default=[]),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    current_user = get_current_user(request, db)
    apply_selected_websites(db, selected_sites, user=current_user)
    return RedirectResponse(url="/", status_code=303)


def _criteria_query_params(criteria: TenderFilterCriteria, per_page: int, *, outcome_override: str | None = None) -> list[tuple[str, str]]:
    params: list[tuple[str, str]] = [("applied", "1")]
    for src_slug in parse_source_filters(criteria.source):
        params.append(("source", src_slug))
    for td in parse_table_dept_filters(criteria.table_dept):
        params.append(("table_dept", td))
    eff_outcome = outcome_override if outcome_override is not None else criteria.outcome
    mapping = [
        ("outcome", eff_outcome if eff_outcome and eff_outcome != "ALL" else ""),
        ("q", criteria.q),
        ("dept", criteria.dept),
        ("include_kw", criteria.include_kw),
        ("exclude_kw", criteria.exclude_kw),
        ("pub_from", criteria.pub_from),
        ("pub_to", criteria.pub_to),
        ("exp_lt", criteria.exp_lt),
        ("closing_days", criteria.closing_days),
        ("table_q", criteria.table_q),
    ]
    for k, v in mapping:
        if v:
            params.append((k, v))
    if criteria.include_expired:
        params.append(("include_expired", "1"))
    params.append(("per_page", str(per_page)))
    return params


@router.get("/", response_class=HTMLResponse, dependencies=[Depends(require_web_auth)])
def tenders_page(
    request: Request,
    source: list[str] = Query(default=[]),
    outcome: str = Query(default="ALL"),
    q: str = Query(default=""),
    dept: str = Query(default=""),
    include_kw: str = Query(default=""),
    exclude_kw: str = Query(default=""),
    pub_from: str = Query(default=""),
    pub_to: str = Query(default=""),
    exp_lt: str = Query(default=""),
    closing_days: str = Query(default=""),
    table_dept: list[str] = Query(default=[]),
    table_q: str = Query(default=""),
    include_expired: bool = Query(default=False),
    applied: bool = Query(default=False),
    reset: bool = Query(default=False),
    page: int = Query(default=1, ge=1),
    per_page: int = Query(default=50),
    db: Session = Depends(get_db),
) -> Response:
    current_user = get_current_user(request, db)
    if reset:
        clear_saved_feed_filters(db, user=current_user)
        return RedirectResponse(url="/", status_code=303)

    now = utc_now()
    if expire_closed_tenders(db, now=now) > 0:
        db.commit()
    selected_websites = get_selected_websites(db, user=current_user)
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
            dept_entries[two_level] = f"{parts[0]} - {parts[1]}"
    department_options = sorted(
        [{"value": val, "label": lbl} for val, lbl in dept_entries.items()],
        key=lambda item: item["label"].lower(),
    )

    if not request.query_params:
        saved_state = get_saved_feed_filters(db, user=current_user)
        if saved_state is not None:
            criteria, saved_per_page = saved_state
            safe_per_page = saved_per_page if saved_per_page in ALLOWED_PER_PAGE else 50
        else:
            criteria = TenderFilterCriteria()
            safe_per_page = 50
    else:
        criteria = TenderFilterCriteria(
            source=join_source_filters(source),
            outcome=outcome,
            q=q,
            dept=dept,
            include_kw=include_kw,
            exclude_kw=exclude_kw,
            pub_from=pub_from,
            pub_to=pub_to,
            exp_lt=exp_lt,
            closing_days=closing_days,
            include_expired=include_expired,
            table_dept=join_table_dept_filters(table_dept),
            table_q=table_q,
        )
        safe_per_page = per_page if per_page in ALLOWED_PER_PAGE else 50
        if applied:
            save_saved_feed_filters(db, criteria, safe_per_page, user=current_user)

    counts = count_filtered_outcomes(db, selected_websites, criteria, now=now)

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
    explicit_params = _criteria_query_params(criteria, safe_per_page) if not request.query_params else None
    pagination = _build_pagination_context(
        request,
        page=safe_page,
        per_page=safe_per_page,
        total_count=total_count,
        shown_count=len(rows),
        explicit_params=explicit_params,
    )

    overview_valid_url = f"/?{urlencode(_criteria_query_params(criteria, safe_per_page, outcome_override='VALID'))}"
    overview_expired_url = f"/?{urlencode(_criteria_query_params(criteria, safe_per_page, outcome_override='EXPIRED'))}"
    overview_all_url = f"/?{urlencode(_criteria_query_params(criteria, safe_per_page, outcome_override='ALL'))}"

    current_url = str(request.url.path)
    if request.url.query:
        current_url = f"{current_url}?{request.url.query}"

    return templates.TemplateResponse(
        request=request,
        name="tenders.html",
        context={
            "page_title": "Tenders Feed - PNC Tender Portal",
            "active_nav": "tenders",
            **_nav_user_context(request, current_user),
            **_filter_context(criteria, selected_websites, expiry_error),
            "table_dept": criteria.table_dept,
            "table_depts": parse_table_dept_filters(criteria.table_dept),
            "table_q": criteria.table_q,
            "department_options": department_options,
            "counts": counts,
            "rows": rows,
            "pagination": pagination,
            "per_page": safe_per_page,
            "current_url": current_url,
            "overview_valid_url": overview_valid_url,
            "overview_expired_url": overview_expired_url,
            "overview_all_url": overview_all_url,
        },
    )


def _validate_expiry_inputs(exp_lt: str, closing_days: str) -> str:
    has_exp_lt = parse_ist_date(exp_lt, end_of_day=False) is not None
    closing_days_val = parse_optional_int(closing_days)
    has_closing_days = closing_days_val is not None and closing_days_val >= 0
    if has_exp_lt and has_closing_days:
        return "Choose either Expiry Before (<) date or Closing Within (X Days) - both cannot be filled together."
    return ""


@router.get("/alerts", response_class=HTMLResponse, dependencies=[Depends(require_web_auth)])
def alerts_page(
    request: Request,
    saved: int = Query(default=0),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    current_user = get_current_user(request, db)
    all_websites = list(WEBSITES_CATALOG)
    cfg = get_alert_config(db, user=current_user)
    expiry_error = _validate_expiry_inputs(cfg.filters.exp_lt, cfg.filters.closing_days)

    status_msg = ""
    alert_error = ""
    fallback_email = current_user.email if current_user is not None else settings.email_recipients
    active_recipients = cfg.recipients or fallback_email
    if saved:
        if cfg.enabled and active_recipients:
            selected_sources = parse_source_filters(cfg.filters.source)
            if not selected_sources or len(selected_sources) >= len(all_websites):
                scope_phrase = f"across all {len(all_websites)} portals"
            else:
                labels: list[str] = []
                for slug in selected_sources:
                    entry = get_website_by_slug(slug)
                    labels.append((entry.badge_label or entry.name) if entry is not None else slug)
                if len(labels) == 1:
                    scope_phrase = f"from {labels[0]}"
                elif len(labels) <= 3:
                    scope_phrase = f"from {', '.join(labels[:-1])} and {labels[-1]}"
                else:
                    scope_phrase = (
                        f"across {len(labels)} selected portals "
                        f"({', '.join(labels[:3])}, +{len(labels) - 3} more)"
                    )
            status_msg = (
                f"Alert filters saved for {active_recipients}. "
                f"New matching tenders {scope_phrase} will be emailed within 5 minutes of discovery."
            )
        else:
            status_msg = "Alert filters saved."
    elif cfg.enabled and not parse_recipients(active_recipients):
        alert_error = (
            "No recipient email is configured on Set Alert and no EMAIL_RECIPIENTS fallback exists in .env. "
            "Please add at least one recipient email below to receive alerts."
        )

    return templates.TemplateResponse(
        request=request,
        name="alerts.html",
        context={
            "page_title": "Set Email Alert - PNC Tender Portal",
            "active_nav": "alerts",
            **_nav_user_context(request, current_user),
            "recipients": active_recipients,
            "alerts_enabled": cfg.enabled,
            **_filter_context(cfg.filters, all_websites, expiry_error, all_websites_label="All 25 Portals"),
            "status_msg": status_msg,
            "alert_error": alert_error,
        },
    )


@router.post("/alerts", response_class=HTMLResponse, dependencies=[Depends(require_web_auth)])
def alerts_submit(
    request: Request,
    recipients: str = Form(default=""),
    alerts_enabled: bool = Form(default=False),
    source: list[str] = Form(default=[]),
    outcome: str = Form(default="ALL"),
    q: str = Form(default=""),
    dept: str = Form(default=""),
    include_kw: str = Form(default=""),
    exclude_kw: str = Form(default=""),
    pub_from: str = Form(default=""),
    pub_to: str = Form(default=""),
    exp_lt: str = Form(default=""),
    closing_days: str = Form(default=""),
    include_expired: bool = Form(default=False),
    db: Session = Depends(get_db),
) -> Response:
    current_user = get_current_user(request, db)
    all_websites = list(WEBSITES_CATALOG)
    criteria = TenderFilterCriteria(
        source=join_source_filters(source),
        outcome=outcome,
        q=q,
        dept=dept,
        include_kw=include_kw,
        exclude_kw=exclude_kw,
        pub_from=pub_from,
        pub_to=pub_to,
        exp_lt=exp_lt,
        closing_days=closing_days,
        include_expired=include_expired,
    )
    expiry_error = _validate_expiry_inputs(exp_lt, closing_days)

    if expiry_error:
        return templates.TemplateResponse(
            request=request,
            name="alerts.html",
            context={
                "page_title": "Set Email Alert - PNC Tender Portal",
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
    fallback_env_ok = current_user is None and bool(parse_recipients(settings.email_recipients))
    if not recipient_error and alerts_enabled and not parsed_recipients and not fallback_env_ok:
        if current_user is None:
            recipient_error = (
                "No EMAIL_RECIPIENTS fallback exists in .env. Please enter at least one recipient email "
                "address above (or uncheck automatic email alerts) before saving."
            )
        else:
            recipient_error = (
                "Please enter at least one recipient email address above (or uncheck automatic email alerts) before saving."
            )
    if recipient_error:
        return templates.TemplateResponse(
            request=request,
            name="alerts.html",
            context={
                "page_title": "Set Email Alert - PNC Tender Portal",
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
    save_alert_config(db, cfg, user=current_user)
    return RedirectResponse(url="/alerts?saved=1", status_code=303)


@router.get("/alerts/unsubscribe", response_class=HTMLResponse)
def unsubscribe_alerts(
    request: Request,
    token: str = Query(default=""),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    cleaned_token = token.strip()
    pref = (
        db.scalar(select(UserPreference).where(UserPreference.unsubscribe_token == cleaned_token))
        if cleaned_token
        else None
    )
    if pref is None:
        return templates.TemplateResponse(
            request=request,
            name="onboarding/unsubscribed.html",
            context={
                "page_title": "Unsubscribe - PNC Tender Portal",
                "auth_pill": "Alerts",
                "unsubscribed": False,
                "user_email": "",
            },
            status_code=404,
        )
    pref.alerts_enabled = False
    pref.updated_at = utc_now()
    db.commit()
    user_email = pref.user.email if pref.user is not None else pref.alert_recipients
    return templates.TemplateResponse(
        request=request,
        name="onboarding/unsubscribed.html",
        context={
            "page_title": "Alerts Paused - PNC Tender Portal",
            "auth_pill": "Alerts Paused",
            "unsubscribed": True,
            "user_email": user_email,
        },
    )


@router.post("/tenders/{tender_id}/feedback", dependencies=[Depends(require_web_auth)])
def submit_feedback(
    request: Request,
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
    current_user = get_current_user(request, db)
    db.add(
        TenderFeedback(
            user_id=current_user.id if current_user is not None else None,
            tender_id=tender.id,
            verdict=verdict,
        )
    )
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
                build_website_sql_filter(all_websites),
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

    current_user = get_current_user(request, db)
    return templates.TemplateResponse(
        request=request,
        name="notifications.html",
        context={
            "page_title": "Notification Center - PNC Tender Portal",
            "active_nav": "notifications",
            **_nav_user_context(request, current_user),
            "selected_hours": safe_hours,
            "hours_options": ALLOWED_NOTIFICATION_HOURS,
            "rows": rows,
        },
    )


@router.get("/sources", response_class=HTMLResponse, dependencies=[Depends(require_web_auth)])
def sources_page(request: Request, db: Session = Depends(get_db)) -> HTMLResponse:
    sources_raw = db.scalars(select(Source).order_by(Source.id.asc())).all()
    by_code = {s.code: s for s in sources_raw}

    sources_ctx = []
    for site in WEBSITES_CATALOG:
        linked = [by_code[c] for c in site.source_codes if c in by_code]
        if not linked:
            sources_ctx.append(
                {
                    "sno": site.sno,
                    "code": site.slug,
                    "name": site.name,
                    "connector_label": site.coverage_note,
                    "base_url": site.url,
                    "poll_interval_mins": "-",
                    "org_count": 0,
                    "enabled": False,
                    "manual_only": True,
                    "consecutive_failures": 0,
                    "last_success_ist": "-",
                    "last_error": site.coverage_note,
                }
            )
            continue

        latest_success = max(
            (s.last_success_at for s in linked if s.last_success_at is not None),
            default=None,
        )
        errors = [f"{s.code}: {s.last_error}" for s in linked if s.last_error]
        sources_ctx.append(
            {
                "sno": site.sno,
                "code": ", ".join(s.code for s in linked),
                "name": site.name,
                "connector_label": ", ".join(f"{s.name} ({s.code})" for s in linked),
                "base_url": site.url,
                "poll_interval_mins": f"{min(s.poll_interval_mins for s in linked)} min",
                "org_count": sum(len(s.target_organisations or []) for s in linked),
                "enabled": any(s.enabled for s in linked),
                "manual_only": False,
                "consecutive_failures": max(s.consecutive_failures for s in linked),
                "last_success_ist": _fmt_ist(latest_success),
                "last_error": " | ".join(errors) if errors else None,
            }
        )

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

    current_user = get_current_user(request, db)
    return templates.TemplateResponse(
        request=request,
        name="sources.html",
        context={
            "page_title": "Sources Health - PNC Tender Portal",
            "active_nav": "sources",
            **_nav_user_context(request, current_user),
            "sources": sources_ctx,
            "runs": runs_ctx,
        },
    )


_ALERT_TYPE_LABELS = {
    "NEW_VALID": "New Tender",
    "UPDATED": "Tender Update",
    "DEADLINE_REMINDER": "Deadline Reminder",
    "INSTANT_NEW": "New Tender",
    "INSTANT_UPDATED": "Updated Tender",
    "DAILY_DIGEST": "Daily Digest",
    "REMINDER_7D": "7-Day Reminder",
    "REMINDER_3D": "3-Day Reminder",
    "REMINDER_1D": "1-Day Reminder",
    "SOURCE_ERROR": "Source Error",
}


@router.get("/emails", response_class=HTMLResponse, dependencies=[Depends(require_web_auth)])
def emails_sent_page(
    request: Request,
    status: str = Query(default="ALL"),
    alert_type: str = Query(default="ALL"),
    q: str = Query(default=""),
    page: int = Query(default=1, ge=1),
    per_page: int = Query(default=50),
    db: Session = Depends(get_db),
) -> HTMLResponse:
    current_user = get_current_user(request, db)
    all_websites = list(WEBSITES_CATALOG)
    status_norm = status.strip().upper() or "ALL"
    type_norm = alert_type.strip().upper() or "ALL"
    search_q = q.strip()
    scope_user_filter = (
        NotificationLog.user_id == current_user.id
        if current_user is not None and current_user.role != "ADMIN"
        else None
    )

    status_stmt = select(NotificationLog.status, func.count(NotificationLog.id))
    if scope_user_filter is not None:
        status_stmt = status_stmt.where(scope_user_filter)
    status_rows = db.execute(status_stmt.group_by(NotificationLog.status)).all()
    summary_counts = {"SENT": 0, "FAILED": 0, "PENDING": 0, "TOTAL": 0}
    for st, cnt in status_rows:
        key = (st or "").upper()
        if key in summary_counts:
            summary_counts[key] += cnt
        summary_counts["TOTAL"] += cnt

    types_stmt = select(NotificationLog.alert_type)
    if scope_user_filter is not None:
        types_stmt = types_stmt.where(scope_user_filter)
    distinct_types = db.scalars(
        types_stmt.distinct().order_by(NotificationLog.alert_type.asc())
    ).all()
    alert_type_options = [
        {"value": t, "label": _ALERT_TYPE_LABELS.get(t, t.replace("_", " ").title())}
        for t in distinct_types
        if t
    ]

    stmt = (
        select(NotificationLog, Tender, Source.code)
        .outerjoin(Tender, NotificationLog.tender_id == Tender.id)
        .outerjoin(Source, Tender.source_id == Source.id)
    )
    if scope_user_filter is not None:
        stmt = stmt.where(scope_user_filter)
    if status_norm != "ALL":
        stmt = stmt.where(NotificationLog.status == status_norm)
    if type_norm != "ALL":
        stmt = stmt.where(NotificationLog.alert_type == type_norm)
    if search_q:
        like_pat = f"%{search_q}%"
        stmt = stmt.where(
            or_(
                NotificationLog.recipient.ilike(like_pat),
                Tender.title.ilike(like_pat),
                Tender.original_tender_id.ilike(like_pat),
                Tender.authority.ilike(like_pat),
                NotificationLog.error_message.ilike(like_pat),
            )
        )

    total_count = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    safe_per_page = per_page if per_page in ALLOWED_PER_PAGE else 50
    total_pages = max(1, ceil(total_count / safe_per_page)) if total_count > 0 else 1
    safe_page = min(max(1, page), total_pages)
    offset = (safe_page - 1) * safe_per_page

    ordered_stmt = stmt.order_by(
        func.coalesce(NotificationLog.sent_at, NotificationLog.created_at).desc(),
        NotificationLog.id.desc(),
    )
    records = list(db.execute(ordered_stmt.offset(offset).limit(safe_per_page)).all())

    rows: list[dict] = []
    for log, tender, src_code in records:
        portal_label = ""
        if tender is not None and src_code:
            matched_site = resolve_display_website(all_websites, src_code, tender.authority)
            portal_label = matched_site.badge_label if matched_site and matched_site.badge_label else src_code
        type_label = _ALERT_TYPE_LABELS.get(
            log.alert_type,
            log.alert_type.replace("_", " ").title(),
        )
        rows.append(
            {
                "id": log.id,
                "time_ist": _fmt_ist(log.sent_at or log.created_at),
                "status": log.status,
                "channel": log.channel or "EMAIL",
                "alert_type": log.alert_type,
                "alert_type_label": type_label,
                "recipient": log.recipient,
                "portal_label": portal_label,
                "authority": tender.authority if tender is not None else None,
                "tender_title": tender.title if tender is not None else None,
                "official_url": sanitize_http_url(tender.official_url, fallback="#") if tender is not None else "",
                "original_tender_id": tender.original_tender_id if tender is not None else None,
                "fallback_summary": (
                    f"{type_label} ({log.idempotency_key})" if tender is None else ""
                ),
                "error_message": log.error_message,
            }
        )

    pagination = _build_pagination_context(
        request,
        page=safe_page,
        per_page=safe_per_page,
        total_count=total_count,
        shown_count=len(rows),
    )

    alert_cfg = get_alert_config(db, user=current_user)
    fallback_email = current_user.email if current_user is not None else settings.email_recipients
    has_configured_recipients = bool(parse_recipients(alert_cfg.recipients or fallback_email))
    recipient_error = ""
    if alert_cfg.enabled and not has_configured_recipients:
        recipient_error = (
            "No recipient email is configured on Set Alert. "
            "New tender alert emails cannot be delivered until you save at least one recipient."
        )

    return templates.TemplateResponse(
        request=request,
        name="emails.html",
        context={
            "page_title": "Emails Sent - PNC Tender Portal",
            "active_nav": "emails",
            **_nav_user_context(request, current_user),
            "summary_counts": summary_counts,
            "selected_status": status_norm,
            "selected_alert_type": type_norm,
            "alert_type_options": alert_type_options,
            "search_q": search_q,
            "per_page": safe_per_page,
            "rows": rows,
            "pagination": pagination,
            "recipient_error": recipient_error,
        },
    )
