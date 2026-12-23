"""Commit vs Forecast alert engine.

Pure functions only (no I/O), so the rule can be unit-tested and reused by
the web page, the email job and the Excel export.

The rule mirrors the original Apps Script ``checkForecastCoverage``:

* The forecast sheet has one column per week. The first week column is the
  current week ``Wn``.
* ``check_weeks`` columns starting at ``start_offset`` are accumulated. The
  first week where the cumulative forecast exceeds the stock commit is the
  "out of stock week". If none exceeds it, the item is covered (``OK``).
* When an item is not covered, ``to_buy = forecast over order_weeks columns
  - commit``.

Default values (start_offset=0, check_weeks=15, order_weeks=21) reproduce the
Apps Script exactly: check Wn..Wn+14, order for Wn..Wn+20.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field, asdict
from typing import Iterable, Optional


@dataclass(frozen=True)
class RuleConfig:
    check_weeks: int = 15
    order_weeks: int = 21
    start_offset: int = 0

    def validate(self) -> "RuleConfig":
        if self.start_offset < 0:
            raise ValueError("start_offset must be >= 0")
        if self.check_weeks < 1:
            raise ValueError("check_weeks must be >= 1")
        if self.order_weeks < self.check_weeks:
            raise ValueError("order_weeks must be >= check_weeks")
        return self


@dataclass
class ForecastRow:
    iman: str
    model: str
    model_name: str
    item: str
    item_name: str
    key_figure: str
    weekly: list[float]


@dataclass
class AlertRow:
    iman: str
    model: str
    model_name: str
    item: str
    item_name: str
    size: str
    key_figure: str
    commit: float
    forecast_check: float
    forecast_order: float
    stockout_week: Optional[str]
    stockout_index: Optional[int]
    to_buy: float
    ms: str = ""
    spl: str = ""
    cumulative: list[float] = field(default_factory=list)
    weekly: list[float] = field(default_factory=list)

    @property
    def alert(self) -> bool:
        return self.stockout_week is not None

    def to_dict(self) -> dict:
        data = asdict(self)
        data["alert"] = self.alert
        return data


_NUMBER_CLEAN = re.compile(r"[,\s]")


def to_number(value) -> float:
    """Parse sheet values such as ``"1,980"``, ``"-200"``, ``""`` or ``None``."""
    if value is None:
        return 0.0
    if isinstance(value, (int, float)):
        return float(value)
    text = _NUMBER_CLEAN.sub("", str(value))
    if not text:
        return 0.0
    try:
        return float(text)
    except ValueError:
        return 0.0


def normalize_key(value) -> str:
    """Normalize codes read from sheets (``"4002654"``, ``4002654.0``)."""
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    text = str(value).strip()
    if re.fullmatch(r"\d+\.0+", text):
        text = text.split(".")[0]
    return text


_WEEK_RE = re.compile(r"^\s*(\d{1,2})\s*[.\-/]\s*(\d{4})\s*$")


def format_week(label: str) -> str:
    """``"5.2027"`` -> ``"5-2027"`` (format used in the alert table)."""
    match = _WEEK_RE.match(str(label))
    if not match:
        return str(label).strip()
    return f"{int(match.group(1))}-{match.group(2)}"


def build_commit_index(rows: Iterable[tuple[str, float, str]]) -> tuple[dict, dict]:
    """Sum commit quantity per item (SUMIF) and keep the first size per item.

    ``rows`` yields ``(item, quantity, size)``.
    """
    totals: dict[str, float] = {}
    sizes: dict[str, str] = {}
    for item, qty, size in rows:
        key = normalize_key(item)
        if not key:
            continue
        totals[key] = totals.get(key, 0.0) + to_number(qty)
        if key not in sizes and size:
            sizes[key] = str(size).strip()
    return totals, sizes


def evaluate_row(row: ForecastRow, commit: float, weeks: list[str], cfg: RuleConfig,
                 size: str = "") -> AlertRow:
    start = cfg.start_offset
    check_end = start + cfg.check_weeks
    order_end = start + cfg.order_weeks
    weekly = row.weekly

    cumulative: list[float] = []
    running = 0.0
    stockout_index: Optional[int] = None
    for idx in range(start, min(order_end, len(weekly))):
        running += weekly[idx]
        cumulative.append(running)
        if stockout_index is None and idx < check_end and running > commit:
            stockout_index = idx

    forecast_check = sum(weekly[start:check_end])
    forecast_order = sum(weekly[start:order_end])
    to_buy = forecast_order - commit if stockout_index is not None else 0.0

    return AlertRow(
        iman=row.iman,
        model=row.model,
        model_name=row.model_name,
        item=row.item,
        item_name=row.item_name,
        size=size,
        key_figure=row.key_figure,
        commit=commit,
        forecast_check=forecast_check,
        forecast_order=forecast_order,
        stockout_week=format_week(weeks[stockout_index]) if stockout_index is not None else None,
        stockout_index=stockout_index,
        to_buy=to_buy,
        cumulative=cumulative,
        weekly=list(weekly[start:order_end]),
    )


def evaluate(forecast_rows: list[ForecastRow], weeks: list[str], commit_totals: dict,
             commit_sizes: dict, owners: dict, cfg: RuleConfig) -> list[AlertRow]:
    """Evaluate every forecast row. ``owners`` maps Iman -> (MS, SPL)."""
    cfg.validate()
    results = []
    for row in forecast_rows:
        commit = commit_totals.get(row.item, 0.0)
        res = evaluate_row(row, commit, weeks, cfg, size=commit_sizes.get(row.item, ""))
        ms, spl = owners.get(row.iman, ("", ""))
        res.ms, res.spl = ms, spl
        results.append(res)
    return results


def summarize(rows: list[AlertRow], current_index: int = 0) -> dict:
    alerts = [r for r in rows if r.alert and r.to_buy > 0]
    urgent = [r for r in alerts if r.stockout_index is not None and r.stockout_index <= current_index]
    return {
        "items_checked": len(rows),
        "items_alerted": len(alerts),
        "items_urgent": len(urgent),
        "total_to_buy": sum(r.to_buy for r in alerts),
        "imans_alerted": len({r.iman for r in alerts}),
        "unassigned": len([r for r in alerts if not r.ms and not r.spl]),
    }
