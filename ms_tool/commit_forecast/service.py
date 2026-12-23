"""Application service for Commit vs Forecast: cache, settings, export, email."""
from __future__ import annotations

import io
import os
import re
from datetime import datetime
from threading import Lock
from typing import Optional
from urllib.parse import quote

from jinja2 import Environment, FileSystemLoader, select_autoescape
from sqlalchemy.orm import Session

from ms_tool.i18n import translator
from ms_tool.models import CommitForecastEmailLog, CommitForecastSetting

from . import sheets
from .engine import AlertRow, RuleConfig, evaluate, format_week, summarize

CACHE_TTL_SECONDS = int(os.getenv("CF_CACHE_TTL", "600"))
SUMMARY_ROLE = "ALL"
SUMMARY_NAME = "TỔNG HỢP"
MAX_INLINE_ROWS = 50  # rows shown in the TỔNG HỢP email body; the attachment has all of them
_cache_lock = Lock()
_cache: dict = {"source": None, "loaded_at": 0.0, "error": None}

_email_env = Environment(
    loader=FileSystemLoader("templates"),
    autoescape=select_autoescape(["html"]),
)


# --------------------------------------------------------------------------- source cache
def get_source(force: bool = False, allow_stale: bool = True) -> sheets.SourceData:
    """Return cached sheet data; reload from Google Sheets when stale or forced.

    When the reload fails the previous snapshot is served, unless ``allow_stale`` is False.
    """
    now = datetime.now().timestamp()
    with _cache_lock:
        fresh = _cache["source"] is not None and now - _cache["loaded_at"] < CACHE_TTL_SECONDS
        if fresh and not force:
            return _cache["source"]
        try:
            source = sheets.load_source()
        except Exception as exc:  # keep serving the previous snapshot if any
            _cache["error"] = f"{type(exc).__name__}: {exc}"
            if allow_stale and _cache["source"] is not None:
                return _cache["source"]
            raise
        _cache.update(source=source, loaded_at=now, error=None)
        return source


def last_sync_error() -> Optional[str]:
    return _cache.get("error")


# --------------------------------------------------------------------------- settings
def get_settings(db: Session) -> CommitForecastSetting:
    settings = db.query(CommitForecastSetting).first()
    if settings is None:
        settings = CommitForecastSetting()
        db.add(settings)
        db.commit()
        db.refresh(settings)
    return settings


def settings_to_dict(s: CommitForecastSetting) -> dict:
    return {
        "check_weeks": s.check_weeks,
        "order_weeks": s.order_weeks,
        "start_offset": s.start_offset,
        "urgent_weeks": s.urgent_weeks,
        "schedule_mode": s.schedule_mode,
        "send_day": s.send_day,
        "send_time": s.send_time,
        "is_active": s.is_active,
        "send_to_ms": s.send_to_ms,
        "send_to_spl": s.send_to_spl,
        "cc_emails": s.cc_emails or "",
        "last_sent_at": s.last_sent_at.isoformat() if s.last_sent_at else None,
        "updated_by": s.updated_by,
    }


def rule_from_settings(s: CommitForecastSetting) -> RuleConfig:
    return RuleConfig(check_weeks=s.check_weeks, order_weeks=s.order_weeks,
                      start_offset=s.start_offset).validate()


# --------------------------------------------------------------------------- analysis
def week_label(source: sheets.SourceData, index: int) -> str:
    if 0 <= index < len(source.weeks):
        return format_week(source.weeks[index])
    return ""


def analyze(source: sheets.SourceData, cfg: RuleConfig, urgent_weeks: int = 1) -> dict:
    rows = evaluate(source.forecast_rows, source.weeks, source.commit_totals,
                    source.commit_sizes, source.owners, cfg)
    alerts = sorted((r for r in rows if r.alert and r.to_buy > 0),
                    key=lambda r: (r.stockout_index, r.iman, r.item))
    urgent_until = cfg.start_offset + max(urgent_weeks, 0)
    summary = summarize(rows, current_index=urgent_until)
    order_end = cfg.start_offset + cfg.order_weeks - 1
    check_end = cfg.start_offset + cfg.check_weeks - 1
    return {
        "rows": rows,
        "alerts": alerts,
        "summary": summary,
        "urgent_until": urgent_until,
        "current_week": week_label(source, 0),
        "window": {
            "start": week_label(source, cfg.start_offset),
            "check_end": week_label(source, check_end),
            "order_end": week_label(source, order_end),
            "weeks": [format_week(w) for w in source.weeks[cfg.start_offset:cfg.start_offset + cfg.order_weeks]],
            "check_weeks": cfg.check_weeks,
            "order_weeks": cfg.order_weeks,
            "start_offset": cfg.start_offset,
        },
    }


def alert_to_json(row: AlertRow, urgent_until: int) -> dict:
    data = row.to_dict()
    data["urgent"] = row.stockout_index is not None and row.stockout_index <= urgent_until
    return data


def group_by_owner(alerts: list[AlertRow], role: str) -> dict[str, list[AlertRow]]:
    groups: dict[str, list[AlertRow]] = {}
    for r in alerts:
        name = r.ms if role == "MS" else r.spl
        groups.setdefault(name or "", []).append(r)
    return groups


def summary_emails() -> str:
    """Recipient(s) of the TỔNG HỢP email, comma-separated (same default as the Apps Script)."""
    return os.getenv("CF_SUMMARY_EMAILS", "kimsinh@hachiba.com.vn").strip()


def recipients(source: sheets.SourceData, alerts: list[AlertRow], send_to_ms=True, send_to_spl=True) -> list[dict]:
    """One entry per MS / SPL with alerted rows, plus the TỔNG HỢP entry, with resolved email (or None)."""
    out = []
    for role, enabled, book in (("MS", send_to_ms, source.ms_emails), ("SPL", send_to_spl, source.spl_emails)):
        if not enabled:
            continue
        for name, rows in sorted(group_by_owner(alerts, role).items()):
            out.append({
                "role": role,
                "name": name or "(Chưa gán)",
                "key": name,
                "email": book.get(name) if name else None,
                "rows": len(rows),
                "to_buy": sum(r.to_buy for r in rows),
            })
    if alerts:
        out.append({"role": SUMMARY_ROLE, "name": SUMMARY_NAME, "key": "", "email": summary_emails() or None,
                    "rows": len(alerts), "to_buy": sum(r.to_buy for r in alerts)})
    return out


def rows_for(alerts: list[AlertRow], role: str, key: str) -> list[AlertRow]:
    """Rows of one email, ordered by Iman like the sheet's ``Data`` tab."""
    rows = alerts if role == SUMMARY_ROLE else group_by_owner(alerts, role).get(key, [])
    return sorted(rows, key=lambda r: (r.iman, r.item))


# --------------------------------------------------------------------------- export
def build_xlsx(alerts: list[AlertRow], window: dict, current_week: str) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side

    wb = Workbook()
    ws = wb.active
    ws.title = "Commit vs Forecast"
    ws.append([f"WEEK {current_week}", "COMMIT vs FORECAST ALERT"])
    ws["A1"].font = Font(bold=True, size=13)
    ws["B1"].font = Font(bold=True, size=13, color="C2410C")
    headers = ["Iman", "Model", "Item", "Item name", "Size", f"Forecast to W{window['order_end']}",
               "Stock commit", "Out of stock week", f"TO BUY (to W{window['order_end']})", "MS", "SPL"]
    ws.append(headers)
    head_fill = PatternFill("solid", fgColor="1C4587")
    thin = Side(style="thin", color="CBD5E1")
    for c in ws[2]:
        c.font = Font(bold=True, color="FFFFFF")
        c.fill = head_fill
        c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    for r in alerts:
        ws.append([r.iman, r.model, r.item, r.item_name, r.size, r.forecast_order, r.commit,
                   r.stockout_week, r.to_buy, r.ms, r.spl])
    for row in ws.iter_rows(min_row=2, max_row=ws.max_row):
        for c in row:
            c.border = Border(top=thin, bottom=thin, left=thin, right=thin)
    for col, width in zip("ABCDEFGHIJK", (10, 10, 10, 44, 16, 14, 12, 14, 14, 12, 12)):
        ws.column_dimensions[col].width = width
    for row in ws.iter_rows(min_row=3, min_col=6, max_col=9):
        for c in row:
            if isinstance(c.value, (int, float)):
                c.number_format = "#,##0"
    ws.freeze_panes = "A3"
    ws.auto_filter.ref = f"A2:K{ws.max_row}"
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


# --------------------------------------------------------------------------- email
def app_base_url() -> str:
    return os.getenv("APP_BASE_URL", "").rstrip("/")


def email_columns(role: str, window: dict) -> list[tuple[str, str]]:
    """(header, AlertRow attribute) in the order of the ``Data`` tab.

    MS emails show the SPL column, SPL emails the MS column, TỔNG HỢP shows both.
    """
    end = window["order_end"]
    cols = [("Iman", "iman"), ("Model", "model"), ("Item", "item"), ("Size", "size"),
            (f"Forecast to W{end}", "forecast_order"), ("Stock Commit", "commit"),
            ("Out of stock Week", "stockout_week"), (f"TO BUY [Consider to W{end}]", "to_buy")]
    if role != "MS":
        cols.append(("MS", "ms"))
    if role != "SPL":
        cols.append(("SPL", "spl"))
    return cols


def _table(rows: list[AlertRow], columns: list[tuple[str, str]]) -> list[list]:
    def value(v):
        return int(v) if isinstance(v, float) and v.is_integer() else ("" if v is None else v)
    return [[value(getattr(r, attr)) for _, attr in columns] for r in rows]


def build_email_html(role: str, name: str, rows: list[AlertRow], current_week: str, window: dict,
                     lang: str = "vi") -> str:
    """Email body. Sent emails are always Vietnamese; ``lang="en"`` is only used by the on-screen preview."""
    base = app_base_url()
    # SPL are external (Decathlon) and have no account in the app: they only get the attached file.
    link = None
    if base and role != "SPL":
        link = f"{base}/ms-tool/commit-forecast/" + (f"?ms={quote(name)}" if role == "MS" else "")
    columns = email_columns(role, window)
    shown = rows[:MAX_INLINE_ROWS] if role == SUMMARY_ROLE else rows
    return _email_env.get_template("ms_tool/email_commit_forecast.html").render(
        is_summary=role == SUMMARY_ROLE, headers=[h for h, _ in columns], table=_table(shown, columns),
        total_rows=len(rows), current_week=current_week, link=link,
        lang=lang, t=translator(lang),
    )


def email_subject(role: str, current_week: str) -> str:
    if role == SUMMARY_ROLE:
        return f"Danh sách TỔNG HỢP các ITEM vượt Commit - Forecast (Week {current_week})"
    return f"Danh sách các ITEM vượt Commit - Forecast ({role})"


def build_email_attachment(role: str, name: str, rows: list[AlertRow], current_week: str,
                           window: dict) -> tuple[str, bytes]:
    """Excel copy of the list. Replaces the "anyone with link can edit" Google Sheet of the Apps Script."""
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side

    columns = email_columns(role, window)
    wb = Workbook()
    ws = wb.active
    ws.title = "Vượt Commit"
    ws.sheet_view.showGridLines = False
    ws.append([h for h, _ in columns])
    for line in _table(rows, columns):
        ws.append(line)
    side = Side(style="thin", color="9E9E9E")
    for i, line in enumerate(ws.iter_rows(), start=1):
        for c in line:
            c.border = Border(top=side, bottom=side, left=side, right=side)
            c.alignment = Alignment(horizontal="left" if i > 1 and c.column == 1 else "center",
                                    vertical="center", wrap_text=True)
            c.font = Font(name="Arial", size=10, bold=i == 1, color="FFFFFF" if i == 1 else "000000")
            if i == 1:
                c.fill = PatternFill("solid", fgColor="394191")
            elif i % 2 == 0:
                c.fill = PatternFill("solid", fgColor="F3F6FB")
            if isinstance(c.value, (int, float)):
                c.number_format = "#,##0"
    ws.row_dimensions[1].height = 32
    for idx in range(1, len(columns) + 1):
        ws.column_dimensions[ws.cell(1, idx).column_letter].width = 20 if idx in (4, 8) else 14
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = ws.dimensions
    buf = io.BytesIO()
    wb.save(buf)
    safe_name = re.sub(r'[\\/:*?"<>|]', "-", name)
    return f"Vượt Commit - Week {current_week} - {safe_name}.xlsx", buf.getvalue()


def real_send_enabled() -> bool:
    """Safety switch: MS / SPL only receive emails when CF_EMAIL_ENABLED=true. Test sends are not affected."""
    return os.getenv("CF_EMAIL_ENABLED", "false").strip().lower() in ("1", "true", "yes")


class RealSendDisabled(RuntimeError):
    pass


def send_alerts(db: Session, triggered_by: str, only: Optional[list[dict]] = None,
                test_email: Optional[str] = None) -> dict:
    """Send one email per MS/SPL plus TỔNG HỢP. ``only`` = [{"role": "MS", "key": "Hạnh"}, ...].

    ``only=None`` means everybody; an empty list means nobody. With ``test_email`` every
    email goes to that address instead. Always uses freshly loaded sheet data and raises,
    without sending anything, when the sheet cannot be read.
    """
    if not test_email and not real_send_enabled():
        raise RealSendDisabled("Đang ở chế độ test: gửi email thật đã bị khoá (CF_EMAIL_ENABLED=false)")
    from send_email import send_email  # existing SMTP helper of the app

    settings = get_settings(db)
    source = get_source(force=True, allow_stale=False)
    result = analyze(source, rule_from_settings(settings), settings.urgent_weeks)
    alerts, window, week = result["alerts"], result["window"], result["current_week"]
    selected = {(o["role"], o.get("key", "")) for o in only} if only is not None else None

    everyone = recipients(source, alerts, settings.send_to_ms, settings.send_to_spl)
    candidates = everyone if selected is None else [
        r for r in recipients(source, alerts) if (r["role"], r["key"]) in selected]
    report, sent = [], set()
    for rec in candidates:
        role, name = rec["role"], rec["name"]
        rows = rows_for(alerts, role, rec["key"])
        to_addr = test_email or rec["email"]
        log = CommitForecastEmailLog(
            week_label=week, role="TEST" if test_email else role, recipient_name=name,
            recipient_email=to_addr, row_count=len(rows), total_to_buy=int(rec["to_buy"]),
            triggered_by=triggered_by,
        )
        if not to_addr:
            log.status, log.error = "skipped", "Không có email trong sheet 'Email'"
        else:
            try:
                subject = email_subject(role, week)
                if test_email:
                    subject = f"[TEST → {role} {name}] " + subject
                send_email(to_addr, subject, build_email_html(role, name, rows, week, window),
                           cc_emails=None if test_email else (settings.cc_emails or None),
                           attachments=[build_email_attachment(role, name, rows, week, window)])
                log.status = "sent"
                sent.add((role, rec["key"]))
            except Exception as exc:
                log.status, log.error = "failed", f"{type(exc).__name__}: {exc}"[:500]
        db.add(log)
        report.append({"role": role, "name": name, "email": to_addr,
                       "rows": len(rows), "status": log.status, "error": log.error})
    # Only a send that reached everybody replaces the scheduled one; a partial manual send does not.
    expected = {(r["role"], r["key"]) for r in everyone if r["email"]}
    if not test_email and expected and expected <= sent:
        settings.last_sent_at = datetime.now()
    db.commit()
    return {"week": week, "results": report,
            "sent": sum(r["status"] == "sent" for r in report),
            "failed": sum(r["status"] == "failed" for r in report),
            "skipped": sum(r["status"] == "skipped" for r in report)}


def is_due(settings: CommitForecastSetting, now: datetime) -> bool:
    """True when the scheduled send should fire at ``now`` (minute precision)."""
    if not settings.is_active or not settings.send_time:
        return False
    try:
        hour, minute = (int(x) for x in settings.send_time.split(":"))
    except ValueError:
        return False
    if now.weekday() != settings.send_day or (now.hour, now.minute) < (hour, minute):
        return False
    if settings.schedule_mode == "monthly_2nd_week" and not 8 <= now.day <= 14:
        return False
    last = settings.last_sent_at
    return not last or last.date() != now.date()
