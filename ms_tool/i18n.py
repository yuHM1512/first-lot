"""Vietnamese / English switch for the MS Tool pages.

Templates hold both texts side by side: ``{{ t("Đồng bộ", "Sync") }}``. ``t`` returns its text
unescaped because it is also used inside scripts, so only pass literals, never user data.
"""
from __future__ import annotations

from markupsafe import Markup

COOKIE = "ms_lang"
LANGS = ("vi", "en")


def get_lang(request) -> str:
    """``?lang=`` wins over the cookie; Vietnamese is the default."""
    for value in (request.query_params.get("lang"), request.cookies.get(COOKIE)):
        if value in LANGS:
            return value
    return "vi"


def translator(lang: str):
    return lambda vi, en: Markup(en if lang == "en" else vi)


def context(request) -> dict:
    lang = get_lang(request)
    return {"lang": lang, "t": translator(lang)}


def remember(request, response):
    """Keep a language chosen with ``?lang=`` for the following pages."""
    if request.query_params.get("lang") in LANGS:
        response.set_cookie(COOKIE, request.query_params["lang"], max_age=31536000, samesite="lax", path="/")
    return response
