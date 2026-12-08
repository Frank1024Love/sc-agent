"""Anomaly detection engine for Eden report data."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import datetime

logger = logging.getLogger(__name__)

SEVERITY_P0 = "P0"
SEVERITY_P1 = "P1"


@dataclass
class Anomaly:
    report_label: str
    dimension: str          # e.g. "阿语区" or "整体"
    field_name: str
    anomaly_type: str       # daily_change / weekly_change / trend_decline / zero_value
    severity: str           # P0 / P1
    detail: str             # human-readable description
    current_value: float = 0.0
    change_pct: float | None = None


@dataclass
class ThresholdConfig:
    daily_change_pct: float = 20.0
    weekly_change_pct: float = 15.0
    trend_decline_days: int = 3
    zero_value_alert: bool = True


def _parse_numeric(val: str | int | float | None) -> float | None:
    """Try to parse a value as float, handling string numbers and percentages."""
    if val is None:
        return None
    if isinstance(val, (int, float)):
        return float(val)
    if isinstance(val, str):
        cleaned = val.replace(",", "").replace("%", "").strip()
        if not cleaned or cleaned in ("_NONE", "N/A", "-", "null", "None"):
            return None
        try:
            return float(cleaned)
        except ValueError:
            return None
    return None


def _is_holiday(date_str: str, holidays: set[str]) -> bool:
    """Check if a date string (YYYYMMDD or YYYY-MM-DD) falls on a holiday."""
    normalized = date_str.replace("-", "")[:8]
    return normalized in holidays


def _detect_date_field(rows: list[dict]) -> str | None:
    """Heuristically find the date field in the data."""
    candidates = ["stat_date", "p_day", "partition_date", "col24", "日期"]
    if not rows:
        return None
    keys = set(rows[0].keys())
    for c in candidates:
        if c in keys:
            return c
    for k in keys:
        if "date" in k.lower() or "day" in k.lower():
            return k
    return None


def _normalize_date(val: str | int) -> str:
    """Normalize date to YYYYMMDD format."""
    s = str(val).replace("-", "")[:8]
    return s


def _extract_numeric_fields(rows: list[dict], alert_fields: list[str] | str) -> list[str]:
    """Find all numeric fields in the data that should be monitored."""
    if not rows:
        return []

    sample = rows[0]
    date_field = _detect_date_field(rows)
    skip_fields = {date_field} if date_field else set()
    # skip obvious non-metric fields
    skip_patterns = re.compile(r"(region|country|os|sex|大区|国家|性别|系统|app|包名|package|渠道)", re.IGNORECASE)

    numeric_fields = []
    for key, val in sample.items():
        if key in skip_fields:
            continue
        if skip_patterns.search(key):
            continue
        if _parse_numeric(val) is not None:
            numeric_fields.append(key)

    if isinstance(alert_fields, list):
        target_set = set(alert_fields)
        return [f for f in numeric_fields if f in target_set]

    return numeric_fields


def detect_anomalies(
    rows: list[dict],
    *,
    report_label: str,
    dimension_label: str = "整体",
    alert_fields: list[str] | str = "all",
    holidays: set[str] | None = None,
    thresholds: ThresholdConfig | None = None,
) -> list[Anomaly]:
    """Run anomaly detection on a single report's time-series data.

    Args:
        rows: list of dicts, one per day, sorted by date ascending ideally.
        report_label: human-readable report name.
        dimension_label: which dimension slice this data represents.
        alert_fields: "all" or list of specific field names to monitor.
        holidays: set of YYYYMMDD strings that are holidays.
        thresholds: detection threshold configuration.

    Returns:
        List of detected anomalies.
    """
    if thresholds is None:
        thresholds = ThresholdConfig()
    if holidays is None:
        holidays = set()
    if not rows:
        return []

    date_field = _detect_date_field(rows)
    if not date_field:
        logger.warning("Cannot find date field for %s, skipping anomaly detection", report_label)
        return []

    # Sort rows by date
    try:
        sorted_rows = sorted(rows, key=lambda r: _normalize_date(str(r.get(date_field, "0"))))
    except Exception:
        sorted_rows = rows

    numeric_fields = _extract_numeric_fields(sorted_rows, alert_fields)
    if not numeric_fields:
        return []

    # Build time series per field: {field: [(date_str, value), ...]}
    series: dict[str, list[tuple[str, float]]] = {f: [] for f in numeric_fields}
    for row in sorted_rows:
        date_val = _normalize_date(str(row.get(date_field, "")))
        for f in numeric_fields:
            v = _parse_numeric(row.get(f))
            if v is not None:
                series[f].append((date_val, v))

    anomalies: list[Anomaly] = []

    for fname, ts in series.items():
        if len(ts) < 2:
            continue

        # Rule 1: Daily change (last day vs second-to-last)
        last_date, last_val = ts[-1]
        prev_date, prev_val = ts[-2]

        if prev_val != 0:
            daily_pct = ((last_val - prev_val) / abs(prev_val)) * 100
            is_last_holiday = _is_holiday(last_date, holidays)

            if abs(daily_pct) > thresholds.daily_change_pct and not is_last_holiday:
                direction = "上升" if daily_pct > 0 else "下降"
                anomalies.append(Anomaly(
                    report_label=report_label,
                    dimension=dimension_label,
                    field_name=fname,
                    anomaly_type="daily_change",
                    severity=SEVERITY_P1,
                    detail=f"日环比 {direction} {abs(daily_pct):.1f}%",
                    current_value=last_val,
                    change_pct=daily_pct,
                ))

        # Rule 4: Zero value when historically non-zero
        if thresholds.zero_value_alert and last_val == 0:
            non_zero_count = sum(1 for _, v in ts[:-1] if v != 0)
            if non_zero_count >= 3:
                anomalies.append(Anomaly(
                    report_label=report_label,
                    dimension=dimension_label,
                    field_name=fname,
                    anomaly_type="zero_value",
                    severity=SEVERITY_P0,
                    detail="指标为 0（历史非 0）",
                    current_value=0,
                ))

        if len(ts) < 7:
            continue

        # Rule 2: Weekly change (recent 7-day avg vs prior 7-day avg)
        if len(ts) >= 14:
            recent_vals = [v for _, v in ts[-7:]]
            prior_vals = [v for _, v in ts[-14:-7]]
            recent_avg = sum(recent_vals) / len(recent_vals)
            prior_avg = sum(prior_vals) / len(prior_vals)

            if prior_avg != 0:
                weekly_pct = ((recent_avg - prior_avg) / abs(prior_avg)) * 100
                if abs(weekly_pct) > thresholds.weekly_change_pct:
                    direction = "上升" if weekly_pct > 0 else "下降"
                    anomalies.append(Anomaly(
                        report_label=report_label,
                        dimension=dimension_label,
                        field_name=fname,
                        anomaly_type="weekly_change",
                        severity=SEVERITY_P0,
                        detail=f"周环比 {direction} {abs(weekly_pct):.1f}%",
                        current_value=recent_avg,
                        change_pct=weekly_pct,
                    ))

        # Rule 3: Trend decline -- last N days all below 7-day moving average
        n = thresholds.trend_decline_days
        if len(ts) >= 7 + n:
            ma7 = sum(v for _, v in ts[-(7 + n):-n]) / 7
            if ma7 != 0:
                all_below = all(v < ma7 for _, v in ts[-n:])
                if all_below:
                    last_pct = ((ts[-1][1] - ma7) / abs(ma7)) * 100
                    anomalies.append(Anomaly(
                        report_label=report_label,
                        dimension=dimension_label,
                        field_name=fname,
                        anomaly_type="trend_decline",
                        severity=SEVERITY_P1,
                        detail=f"连续 {n} 天低于 7 日均线 ({last_pct:+.1f}%)",
                        current_value=ts[-1][1],
                        change_pct=last_pct,
                    ))

    return anomalies
