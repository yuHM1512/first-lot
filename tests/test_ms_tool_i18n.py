"""Language switch of the MS Tool pages (no Google / production DB access)."""
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("DATABASE_URL", "sqlite://")

import pytest

from test_commit_forecast_email import client, env  # noqa: F401  (fixtures)

VIETNAMESE = re.compile(r"[ăâđêôơưĂÂĐÊÔƠƯà-ãè-êìíò-õùúýÀ-ÃÈ-ÊÌÍÒ-ÕÙÚÝĩũĨŨ\u1ea0-\u1ef9]")
PAGES = ["/ms-tool/", "/ms-tool/commit-forecast/"]
# Text that legitimately stays Vietnamese: the switch itself and names compared with server data
ALLOWED = ["Tiếng Việt", "'TỔNG HỢP'", "'(Chưa gán)'"]


@pytest.mark.parametrize("url", PAGES)
def test_english_page_has_no_vietnamese_left(client, url):  # noqa: F811
    html = client.get(url, params={"lang": "en"}).text
    for text in ALLOWED:
        html = html.replace(text, "")
    left = [line.strip()[:120] for line in html.splitlines() if VIETNAMESE.search(line)]
    assert left == []
    assert '<html lang="en">' in html


@pytest.mark.parametrize("url", PAGES)
def test_default_is_vietnamese_and_choice_is_remembered(client, url):  # noqa: F811
    assert '<html lang="vi">' in client.get(url).text
    client.get(url, params={"lang": "en"})
    assert '<html lang="en">' in client.get(url).text
    assert '<html lang="en">' in client.get(url, params={"lang": "xx"}).text
    client.get(url, params={"lang": "vi"})
    assert '<html lang="vi">' in client.get(url).text


def test_preview_is_translated_but_sent_email_is_not(env, client):  # noqa: F811
    db, outbox = env
    url = "/ms-tool/commit-forecast/email-preview"
    assert "Please find below" in client.get(url, params={"role": "MS", "key": "Ka", "lang": "en"}).text
    assert "Vui lòng xem danh sách" in client.get(url, params={"role": "MS", "key": "Ka", "lang": "vi"}).text
    client.cookies.set("ms_lang", "en")
    client.post("/api/ms-tool/commit-forecast/send", json={"test_email": "me@x.test"})
    assert outbox and all("Vui lòng xem danh sách" in m["html"] for m in outbox)


def test_api_messages_follow_language(client):  # noqa: F811
    url = "/api/ms-tool/commit-forecast/send"
    assert client.post(url, json={}).json()["detail"] == "Chưa chọn người nhận"
    assert client.post(url, json={}, params={"lang": "en"}).json()["detail"] == "No recipient selected"
