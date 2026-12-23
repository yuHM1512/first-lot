"""Unit tests for the Commit vs Forecast rule (no Google / DB access needed)."""
import os
import sys
from datetime import datetime
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("DATABASE_URL", "sqlite://")

import pytest

from ms_tool.commit_forecast.engine import (ForecastRow, RuleConfig, build_commit_index, evaluate,
                                            evaluate_row, format_week, summarize, to_number)
from ms_tool.commit_forecast.sheets import parse_commit, parse_emails, parse_forecast, parse_owners

# 52 week labels starting at the current week 51.2026 (2026 has 53 ISO weeks)
WEEKS = ["51.2026", "52.2026", "53.2026"] + [f"{i}.2027" for i in range(1, 50)]


def weekly(**values):
    """Build a 52-week forecast; keys like w4_2027=450."""
    out = [0.0] * len(WEEKS)
    for key, v in values.items():
        label = key[1:].replace("_", ".")
        out[WEEKS.index(label)] = float(v)
    return out


def row(item="4002654", iman="324230", **weeks):
    return ForecastRow(iman=iman, model="8580221", model_name="TREK 500", item=item,
                       item_name="TREK 500 WINDWARM M", key_figure="Planned WO (EPD)", weekly=weekly(**weeks))


def test_slide_example_item_4002654():
    """Example from the good-practice slide: commit 784, forecast 2,106 -> buy 1,322, out in W5-2027."""
    r = row(w4_2027=450, w5_2027=504, w8_2027=270, w11_2027=882, w23_2027=450)
    res = evaluate_row(r, commit=784, weeks=WEEKS, cfg=RuleConfig())
    assert res.forecast_order == 2106          # W23 is beyond the 21-week order window
    assert res.stockout_week == "5-2027"
    assert res.to_buy == 1322
    assert res.alert


def test_covered_item_has_no_to_buy():
    r = row(w11_2027=80, w12_2027=80)
    res = evaluate_row(r, commit=1240, weeks=WEEKS, cfg=RuleConfig())
    assert not res.alert
    assert res.to_buy == 0
    assert res.stockout_week is None


def test_negative_commit_alerts_in_current_week():
    r = row(w13_2027=300)
    res = evaluate_row(r, commit=-200, weeks=WEEKS, cfg=RuleConfig())
    assert res.stockout_week == "51-2026"       # 0 > -200 already in Wn
    assert res.to_buy == 500


def test_shortage_only_after_check_window_is_not_alerted():
    # Check window = Wn..Wn+14 = 51.2026..12.2027. Demand starting in W13 is outside it.
    r = row(w13_2027=500)
    res = evaluate_row(r, commit=0, weeks=WEEKS, cfg=RuleConfig())
    assert not res.alert
    # ...but it is when the window is extended
    res2 = evaluate_row(r, commit=0, weeks=WEEKS, cfg=RuleConfig(check_weeks=16, order_weeks=21))
    assert res2.stockout_week == "13-2027"


def test_start_offset_skips_current_week():
    r = row(w51_2026=100, w1_2027=10)
    as_script = evaluate_row(r, commit=50, weeks=WEEKS, cfg=RuleConfig(start_offset=0))
    as_slide = evaluate_row(r, commit=50, weeks=WEEKS, cfg=RuleConfig(start_offset=1))
    assert as_script.alert and as_script.to_buy == 60
    assert not as_slide.alert


def test_invalid_config():
    with pytest.raises(ValueError):
        RuleConfig(check_weeks=20, order_weeks=15).validate()


def test_evaluate_joins_commit_and_owners():
    rows = [row(item="1", iman="A", w1_2027=10), row(item="2", iman="B", w1_2027=10)]
    totals, sizes = build_commit_index([("1", "1,980", "M"), ("1", "20", "M"), ("2", "5", "L")])
    res = evaluate(rows, WEEKS, totals, sizes, {"A": ("Hạnh", "My Hien")}, RuleConfig())
    assert res[0].commit == 2000 and not res[0].alert and res[0].ms == "Hạnh"
    assert res[1].to_buy == 5 and res[1].size == "L" and res[1].ms == ""
    summary = summarize(res)
    assert summary["items_alerted"] == 1 and summary["total_to_buy"] == 5 and summary["unassigned"] == 1


def test_helpers():
    assert to_number("1,980") == 1980
    assert to_number("") == 0
    assert to_number("-200") == -200
    assert format_week("5.2027") == "5-2027"
    assert format_week("51-2026") == "51-2026"


def test_parse_sheets():
    fc = [
        [""] * 9 + ["51-2026", "52-2026"],
        ["Iman", "Model", "Model Name", "Item", "Item Name", "Code A", "Schema", "Key Figures", "Initial",
         "51.2026", "52.2026", "Total"],
        ["111244", "8527474", "SHORT", "2655053", 'SHORT UK 41"', "", "O", "Planned DO (EHD)", "0", "10", "1,200", "1210"],
        ["", "", "", "", "", "", "", "", "", "", ""],
    ]
    weeks, rows = parse_forecast(fc)
    assert weeks == ["51.2026", "52.2026"]
    assert len(rows) == 1 and rows[0].weekly == [10, 1200]

    totals, sizes, count = parse_commit([["Iman", "Model", "Item", "Sze", "Quality", "Season"],
                                         ["111244", "8495590", "2655053", "XS", "1,980", "SS27"]])
    assert totals == {"2655053": 1980} and sizes == {"2655053": "XS"} and count == 1

    owners = parse_owners([["h"] * 13, ["337020", "SS27", "Giang", "My Hien", "", "111244", "Thương", "Hiep Dang",
                                        "1", "1", "111244", "Thương", "Hiep Dang"]])
    assert owners["111244"] == ("Thương", "Hiep Dang")

    ms, spl = parse_emails([["Merchandiser", "", "", "", "SPL"],
                            ["1", "Giang", "giang@example.com", "", "1", "Hiep Dang", "hiep@example.com"]])
    assert ms == {"Giang": "giang@example.com"} and spl == {"Hiep Dang": "hiep@example.com"}


def _settings(**kw):
    base = dict(is_active=True, send_time="08:00", send_day=4, schedule_mode="monthly_2nd_week", last_sent_at=None)
    base.update(kw)
    return SimpleNamespace(**base)


def test_schedule_second_week_friday():
    from ms_tool.commit_forecast.service import is_due
    assert is_due(_settings(), datetime(2027, 1, 8, 8, 0))        # Fri 8 Jan 2027 = 2nd-week Friday
    assert not is_due(_settings(), datetime(2027, 1, 15, 8, 0))   # 3rd Friday
    assert not is_due(_settings(), datetime(2027, 1, 8, 7, 59))   # before send time
    assert not is_due(_settings(last_sent_at=datetime(2027, 1, 8, 8, 0)), datetime(2027, 1, 8, 9, 0))
    assert is_due(_settings(schedule_mode="weekly"), datetime(2027, 1, 15, 8, 0))
    assert not is_due(_settings(is_active=False), datetime(2027, 1, 8, 8, 0))
