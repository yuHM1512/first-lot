"""Application service for Commit vs Forecast: cache, settings, export, email."""
from __future__ import annotations

import io
import os
from datetime import datetime
from threading import Lock
from typing import Optional
from urllib.parse import quote

from jinja2 import Environment, FileSystemLoader, select_autoescape
from sqlalchemy.orm import Session

from ms_tool.models import CommitForecastEmailLog, CommitForecastSetting

from . import sheets
from .engine import AlertRow, RuleConfig, evaluate, format_week, summarize

CACHE_TTL_SECONDS = int(os.getenv("CF_CACHE_TTL", "600"))
_cache_lock = Lock()
_cache: dict = {"source": None, "loaded_at": 0.0, "error": None}

_email_env = Environment(
    loader=FileSystemLoader("templates"),
    autoescape=select_autoescape(["html"]),
)


# --------------------------------------------------------------------------- source cache
def get_source(force: bool = False) -> sheets.SourceData:
    """Return cached sheet data; reload from Google Sheets when stale or forced."""
    now = datetime.now().timestamp()
    with _cache_lock:
        fresh = _cache["source"] is not None and now - _cache["loaded_at"] < CACHE_TTL_SECONDS
        if fresh and not force:
            return _cache["source"]
        try:
            source = sheets.load_source()
        except Exception as exc:  # keep serving the previous snapshot if any
            _cache["error"] = f"{type(exc).__name__}: {exc}"
            if _cache["source"] is not None:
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


def recipients(source: sheets.SourceData, alerts: list[AlertRow], send_to_ms=True, send_to_spl=True) -> list[dict]:
    """One entry per MS / SPL with alerted rows, with resolved email (or None)."""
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
    return out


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


def build_email_html(role: str, name: str, rows: list[AlertRow], current_week: str, window: dict) -> str:
    base = app_base_url()
    link = f"{base}/ms-tool/commit-forecast/?{role.lower()}={quote(name)}" if base else None
    return _email_env.get_template("ms_tool/email_commit_forecast.html").render(
        role=role, name=name, rows=rows, current_week=current_week, window=window, link=link,
        total=sum(r.to_buy for r in rows),
    )


def email_subject(role: str, current_week: str, count: int) -> str:
    return f"[Commit vs Forecast] W{current_week} – {count} item cần đặt thêm NPL ({role})"


def send_alerts(db: Session, triggered_by: str, only: Optional[list[dict]] = None,
                test_email: Optional[str] = None, force_reload: bool = True) -> dict:
    """Send one email per MS/SPL. ``only`` = [{"role": "MS", "key": "Hạnh"}, ...].

    With ``test_email`` every email goes to that address instead (dry run for demo).
    """
    from send_email import send_email  # existing SMTP helper of the app

    settings = get_settings(db)
    source = get_source(force=force_reload)
    result = analyze(source, rule_from_settings(settings), settings.urgent_weeks)
    alerts, window, week = result["alerts"], result["window"], result["current_week"]
    selected = {(o["role"], o.get("key", "")) for o in only} if only else None

    report = []
    for rec in recipients(source, alerts, settings.send_to_ms or bool(selected), settings.send_to_spl or bool(selected)):
        if selected is not None and (rec["role"], rec["key"]) not in selected:
            continue
        rows = group_by_owner(alerts, rec["role"]).get(rec["key"], [])
        to_addr = test_email or rec["email"]
        log = CommitForecastEmailLog(
            week_label=week, role="TEST" if test_email else rec["role"], recipient_name=rec["name"],
            recipient_email=to_addr, row_count=len(rows), total_to_buy=int(rec["to_buy"]),
            triggered_by=triggered_by,
        )
        if not to_addr:
            log.status, log.error = "skipped", "Không có email trong sheet 'Email'"
        else:
            try:
                html = build_email_html(rec["role"], rec["name"], rows, week, window)
                subject = email_subject(rec["role"], week, len(rows))
                if test_email:
                    subject = f"[TEST → {rec['role']} {rec['name']}] " + subject
                send_email(to_addr, subject, html, cc_emails=None if test_email else (settings.cc_emails or None))
                log.status = "sent"
            except Exception as exc:
                log.status, log.error = "failed", f"{type(exc).__name__}: {exc}"[:500]
        db.add(log)
        report.append({"role": rec["role"], "name": rec["name"], "email": to_addr,
                       "rows": len(rows), "status": log.status, "error": log.error})
    if not test_email and any(r["status"] == "sent" for r in report):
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
