from dataclasses import dataclass
from datetime import datetime
from html import escape
from zoneinfo import ZoneInfo

from app.db.models import Source, Tender
from app.ingestion.normalize import ensure_utc

IST = ZoneInfo("Asia/Kolkata")


@dataclass(slots=True)
class RenderedEmail:
    subject: str
    text_body: str
    html_body: str


def _fmt_ist(dt: datetime | None, fallback: str | None = None) -> str:
    utc_dt = ensure_utc(dt)
    if utc_dt is not None:
        return utc_dt.astimezone(IST).strftime("%d %b %Y, %I:%M %p IST")
    return fallback or "Unknown"


def render_instant_alert(
    tender: Tender,
    source_name: str,
    *,
    is_updated: bool = False,
    changed_fields: list[str] | None = None,
) -> RenderedEmail:
    """Render subject, plain-text, and HTML bodies for a HIGH_MATCH or UPDATED tender."""
    reasons = tender.match_reasons if isinstance(tender.match_reasons, dict) else {}
    days_left = reasons.get("days_left")
    urgent = bool(reasons.get("urgent"))
    why = reasons.get("summary") or "Matched configured Smart Checks"

    authority = tender.authority or "Unknown Authority"
    short_auth = authority.split("||")[0].strip()
    short_title = tender.title if len(tender.title) <= 85 else tender.title[:82] + "..."
    closing_str = _fmt_ist(tender.closing_date, tender.raw_closing_date)
    publish_str = _fmt_ist(tender.publish_date, tender.raw_publish_date)

    if is_updated:
        tag = "[UPDATED DEADLINE]" if "closing_date" in (changed_fields or []) else "[UPDATED TENDER]"
    elif urgent:
        tag = "[URGENT TENDER]"
    else:
        tag = "[NEW TENDER]"

    subject = f"{tag} {short_auth} — {short_title} (Closes: {closing_str})"
    days_note = f" ({days_left} days left)" if days_left is not None else ""

    deadline_line = f"{closing_str}{days_note}"
    if is_updated and tender.previous_closing_date is not None:
        prev_str = _fmt_ist(tender.previous_closing_date)
        deadline_line = f"{closing_str}{days_note} (previously: {prev_str})"

    text_lines = [
        f"{tag} {short_auth}",
        "",
        f"Title:        {tender.title}",
        f"Authority:    {authority}",
        f"Portal:       {source_name}",
        f"Tender ID:    {tender.original_tender_id}",
        f"Ref No:       {tender.reference_no or 'N/A'}",
        f"Published:    {publish_str}",
        f"Closing Date: {deadline_line}",
        f"Why matched:  {why}",
        f"Official URL: {tender.official_url}",
    ]
    text_body = "\n".join(text_lines)

    badge_color = "#b45309" if is_updated else ("#b91c1c" if urgent else "#1d4ed8")
    html_body = f"""<!doctype html>
<html>
<body style="font-family:Segoe UI,Arial,sans-serif;color:#1f2937;line-height:1.5;max-width:680px;margin:0 auto;padding:16px;">
  <div style="border:1px solid #e5e7eb;border-radius:8px;overflow:hidden;">
    <div style="background:{badge_color};color:#ffffff;padding:12px 18px;font-weight:600;font-size:15px;">
      {escape(tag)} {escape(short_auth)}
    </div>
    <div style="padding:18px;">
      <h2 style="margin:0 0 12px 0;font-size:17px;color:#111827;">{escape(tender.title)}</h2>
      <table style="width:100%;border-collapse:collapse;font-size:14px;">
        <tr><td style="padding:6px 0;color:#6b7280;width:140px;">Authority</td><td style="padding:6px 0;">{escape(authority)}</td></tr>
        <tr><td style="padding:6px 0;color:#6b7280;">Portal</td><td style="padding:6px 0;">{escape(source_name)}</td></tr>
        <tr><td style="padding:6px 0;color:#6b7280;">Tender ID</td><td style="padding:6px 0;"><code>{escape(tender.original_tender_id)}</code></td></tr>
        <tr><td style="padding:6px 0;color:#6b7280;">Reference No</td><td style="padding:6px 0;">{escape(tender.reference_no or 'N/A')}</td></tr>
        <tr><td style="padding:6px 0;color:#6b7280;">Published</td><td style="padding:6px 0;">{escape(publish_str)}</td></tr>
        <tr><td style="padding:6px 0;color:#6b7280;">Closing Date</td><td style="padding:6px 0;font-weight:600;color:#111827;">{escape(deadline_line)}</td></tr>
        <tr><td style="padding:6px 0;color:#6b7280;">Why It Matched</td><td style="padding:6px 0;">{escape(why)}</td></tr>
      </table>
      <div style="margin-top:18px;">
        <a href="{escape(tender.official_url, quote=True)}" style="display:inline-block;background:#1d4ed8;color:#ffffff;text-decoration:none;padding:10px 16px;border-radius:6px;font-weight:600;font-size:14px;">
          Open Official Portal Page &rarr;
        </a>
      </div>
    </div>
  </div>
</body>
</html>"""
    return RenderedEmail(subject=subject, text_body=text_body, html_body=html_body)


def render_deadline_reminder(
    tender: Tender,
    source_name: str,
    days_left: int,
) -> RenderedEmail:
    """Render a 7/3/1-day deadline reminder email for a shortlisted or high-match tender."""
    authority = tender.authority or "Unknown Authority"
    short_auth = authority.split("||")[0].strip()
    short_title = tender.title if len(tender.title) <= 85 else tender.title[:82] + "..."
    closing_str = _fmt_ist(tender.closing_date, tender.raw_closing_date)
    day_word = "day" if days_left == 1 else "days"
    subject = (
        f"[DEADLINE REMINDER - {days_left} {day_word.upper()}] "
        f"{short_auth} — {short_title} (Closes: {closing_str})"
    )

    text_body = "\n".join(
        [
            f"Deadline Reminder: {days_left} {day_word} remaining",
            "",
            f"Title:        {tender.title}",
            f"Authority:    {authority}",
            f"Portal:       {source_name}",
            f"Tender ID:    {tender.original_tender_id}",
            f"Closing Date: {closing_str}",
            f"Official URL: {tender.official_url}",
        ]
    )

    banner_bg = "#b91c1c" if days_left <= 1 else ("#b45309" if days_left <= 3 else "#1d4ed8")
    html_body = f"""<!doctype html>
<html>
<body style="font-family:Segoe UI,Arial,sans-serif;color:#1f2937;max-width:680px;margin:0 auto;padding:16px;">
  <div style="border:1px solid #e5e7eb;border-radius:8px;overflow:hidden;">
    <div style="background:{banner_bg};color:#ffffff;padding:12px 18px;font-weight:600;font-size:15px;">
      [DEADLINE REMINDER] {days_left} {escape(day_word)} left &mdash; {escape(short_auth)}
    </div>
    <div style="padding:18px;">
      <h2 style="margin:0 0 12px 0;font-size:17px;color:#111827;">{escape(tender.title)}</h2>
      <table style="width:100%;border-collapse:collapse;font-size:14px;">
        <tr><td style="padding:6px 0;color:#6b7280;width:140px;">Authority</td><td>{escape(authority)}</td></tr>
        <tr><td style="padding:6px 0;color:#6b7280;">Portal</td><td>{escape(source_name)}</td></tr>
        <tr><td style="padding:6px 0;color:#6b7280;">Tender ID</td><td><code>{escape(tender.original_tender_id)}</code></td></tr>
        <tr><td style="padding:6px 0;color:#6b7280;">Closing Date</td><td style="font-weight:600;">{escape(closing_str)}</td></tr>
      </table>
      <div style="margin-top:18px;">
        <a href="{escape(tender.official_url, quote=True)}" style="display:inline-block;background:{banner_bg};color:#ffffff;text-decoration:none;padding:10px 16px;border-radius:6px;font-weight:600;font-size:14px;">
          Open Official Portal Page &rarr;
        </a>
      </div>
    </div>
  </div>
</body>
</html>"""
    return RenderedEmail(subject=subject, text_body=text_body, html_body=html_body)


def render_daily_digest(
    digest_date_label: str,
    possible_matches: list[tuple[Tender, str]],
    upcoming_deadlines: list[tuple[Tender, str]],
) -> RenderedEmail:
    """Render daily summary email for POSSIBLE_MATCH tenders and upcoming HIGH_MATCH deadlines."""
    subject = (
        f"[DAILY TENDER DIGEST] {digest_date_label} — "
        f"{len(possible_matches)} Possible, {len(upcoming_deadlines)} Upcoming Deadlines"
    )

    text_parts = [f"Daily Tender Digest ({digest_date_label})", ""]
    text_parts.append(f"== Possible Matches ({len(possible_matches)}) ==")
    if not possible_matches:
        text_parts.append("None in the last 24 hours.")
    for t, src in possible_matches:
        text_parts.append(
            f"- [{src}] {t.authority or 'Unknown'} | {t.title} | "
            f"Closes: {_fmt_ist(t.closing_date, t.raw_closing_date)} | {t.official_url}"
        )

    text_parts.append("")
    text_parts.append(f"== Upcoming High-Match Deadlines <= 7 days ({len(upcoming_deadlines)}) ==")
    if not upcoming_deadlines:
        text_parts.append("None closing in the next 7 days.")
    for t, src in upcoming_deadlines:
        text_parts.append(
            f"- [{src}] {t.title} | Closes: {_fmt_ist(t.closing_date, t.raw_closing_date)} | {t.official_url}"
        )

    def _rows_html(entries: list[tuple[Tender, str]], empty_msg: str) -> str:
        if not entries:
            return f"<p style='color:#6b7280;font-size:14px;'>{escape(empty_msg)}</p>"
        rows = []
        for t, src in entries:
            rows.append(
                f"<tr>"
                f"<td style='padding:8px;border-bottom:1px solid #e5e7eb;'>{escape(src)}</td>"
                f"<td style='padding:8px;border-bottom:1px solid #e5e7eb;'>{escape(t.authority or 'Unknown')}</td>"
                f"<td style='padding:8px;border-bottom:1px solid #e5e7eb;'><a href='{escape(t.official_url, quote=True)}'>{escape(t.title)}</a></td>"
                f"<td style='padding:8px;border-bottom:1px solid #e5e7eb;white-space:nowrap;'>{escape(_fmt_ist(t.closing_date, t.raw_closing_date))}</td>"
                f"</tr>"
            )
        return (
            "<table style='width:100%;border-collapse:collapse;font-size:13px;'>"
            "<thead><tr style='background:#f3f4f6;text-align:left;'>"
            "<th style='padding:8px;'>Portal</th><th style='padding:8px;'>Authority</th>"
            "<th style='padding:8px;'>Tender</th><th style='padding:8px;'>Closing</th>"
            "</tr></thead><tbody>"
            + "".join(rows)
            + "</tbody></table>"
        )

    html_body = f"""<!doctype html>
<html>
<body style="font-family:Segoe UI,Arial,sans-serif;color:#1f2937;max-width:820px;margin:0 auto;padding:16px;">
  <h2 style="margin-bottom:4px;">Daily Tender Digest &mdash; {escape(digest_date_label)}</h2>
  <h3 style="margin-top:18px;">Possible Matches ({len(possible_matches)})</h3>
  {_rows_html(possible_matches, "No new possible matches in the last 24 hours.")}
  <h3 style="margin-top:22px;">Upcoming High-Match Deadlines (&le; 7 days) ({len(upcoming_deadlines)})</h3>
  {_rows_html(upcoming_deadlines, "No high-match tenders closing within 7 days.")}
</body>
</html>"""

    return RenderedEmail(subject=subject, text_body="\n".join(text_parts), html_body=html_body)


def render_source_error(source: Source, error_message: str) -> RenderedEmail:
    """Render an operational admin alert when a portal connector fails repeatedly."""
    last_ok = _fmt_ist(source.last_success_at, "Never")
    subject = (
        f"[SOURCE ERROR] {source.name} ({source.code}) — "
        f"{source.consecutive_failures} consecutive failures"
    )
    text_body = "\n".join(
        [
            f"Portal monitor failure alert: {source.name} ({source.code})",
            "",
            f"Portal URL:           {source.base_url}",
            f"Consecutive Failures: {source.consecutive_failures}",
            f"Last Success:         {last_ok}",
            f"Error:                {error_message}",
        ]
    )
    html_body = f"""<!doctype html>
<html>
<body style="font-family:Segoe UI,Arial,sans-serif;color:#1f2937;max-width:680px;margin:0 auto;padding:16px;">
  <div style="border:1px solid #fecaca;border-radius:8px;overflow:hidden;">
    <div style="background:#991b1b;color:#ffffff;padding:12px 18px;font-weight:600;font-size:15px;">
      [SOURCE ERROR] {escape(source.name)} ({escape(source.code)})
    </div>
    <div style="padding:18px;font-size:14px;">
      <p style="margin-top:0;">A portal connector has failed <strong>{source.consecutive_failures}</strong> consecutive runs.</p>
      <table style="width:100%;border-collapse:collapse;">
        <tr><td style="padding:6px 0;color:#6b7280;width:160px;">Portal URL</td><td>{escape(source.base_url)}</td></tr>
        <tr><td style="padding:6px 0;color:#6b7280;">Last Success</td><td>{escape(last_ok)}</td></tr>
        <tr><td style="padding:6px 0;color:#6b7280;vertical-align:top;">Latest Error</td><td><code>{escape(error_message)}</code></td></tr>
      </table>
    </div>
  </div>
</body>
</html>"""
    return RenderedEmail(subject=subject, text_body=text_body, html_body=html_body)


def render_deadline_reminder(
    tender: Tender,
    source_name: str,
    days_left: int,
) -> RenderedEmail:
    """Render a 7/3/1-day deadline reminder email for a shortlisted or high-match tender."""
    authority = tender.authority or "Unknown Authority"
    short_auth = authority.split("||")[0].strip()
    short_title = tender.title if len(tender.title) <= 85 else tender.title[:82] + "..."
    closing_str = _fmt_ist(tender.closing_date, tender.raw_closing_date)
    day_word = "day" if days_left == 1 else "days"
    subject = (
        f"[DEADLINE REMINDER - {days_left} {day_word.upper()}] "
        f"{short_auth} — {short_title} (Closes: {closing_str})"
    )

    text_body = "\n".join(
        [
            f"Deadline Reminder: {days_left} {day_word} remaining",
            "",
            f"Title:        {tender.title}",
            f"Authority:    {authority}",
            f"Portal:       {source_name}",
            f"Tender ID:    {tender.original_tender_id}",
            f"Closing Date: {closing_str}",
            f"Official URL: {tender.official_url}",
        ]
    )

    banner_bg = "#b91c1c" if days_left <= 1 else ("#b45309" if days_left <= 3 else "#1d4ed8")
    html_body = f"""<!doctype html>
<html>
<body style="font-family:Segoe UI,Arial,sans-serif;color:#1f2937;max-width:680px;margin:0 auto;padding:16px;">
  <div style="border:1px solid #e5e7eb;border-radius:8px;overflow:hidden;">
    <div style="background:{banner_bg};color:#ffffff;padding:12px 18px;font-weight:600;font-size:15px;">
      [DEADLINE REMINDER] {days_left} {escape(day_word)} left &mdash; {escape(short_auth)}
    </div>
    <div style="padding:18px;">
      <h2 style="margin:0 0 12px 0;font-size:17px;color:#111827;">{escape(tender.title)}</h2>
      <table style="width:100%;border-collapse:collapse;font-size:14px;">
        <tr><td style="padding:6px 0;color:#6b7280;width:140px;">Authority</td><td>{escape(authority)}</td></tr>
        <tr><td style="padding:6px 0;color:#6b7280;">Portal</td><td>{escape(source_name)}</td></tr>
        <tr><td style="padding:6px 0;color:#6b7280;">Tender ID</td><td><code>{escape(tender.original_tender_id)}</code></td></tr>
        <tr><td style="padding:6px 0;color:#6b7280;">Closing Date</td><td style="font-weight:600;">{escape(closing_str)}</td></tr>
      </table>
      <div style="margin-top:18px;">
        <a href="{escape(tender.official_url, quote=True)}" style="display:inline-block;background:{banner_bg};color:#ffffff;text-decoration:none;padding:10px 16px;border-radius:6px;font-weight:600;font-size:14px;">
          Open Official Portal Page &rarr;
        </a>
      </div>
    </div>
  </div>
</body>
</html>"""
    return RenderedEmail(subject=subject, text_body=text_body, html_body=html_body)


def render_filtered_alert_email(
    date_label: str,
    tenders: list[tuple[Tender, str]],
) -> RenderedEmail:
    """Render an email summarizing tenders matching the configured Set Alert filters."""
    subject = f"[PNC TENDER ALERT] {date_label} — {len(tenders)} matching tender(s)"

    text_lines = [f"PNC Tender Portal — Custom Alert Summary ({date_label})", ""]
    if not tenders:
        text_lines.append("No open tenders matched the configured alert filters.")
    for t, portal_name in tenders:
        closing_str = _fmt_ist(t.closing_date, t.raw_closing_date)
        text_lines.append(
            f"- [{portal_name}] {t.original_tender_id} | {t.authority or 'Unknown'} | "
            f"{t.title} | Closes: {closing_str} | {t.official_url}"
        )

    rows_html = []
    for t, portal_name in tenders:
        closing_str = _fmt_ist(t.closing_date, t.raw_closing_date)
        amt_str = f"₹{int(t.estimated_value):,}" if t.estimated_value is not None and t.estimated_value.is_integer() else (f"₹{t.estimated_value:,.2f}" if t.estimated_value is not None else "-")
        rows_html.append(
            f"<tr>"
            f"<td style='padding:8px;border-bottom:1px solid #e5e7eb;'>{escape(portal_name)}</td>"
            f"<td style='padding:8px;border-bottom:1px solid #e5e7eb;'>{escape(t.authority or 'Unknown')}</td>"
            f"<td style='padding:8px;border-bottom:1px solid #e5e7eb;'><a href='{escape(t.official_url, quote=True)}'>{escape(t.title)}</a></td>"
            f"<td style='padding:8px;border-bottom:1px solid #e5e7eb;white-space:nowrap;'>{escape(closing_str)}</td>"
            f"<td style='padding:8px;border-bottom:1px solid #e5e7eb;white-space:nowrap;'>{escape(amt_str)}</td>"
            f"<td style='padding:8px;border-bottom:1px solid #e5e7eb;white-space:nowrap;'>{escape(t.original_tender_id)}</td>"
            f"</tr>"
        )

    table_html = (
        "<table style='width:100%;border-collapse:collapse;font-size:13px;'>"
        "<thead><tr style='background:#f3f4f6;text-align:left;'>"
        "<th style='padding:8px;'>Portal</th><th style='padding:8px;'>Authority</th>"
        "<th style='padding:8px;'>Tender</th><th style='padding:8px;'>Closing</th>"
        "<th style='padding:8px;'>Amount</th><th style='padding:8px;'>Tender ID</th>"
        "</tr></thead><tbody>"
        + "".join(rows_html)
        + "</tbody></table>"
        if rows_html
        else "<p style='color:#6b7280;font-size:14px;'>No open tenders matched the configured alert filters.</p>"
    )

    html_body = f"""<!doctype html>
<html>
<body style="font-family:Segoe UI,Arial,sans-serif;color:#1f2937;max-width:860px;margin:0 auto;padding:16px;">
  <div style="background:#15549A;color:#ffffff;padding:14px 18px;border-radius:8px 8px 0 0;font-weight:600;font-size:16px;">
    PNC Tender Portal &mdash; Alert Matches ({len(tenders)}) &mdash; {escape(date_label)}
  </div>
  <div style="border:1px solid #e5e7eb;border-top:none;border-radius:0 0 8px 8px;padding:16px;">
    {table_html}
  </div>
</body>
</html>"""

    return RenderedEmail(subject=subject, text_body="\n".join(text_lines), html_body=html_body)
