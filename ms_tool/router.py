"""MS Tool routes: hub page + Commit vs Forecast module."""
from __future__ import annotations

from datetime import datetime
from threading import Event, Thread
from typing import Callable, Optional
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.orm import Session

from database import Base, SessionLocal, engine, get_db
from ms_tool import i18n
from ms_tool.commit_forecast import service, sheets
from ms_tool.models import CommitForecastEmailLog, CommitForecastSetting

Base.metadata.create_all(bind=engine, tables=[CommitForecastSetting.__table__, CommitForecastEmailLog.__table__])

templates = Jinja2Templates(directory="templates")
TZ = ZoneInfo("Asia/Bangkok")


class SettingsIn(BaseModel):
    check_weeks: int = Field(ge=1, le=52)
    order_weeks: int = Field(ge=1, le=52)
    start_offset: int = Field(ge=0, le=4)
    urgent_weeks: int = Field(ge=0, le=12)
    schedule_mode: str
    send_day: int = Field(ge=0, le=6)
    send_time: str
    is_active: bool
    send_to_ms: bool = True
    send_to_spl: bool = True
    cc_emails: str = ""

    @field_validator("schedule_mode")
    @classmethod
    def _mode(cls, v):
        if v not in ("monthly_2nd_week", "weekly"):
            raise ValueError("schedule_mode không hợp lệ")
        return v

    @field_validator("send_time")
    @classmethod
    def _time(cls, v):
        datetime.strptime(v, "%H:%M")
        return v


class Target(BaseModel):
    role: str
    key: str = ""


class SendIn(BaseModel):
    targets: Optional[list[Target]] = None
    test_email: Optional[str] = None


def _msg(request: Request, vi: str, en: str) -> str:
    return en if i18n.get_lang(request) == "en" else vi


def build_router(get_current_user: Callable) -> APIRouter:
    router = APIRouter()

    def require_user(request: Request, db: Session):
        user = get_current_user(db, request)
        if not user:
            raise HTTPException(status_code=401, detail=_msg(request, "Vui lòng đăng nhập", "Please sign in"))
        return user

    # ------------------------------------------------------------------ pages
    @router.get("/ms-tool/", response_class=HTMLResponse)
    async def ms_tool_home(request: Request, db: Session = Depends(get_db)):
        user = get_current_user(db, request)
        if not user:
            return RedirectResponse(url=f"/login?next={request.url.path}")
        return i18n.remember(request, templates.TemplateResponse(request, "ms_tool/index.html", {
            "user": user, "settings": service.get_settings(db), **i18n.context(request)}))

    @router.get("/ms-tool/commit-forecast/", response_class=HTMLResponse)
    async def commit_forecast_page(request: Request, db: Session = Depends(get_db)):
        user = get_current_user(db, request)
        if not user:
            return RedirectResponse(url=f"/login?next={request.url.path}")
        return i18n.remember(request, templates.TemplateResponse(request, "ms_tool/commit_forecast.html", {
            "user": user, "sheet_url": sheets.sheet_url(), **i18n.context(request),
        }))

    # ------------------------------------------------------------------ data API
    @router.get("/api/ms-tool/commit-forecast/data")
    def cf_data(request: Request, refresh: bool = False, check_weeks: Optional[int] = None,
                order_weeks: Optional[int] = None, start_offset: Optional[int] = None,
                db: Session = Depends(get_db)):
        require_user(request, db)
        settings = service.get_settings(db)
        try:
            cfg = service.RuleConfig(
                check_weeks=check_weeks or settings.check_weeks,
                order_weeks=order_weeks or settings.order_weeks,
                start_offset=settings.start_offset if start_offset is None else start_offset,
            ).validate()
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc))
        try:
            source = service.get_source(force=refresh)
        except Exception as exc:
            raise HTTPException(status_code=502, detail=_msg(request, f"Không đọc được Google Sheet: {exc}", f"Cannot read the Google Sheet: {exc}"))
        result = service.analyze(source, cfg, settings.urgent_weeks)
        urgent_until = result["urgent_until"]
        return {
            "current_week": result["current_week"],
            "window": result["window"],
            "summary": result["summary"],
            "alerts": [service.alert_to_json(r, urgent_until) for r in result["alerts"]],
            "covered": [
                {"iman": r.iman, "model": r.model, "model_name": r.model_name, "item": r.item, "item_name": r.item_name,
                 "key_figure": r.key_figure, "size": r.size, "commit": r.commit, "stockout_index": None,
                 "forecast_order": r.forecast_order, "ms": r.ms, "spl": r.spl,
                 "cumulative": r.cumulative, "weekly": r.weekly}
                for r in result["rows"] if not (r.alert and r.to_buy > 0)
            ],
            "recipients": service.recipients(source, result["alerts"]),
            "source": {
                "loaded_at": source.loaded_at.isoformat(timespec="seconds"),
                "forecast_rows": len(source.forecast_rows),
                "commit_rows": source.commit_row_count,
                "owners": len(source.owners),
                "sheet_url": sheets.sheet_url(),
                "warning": service.last_sync_error(),
            },
            "settings": service.settings_to_dict(settings),
            "real_send_enabled": service.real_send_enabled(),
        }

    @router.get("/api/ms-tool/commit-forecast/export.xlsx")
    def cf_export(request: Request, ms: Optional[str] = None, spl: Optional[str] = None,
                  db: Session = Depends(get_db)):
        require_user(request, db)
        settings = service.get_settings(db)
        result = service.analyze(service.get_source(), service.rule_from_settings(settings), settings.urgent_weeks)
        alerts = [r for r in result["alerts"] if (not ms or r.ms == ms) and (not spl or r.spl == spl)]
        content = service.build_xlsx(alerts, result["window"], result["current_week"])
        filename = f"commit-vs-forecast-W{result['current_week']}.xlsx"
        return Response(content, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        headers={"Content-Disposition": f'attachment; filename="{filename}"'})

    @router.get("/ms-tool/commit-forecast/email-preview", response_class=HTMLResponse)
    def cf_email_preview(request: Request, role: str, key: str = "", db: Session = Depends(get_db)):
        require_user(request, db)
        settings = service.get_settings(db)
        result = service.analyze(service.get_source(), service.rule_from_settings(settings), settings.urgent_weeks)
        role = role.upper()
        rows = service.rows_for(result["alerts"], role, key)
        return HTMLResponse(service.build_email_html(role, key or "(Chưa gán)", rows,
                                                     result["current_week"], result["window"],
                                                     lang=i18n.get_lang(request)))

    # ------------------------------------------------------------------ settings / email
    @router.post("/api/ms-tool/commit-forecast/settings")
    def cf_save_settings(payload: SettingsIn, request: Request, db: Session = Depends(get_db)):
        user = require_user(request, db)
        if payload.order_weeks < payload.check_weeks:
            raise HTTPException(status_code=422, detail=_msg(request, "Số tuần đặt hàng phải ≥ số tuần kiểm tra", "Weeks to order must be ≥ weeks to check"))
        settings = service.get_settings(db)
        for k, v in payload.model_dump().items():
            setattr(settings, k, v.strip() if isinstance(v, str) else v)
        settings.updated_by = getattr(user, "name", None)
        db.commit()
        return {"status": "success", "settings": service.settings_to_dict(settings)}

    @router.post("/api/ms-tool/commit-forecast/send")
    def cf_send(payload: SendIn, request: Request, db: Session = Depends(get_db)):
        user = require_user(request, db)
        if payload.test_email and "@" not in payload.test_email:
            raise HTTPException(status_code=422, detail=_msg(request, "Email test không hợp lệ", "Invalid test email address"))
        if not payload.test_email and not payload.targets:
            raise HTTPException(status_code=422, detail=_msg(request, "Chưa chọn người nhận", "No recipient selected"))
        only = [t.model_dump() for t in payload.targets] if payload.targets is not None else None
        try:
            return service.send_alerts(db, triggered_by=getattr(user, "name", None) or "user",
                                       only=only, test_email=payload.test_email or None)
        except service.RealSendDisabled as exc:
            raise HTTPException(status_code=403, detail=_msg(request, str(exc), "Test mode: sending real emails is locked (CF_EMAIL_ENABLED=false)"))
        except Exception as exc:
            raise HTTPException(status_code=502, detail=_msg(request, f"Chưa gửi email nào: {exc}", f"No email was sent: {exc}"))

    @router.get("/api/ms-tool/commit-forecast/email-log")
    def cf_email_log(request: Request, limit: int = 50, db: Session = Depends(get_db)):
        require_user(request, db)
        logs = (db.query(CommitForecastEmailLog).order_by(CommitForecastEmailLog.sent_at.desc())
                .limit(min(limit, 200)).all())
        return [{
            "sent_at": l.sent_at.isoformat(timespec="minutes") if l.sent_at else None,
            "week": l.week_label, "role": l.role, "name": l.recipient_name, "email": l.recipient_email,
            "rows": l.row_count, "to_buy": l.total_to_buy, "status": l.status, "error": l.error,
            "by": l.triggered_by,
        } for l in logs]

    return router


# ---------------------------------------------------------------------- scheduler
_STOP = Event()
_THREAD: Optional[Thread] = None


def _worker():
    while not _STOP.is_set():
        db = SessionLocal()
        try:
            settings = service.get_settings(db)
            now = datetime.now(TZ).replace(tzinfo=None)
            if service.real_send_enabled() and service.is_due(settings, now):
                # Sheet unreadable -> raises here, so the slot stays free and is retried.
                service.get_source(force=True, allow_stale=False)
                # Mark the slot as used first so a failing SMTP never causes a retry storm.
                settings.last_sent_at = now
                db.commit()
                service.send_alerts(db, triggered_by="scheduler")
        except Exception as exc:
            print(f"[CommitForecast] scheduler error: {exc}")
        finally:
            db.close()
        _STOP.wait(30)


def start_scheduler():
    global _THREAD
    if _THREAD and _THREAD.is_alive():
        return
    _STOP.clear()
    _THREAD = Thread(target=_worker, daemon=True, name="commit-forecast-scheduler")
    _THREAD.start()


def stop_scheduler():
    _STOP.set()
