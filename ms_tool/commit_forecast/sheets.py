"""Google Sheets loader for the Commit vs Forecast module.

Reads the source workbook (same one the Apps Script used) through the Sheets
API with a service account:

* ``Data FC``     forecast downloaded from DPCP. Row 2 = headers, data from row 3.
                  Columns A..I = Iman, Model, Model Name, Item, Item Name, Code A,
                  Schema, Key Figures, Initial. Week columns start at J.
* ``#Commit``     stock commit consolidated from the DKL commit file.
                  Columns: Iman, Model, Item, Size, Quantity, Season.
* ``MS SPL List`` owner lookup. Columns K:M = Iman, MS, SPL (F:H as fallback).
* ``Email``       B:C = MS name/email, F:G = SPL name/email.

Sheet and column names can be overridden with environment variables so the
module keeps working if the workbook layout changes.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from datetime import datetime

from .engine import ForecastRow, build_commit_index, normalize_key, to_number

DEFAULT_SPREADSHEET_ID = "1J2tVHskSeP_n5zcoXUp8qYvYFH0XhlFb_eGYM5r7x60"
SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets.readonly",
    "https://www.googleapis.com/auth/drive.readonly",
]

_WEEK_HEADER = re.compile(r"^\s*\d{1,2}\s*[.\-]\s*\d{4}\s*$")


def spreadsheet_id() -> str:
    return os.getenv("CF_SPREADSHEET_ID", DEFAULT_SPREADSHEET_ID)


def credentials_file() -> str:
    return os.getenv("GOOGLE_CREDENTIALS_FILE", "credentials_m29.json")


def sheet_url() -> str:
    return f"https://docs.google.com/spreadsheets/d/{spreadsheet_id()}/edit"


@dataclass
class SourceData:
    weeks: list[str]
    forecast_rows: list[ForecastRow]
    commit_totals: dict
    commit_sizes: dict
    commit_row_count: int
    owners: dict
    ms_emails: dict
    spl_emails: dict
    loaded_at: datetime


def _cell(row: list, idx: int) -> str:
    return row[idx].strip() if idx < len(row) and row[idx] is not None else ""


def parse_forecast(values: list[list[str]]) -> tuple[list[str], list[ForecastRow]]:
    if len(values) < 2:
        return [], []
    header = values[1]
    week_cols = [i for i, h in enumerate(header) if i >= 8 and _WEEK_HEADER.match(h or "")]
    if not week_cols:
        raise ValueError("Data FC: không tìm thấy cột tuần (dạng '51.2026') ở dòng 2")
    weeks = [header[i].strip() for i in week_cols]

    rows = []
    for raw in values[2:]:
        iman = normalize_key(_cell(raw, 0))
        item = normalize_key(_cell(raw, 3))
        if not iman or not item:
            continue
        rows.append(ForecastRow(
            iman=iman,
            model=normalize_key(_cell(raw, 1)),
            model_name=_cell(raw, 2),
            item=item,
            item_name=_cell(raw, 4),
            key_figure=_cell(raw, 7),
            weekly=[to_number(_cell(raw, i)) for i in week_cols],
        ))
    return weeks, rows


def parse_commit(values: list[list[str]]):
    body = values[1:] if values and not normalize_key(_cell(values[0], 2)).isdigit() else values
    triples = [(_cell(r, 2), _cell(r, 4), _cell(r, 3)) for r in body]
    totals, sizes = build_commit_index(triples)
    return totals, sizes, len([t for t in triples if t[0]])


def parse_owners(values: list[list[str]]) -> dict:
    owners: dict[str, tuple[str, str]] = {}
    for raw in values[1:]:
        for iman_col in (10, 5):  # K:M first (used by the sheet's XLOOKUP), then F:H
            iman = normalize_key(_cell(raw, iman_col))
            if iman and iman not in owners and (_cell(raw, iman_col + 1) or _cell(raw, iman_col + 2)):
                owners[iman] = (_cell(raw, iman_col + 1), _cell(raw, iman_col + 2))
    return owners


def parse_emails(values: list[list[str]]) -> tuple[dict, dict]:
    ms, spl = {}, {}
    for raw in values[1:]:
        if _cell(raw, 1) and "@" in _cell(raw, 2):
            ms[_cell(raw, 1)] = _cell(raw, 2)
        if _cell(raw, 5) and "@" in _cell(raw, 6):
            spl[_cell(raw, 5)] = _cell(raw, 6)
    return ms, spl


def load_source() -> SourceData:
    import gspread
    from google.oauth2.service_account import Credentials

    creds = Credentials.from_service_account_file(credentials_file(), scopes=SCOPES)
    client = gspread.authorize(creds)
    book = client.open_by_key(spreadsheet_id())

    names = {
        "forecast": os.getenv("CF_SHEET_FORECAST", "Data FC"),
        "commit": os.getenv("CF_SHEET_COMMIT", "#Commit"),
        "owners": os.getenv("CF_SHEET_OWNERS", "MS SPL List"),
        "emails": os.getenv("CF_SHEET_EMAILS", "Email"),
    }
    ranges = [f"'{names[k]}'" for k in ("forecast", "commit", "owners", "emails")]
    batch = book.values_batch_get(ranges)
    value_ranges = [vr.get("values", []) for vr in batch.get("valueRanges", [])]
    fc_values, commit_values, owner_values, email_values = value_ranges

    weeks, forecast_rows = parse_forecast(fc_values)
    totals, sizes, commit_count = parse_commit(commit_values)
    ms_emails, spl_emails = parse_emails(email_values)
    return SourceData(
        weeks=weeks,
        forecast_rows=forecast_rows,
        commit_totals=totals,
        commit_sizes=sizes,
        commit_row_count=commit_count,
        owners=parse_owners(owner_values),
        ms_emails=ms_emails,
        spl_emails=spl_emails,
        loaded_at=datetime.now(),
    )
