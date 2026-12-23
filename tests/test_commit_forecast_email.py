"""Email tests for Commit vs Forecast. SMTP and Google Sheets are always replaced by fakes."""
import io
import os
import sys
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("DATABASE_URL", "sqlite://")

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from openpyxl import load_workbook
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import send_email as mailer
from database import Base, get_db
from ms_tool import router as router_mod
from ms_tool.commit_forecast import service, sheets
from ms_tool.commit_forecast.engine import ForecastRow
from ms_tool.models import CommitForecastEmailLog, CommitForecastSetting

WEEKS = ["51.2026", "52.2026", "53.2026"] + [f"{i}.2027" for i in range(1, 30)]


def make_source(n=3):
    owners = {"100": ("Hạnh", "My Hien"), "200": ("Ka", "My Hien"), "300": ("Ka", "Hiep Dang")}
    rows = [ForecastRow(str(100 * (i % 3 + 1)), "m", "name", str(1000 + i), "item", "", [10.0] * len(WEEKS))
            for i in range(n)]
    return sheets.SourceData(WEEKS, rows, {}, {}, 0, owners, {"Hạnh": "hanh@x.test", "Ka": "ka@x.test"},
                             {"My Hien": "hien@x.test", "Hiep Dang": "hiep@x.test"}, datetime.now())


@pytest.fixture
def env(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine, tables=[CommitForecastSetting.__table__, CommitForecastEmailLog.__table__])
    db = sessionmaker(bind=engine)()
    outbox = []

    def fake_send(to, subject, html, cc_emails=None, attachments=None):
        outbox.append(dict(to=to, subject=subject, html=html, cc=cc_emails, files=attachments))

    monkeypatch.setattr(mailer, "send_email", fake_send)
    monkeypatch.setattr(sheets, "load_source", make_source)
    monkeypatch.setattr(service, "_cache", {"source": None, "loaded_at": 0.0, "error": None})
    monkeypatch.setenv("CF_EMAIL_ENABLED", "true")
    monkeypatch.setenv("CF_SUMMARY_EMAILS", "boss@x.test")
    monkeypatch.delenv("APP_BASE_URL", raising=False)
    yield db, outbox
    db.close()


@pytest.fixture
def client(env):
    app = FastAPI()
    app.include_router(router_mod.build_router(lambda db, request: type("U", (), {"name": "tester"})()))
    app.dependency_overrides[get_db] = lambda: env[0]
    return TestClient(app)


URL = "/api/ms-tool/commit-forecast/send"


def test_everyone_gets_only_their_rows(env):
    db, outbox = env
    service.send_alerts(db, "t")
    by_to = {m["to"]: m for m in outbox}
    assert set(by_to) == {"hanh@x.test", "ka@x.test", "hien@x.test", "hiep@x.test", "boss@x.test"}
    assert by_to["hanh@x.test"]["subject"] == "Danh sách các ITEM vượt Commit - Forecast (MS)"
    assert by_to["hien@x.test"]["subject"] == "Danh sách các ITEM vượt Commit - Forecast (SPL)"
    assert by_to["boss@x.test"]["subject"] == "Danh sách TỔNG HỢP các ITEM vượt Commit - Forecast (Week 51-2026)"
    rows = {}
    for to, m in by_to.items():
        (name, content), = m["files"]
        rows[to] = list(load_workbook(io.BytesIO(content)).active.values)
        assert name.startswith("Vượt Commit - Week 51-2026 - ")
        assert m["cc"] is None
    assert [r[2] for r in rows["ka@x.test"][1:]] == ["1001", "1002"]
    assert "1000" not in by_to["ka@x.test"]["html"]
    assert rows["ka@x.test"][0][8:] == ("SPL",)
    assert rows["hien@x.test"][0][8:] == ("MS",)
    assert rows["boss@x.test"][0][8:] == ("MS", "SPL") and len(rows["boss@x.test"]) == 4


def test_summary_body_is_capped_but_file_is_complete(env, monkeypatch):
    db, outbox = env
    monkeypatch.setattr(sheets, "load_source", lambda: make_source(60))
    service.send_alerts(db, "t", only=[{"role": "ALL", "key": ""}])
    assert len(outbox) == 1
    assert "50/60 dòng đầu" in outbox[0]["html"] and outbox[0]["html"].count("<td>1") >= 50
    assert load_workbook(io.BytesIO(outbox[0]["files"][0][1])).active.max_row == 61


def test_switch_blocks_real_send_by_default(env, client, monkeypatch):
    db, outbox = env
    monkeypatch.delenv("CF_EMAIL_ENABLED")
    with pytest.raises(service.RealSendDisabled):
        service.send_alerts(db, "scheduler")
    assert client.post(URL, json={"targets": [{"role": "MS", "key": "Ka"}]}).status_code == 403
    assert outbox == []


def test_test_send_only_reaches_test_address(env, client, monkeypatch):
    db, outbox = env
    monkeypatch.delenv("CF_EMAIL_ENABLED")
    service.get_settings(db).cc_emails = "cc@x.test"
    assert client.post(URL, json={"test_email": "me@x.test"}).json()["sent"] == 5
    assert {m["to"] for m in outbox} == {"me@x.test"} and all(m["cc"] is None for m in outbox)
    assert service.get_settings(db).last_sent_at is None


@pytest.mark.parametrize("payload", [{}, {"targets": []}])
def test_no_target_never_means_everybody(env, client, payload):
    assert client.post(URL, json=payload).status_code == 422
    assert env[1] == []


def test_empty_selection_in_service_sends_nothing(env):
    assert service.send_alerts(env[0], "t", only=[])["sent"] == 0
    assert env[1] == []


def test_partial_send_keeps_schedule_full_send_uses_it(env):
    db, _ = env
    service.send_alerts(db, "t", only=[{"role": "MS", "key": "Ka"}])
    assert service.get_settings(db).last_sent_at is None
    service.send_alerts(db, "t")
    assert service.get_settings(db).last_sent_at is not None


def test_stale_data_is_never_emailed(env, client, monkeypatch):
    db, outbox = env
    service.get_source()  # fill the cache

    def broken():
        raise RuntimeError("sheet down")

    monkeypatch.setattr(sheets, "load_source", broken)
    assert service.get_source(force=True) is not None  # web page still works from cache
    assert client.post(URL, json={"targets": [{"role": "MS", "key": "Ka"}]}).status_code == 502
    assert outbox == []


def run_worker_once(monkeypatch, db):
    s = service.get_settings(db)
    s.is_active = True
    db.commit()
    monkeypatch.setattr(service, "is_due", lambda settings, now: settings.last_sent_at is None)
    monkeypatch.setattr(router_mod, "SessionLocal", sessionmaker(bind=db.get_bind()))
    monkeypatch.setattr(router_mod._STOP, "wait", lambda t: router_mod._STOP.set())
    router_mod._STOP.clear()
    router_mod._worker()
    db.expire_all()


def test_scheduler_sends_when_enabled(env, monkeypatch):
    db, outbox = env
    run_worker_once(monkeypatch, db)
    assert len(outbox) == 5 and service.get_settings(db).last_sent_at is not None


def test_scheduler_blocked_by_switch_and_by_broken_sheet(env, monkeypatch):
    db, outbox = env
    monkeypatch.setenv("CF_EMAIL_ENABLED", "false")
    run_worker_once(monkeypatch, db)
    monkeypatch.setenv("CF_EMAIL_ENABLED", "true")
    monkeypatch.setattr(sheets, "load_source", lambda: 1 / 0)
    run_worker_once(monkeypatch, db)
    assert outbox == [] and service.get_settings(db).last_sent_at is None


def test_spl_email_has_no_app_link(env, monkeypatch):
    monkeypatch.setenv("APP_BASE_URL", "http://app.test")
    service.send_alerts(env[0], "t")
    for m in env[1]:
        assert ("app.test" in m["html"]) == (m["to"] not in ("hien@x.test", "hiep@x.test"))


def test_mime_message_with_attachment(monkeypatch):
    """The real send_email() builds a valid message; the SMTP connection itself is fake."""
    from email import message_from_string
    sent = []

    class FakeSMTP:
        def __init__(self, *a): pass
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def starttls(self): pass
        def login(self, *a): pass
        def sendmail(self, frm, to, text): sent.append((to, text))

    monkeypatch.setattr(mailer.smtplib, "SMTP", FakeSMTP)
    monkeypatch.setattr(mailer, "SMTP_EMAIL", "from@x.test")
    mailer.send_email("a@x.test", "Tiêu đề", "<p>x</p>", attachments=[("Vượt Commit - Hạnh.xlsx", b"PK")])
    mailer.send_email("a@x.test", "s", "<p>x</p>")
    msg = message_from_string(sent[0][1])
    parts = msg.get_payload()
    assert sent[0][0] == ["a@x.test"] and msg.get_content_type() == "multipart/mixed"
    assert parts[1].get_filename() == "Vượt Commit - Hạnh.xlsx" and parts[1].get_payload(decode=True) == b"PK"
    assert message_from_string(sent[1][1]).get_content_type() == "multipart/alternative"
