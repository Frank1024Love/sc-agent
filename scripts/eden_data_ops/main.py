"""SoulChill data ops monitoring — daily patrol entry point.

Supports two analysis modes:
  - llm:   LLM-powered intelligent analysis (default)
  - rules: Rule-based anomaly detection (fallback)
"""

from __future__ import annotations

import logging
import re
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, timedelta
from pathlib import Path

import yaml
from openai import OpenAI

from .eden_client import EdenClient
from .anomaly_detector import Anomaly, ThresholdConfig, detect_anomalies
from .llm_analyzer import (
    LLMConfig,
    ReportAnalysis,
    SynthesisResult,
    analyze_report,
    synthesize_reports,
)
from .context_collector import collect_context
from .code_tracer import enrich_context
from .agent_analyzer import run_agent_synthesis
from .alert_builder import build_alert_from_llm, build_alert_from_rules, AlertSummary

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s - %(message)s",
)
logger = logging.getLogger(__name__)

CONFIG_PATH = Path(__file__).parent / "config.yaml"

DIMENSION_LABELS = {
    "ar": "阿语区",
    "tr": "土语区",
    "ios": "iOS",
    "android": "Android",
}


def load_config(path: Path | None = None, override: str | None = None) -> dict:
    cfg_path = path or CONFIG_PATH
    with open(cfg_path, "r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f)
    if override:
        override_path = Path(__file__).parent / override
        if override_path.exists():
            with open(override_path, "r", encoding="utf-8") as f:
                overrides = yaml.safe_load(f) or {}
            cfg.update(overrides)
            logger.info("Config override applied from %s", override)
    return cfg


def _dim_label(val: str) -> str:
    return DIMENSION_LABELS.get(val, val)


def _parse_holidays(holiday_text: str) -> set[str]:
    dates: set[str] = set()
    for match in re.findall(r"\d{4}-\d{2}-\d{2}", holiday_text):
        dates.add(match.replace("-", ""))
    return dates


def _build_dingtalk_cfg(cfg: dict) -> dict:
    return {
        "token": cfg["dingtalk"]["token"],
        "secret": cfg["dingtalk"]["secret"],
    }


def _resolve_auto_dimensions(client: EdenClient, report_name: str) -> list[dict]:
    try:
        info_text = client.report_info(report_name)
        dims = []
        for line in info_text.split("\n"):
            m = re.search(r"条件.*?:\s*(\w+)\s*\(.*?options?:\s*(.+?)\)", line, re.IGNORECASE)
            if m:
                field = m.group(1)
                values = [v.strip() for v in m.group(2).split(",") if v.strip()]
                if values:
                    dims.append({"field": field, "values": values})
        return dims
    except Exception as e:
        logger.warning("Failed to auto-resolve dimensions for %s: %s", report_name, e)
        return []


def _query_with_dimensions(
    client: EdenClient,
    report_cfg: dict,
    days: int,
) -> list[tuple[str, list[dict]]]:
    report_name = report_cfg["name"]
    dimensions = report_cfg.get("dimensions", [])

    if dimensions == "auto":
        dimensions = _resolve_auto_dimensions(client, report_name)
        if not dimensions:
            logger.info("Auto dimensions returned empty for %s, querying overall", report_name)
            dimensions = []

    if not dimensions:
        rows = client.query_report(report_name, days=days)
        return [("整体", rows)]

    results: list[tuple[str, list[dict]]] = []
    overall_rows = client.query_report(report_name, days=days)
    results.append(("整体", overall_rows))

    for dim in dimensions:
        field = dim["field"]
        for val in dim.get("values", []):
            label = _dim_label(val)
            try:
                rows = client.query_report(
                    report_name, days=days, conditions={field: val},
                )
                results.append((label, rows))
            except Exception as e:
                logger.warning("Query %s [%s=%s] failed: %s", report_name, field, val, e)

    return results


def _send_alert_images(
    client: EdenClient,
    image_reports: list[str],
    report_configs: list[dict],
    dingtalk_cfg: dict,
    days: int = 7,
):
    name_to_cfg = {r["label"]: r for r in report_configs}
    sent: set[str] = set()

    for label in image_reports:
        if label in sent:
            continue
        cfg = name_to_cfg.get(label)
        if not cfg:
            continue
        try:
            client.query_report_image(
                cfg["name"], days=days,
                send_dingtalk=True, dingtalk=dingtalk_cfg,
            )
            sent.add(label)
            logger.info("Sent image for %s to DingTalk", label)
        except Exception as e:
            logger.warning("Failed to send image for %s: %s", label, e)


# ── Data collection (shared by both modes) ──


def _query_yoy_data(
    client: EdenClient,
    report_cfg: dict,
    yoy_days: int,
) -> list[tuple[str, list[dict]]]:
    """Query same period last year for year-over-year comparison."""
    report_name = report_cfg["name"]
    today = date.today()
    yoy_end = today.replace(year=today.year - 1)
    yoy_start = yoy_end - timedelta(days=yoy_days)

    try:
        rows = client.query_report(
            report_name, days=yoy_days,
            start_date=yoy_start.strftime("%Y%m%d"),
            end_date=yoy_end.strftime("%Y%m%d"),
        )
        return [("去年同期", rows)]
    except Exception as e:
        logger.debug("YoY query for %s failed (expected for newer reports): %s", report_name, e)
        return []


def _collect_all_data(
    client: EdenClient,
    report_configs: list[dict],
    default_days: int,
    yoy_enabled: bool = False,
    yoy_days: int = 7,
    holiday_info: str = "",
    max_workers: int = 5,
) -> dict[str, list[tuple[str, list[dict]]]]:
    """Query all reports in parallel and return {report_label: [(dim_label, rows), ...]}."""

    def _fetch_one(rcfg: dict) -> tuple[str, list[tuple[str, list[dict]]]]:
        label = rcfg["label"]
        report_name = rcfg["name"]
        days = default_days
        if rcfg.get("frequency") == "monthly":
            days = max(days, 60)

        logger.info("Querying %s (%s) ...", label, report_name)
        try:
            dim_results = _query_with_dimensions(client, rcfg, days)

            if yoy_enabled:
                yoy_data = _query_yoy_data(client, rcfg, yoy_days)
                if yoy_data and yoy_data[0][1]:
                    dim_results.extend(yoy_data)

            if holiday_info:
                dim_results.append(("节假日信息", [{"holidays": holiday_info}]))

            return label, dim_results
        except Exception as e:
            logger.error("Failed to query %s: %s", label, e)
            return label, []

    all_data: dict[str, list[tuple[str, list[dict]]]] = {}
    logger.info("Fetching %d reports (parallel, workers=%d) ...", len(report_configs), max_workers)

    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = {pool.submit(_fetch_one, rcfg): rcfg["label"] for rcfg in report_configs}
        for future in as_completed(futures):
            label, dim_results = future.result()
            all_data[label] = dim_results

    return all_data


def _extract_anomaly_dates(analyses: list[ReportAnalysis]) -> list[date]:
    """Extract unique anomaly dates from Phase 1 findings (recent 7 days only)."""
    date_pattern = re.compile(r"20\d{2}[-/]?\d{2}[-/]?\d{2}")
    today = date.today()
    cutoff = today - timedelta(days=7)
    dates: set[date] = set()

    for a in analyses:
        if a.status != "anomaly":
            continue
        for f in a.findings:
            for text in (f.observation, f.possible_cause):
                for m in date_pattern.findall(text):
                    clean = m.replace("/", "").replace("-", "")
                    try:
                        d = date(int(clean[:4]), int(clean[4:6]), int(clean[6:8]))
                        if cutoff <= d <= today:
                            dates.add(d)
                    except ValueError:
                        continue

    return sorted(dates)


# ── LLM analysis path ──


def _run_llm_analysis(
    all_data: dict[str, list[tuple[str, list[dict]]]],
    cfg: dict,
) -> tuple[SynthesisResult, list[ReportAnalysis]]:
    """Two-phase LLM analysis: data-first, then on-demand context."""
    llm_cfg = LLMConfig(**cfg.get("llm", {}))
    max_workers = llm_cfg.max_workers
    import httpx as _httpx
    oai_client = OpenAI(
        api_key=llm_cfg.api_key,
        base_url=llm_cfg.base_url,
        timeout=_httpx.Timeout(llm_cfg.timeout, connect=10),
    )

    # ── Phase 1: pure data analysis (no context, faster prompts) ──
    skip: list[ReportAnalysis] = []
    tasks: dict[str, list[tuple[str, list[dict]]]] = {}
    for label, dim_data in all_data.items():
        if not dim_data or all(not rows for _, rows in dim_data):
            skip.append(ReportAnalysis(
                report_label=label, status="normal",
                findings=[], normal_summary="无数据",
            ))
        else:
            tasks[label] = dim_data

    logger.info("[Phase 1] Analyzing %d reports (parallel, workers=%d) ...", len(tasks), max_workers)
    results_map: dict[str, ReportAnalysis] = {}

    def _analyze_one(label: str, dim_data: list[tuple[str, list[dict]]]) -> ReportAnalysis:
        return analyze_report(oai_client, llm_cfg, label, dim_data, change_context="")

    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = {
            pool.submit(_analyze_one, label, dim_data): label
            for label, dim_data in tasks.items()
        }
        for future in as_completed(futures):
            label = futures[future]
            try:
                result = future.result()
                results_map[label] = result
                icon = "⚠" if result.status == "anomaly" else "✓"
                logger.info("  %s %s: %d findings", icon, label, len(result.findings))
            except Exception as e:
                logger.error("  ✗ %s failed: %s", label, e)
                results_map[label] = ReportAnalysis(
                    report_label=label, status="error",
                    findings=[], normal_summary=f"分析失败: {e}",
                )

    analyses = list(skip)
    for label in all_data:
        if label in results_map:
            analyses.append(results_map[label])

    # ── Phase 2: Agent synthesis (autonomous tool calling) ──
    anomaly_count = sum(1 for a in analyses if a.status == "anomaly")
    logger.info("[Phase 2] Agent synthesis: %d anomaly reports, %d normal ...",
                anomaly_count, len(analyses) - anomaly_count)

    synthesis = run_agent_synthesis(
        oai_client, llm_cfg, analyses,
        all_data=all_data,
        cfg=cfg,
    )

    return synthesis, analyses


# ── Rules-based fallback path ──


def _run_rules_analysis(
    all_data: dict[str, list[tuple[str, list[dict]]]],
    cfg: dict,
    holidays: set[str],
) -> list[Anomaly]:
    """Run rule-based anomaly detection as fallback."""
    thresholds = ThresholdConfig(**cfg.get("thresholds", {}))
    report_configs = cfg.get("reports", [])
    label_to_cfg = {r["label"]: r for r in report_configs}
    all_anomalies: list[Anomaly] = []

    for label, dim_data in all_data.items():
        rcfg = label_to_cfg.get(label, {})
        alert_fields = rcfg.get("alert_fields", "all")

        for dim_label, rows in dim_data:
            if not rows:
                continue
            anomalies = detect_anomalies(
                rows,
                report_label=label,
                dimension_label=dim_label,
                alert_fields=alert_fields,
                holidays=holidays,
                thresholds=thresholds,
            )
            all_anomalies.extend(anomalies)

    return all_anomalies


# ── Main entry ──


def run(config_path: Path | None = None, dry_run: bool = False, config_override: str | None = None):
    cfg = load_config(config_path, override=config_override)
    default_days = cfg.get("default_days", 14)
    report_configs: list[dict] = cfg.get("reports", [])
    dingtalk_cfg = _build_dingtalk_cfg(cfg)
    analysis_mode = cfg.get("analysis_mode", "llm")

    client = EdenClient(
        api_key=cfg["eden"]["api_key"],
        base_url=cfg["eden"].get("base_url", "http://eden-mcp-v2.mcp-infai.momo.com/"),
        timeout=cfg["eden"].get("timeout", 120),
    )

    today = date.today()

    # 1. Collect holiday info
    holiday_info = ""
    try:
        start = (today - timedelta(days=default_days)).isoformat()
        end = today.isoformat()
        countries = cfg.get("holiday_countries", ["CN", "TR", "EG", "SA"])
        holiday_info = client.get_holidays(start, end, countries)
    except Exception:
        pass

    # 2. Collect all report data
    yoy_enabled = cfg.get("yoy_enabled", False)
    yoy_days = cfg.get("yoy_days", 7)
    all_data = _collect_all_data(
        client, report_configs, default_days,
        yoy_enabled=yoy_enabled, yoy_days=yoy_days,
        holiday_info=holiday_info,
    )
    monitored_labels = list(all_data.keys())

    # 3. Analyze (two-phase: data first, then on-demand context)
    alert: AlertSummary

    if analysis_mode == "llm":
        try:
            synthesis, analyses = _run_llm_analysis(all_data, cfg)
            alert = build_alert_from_llm(synthesis, monitored_labels, today)
            logger.info(
                "LLM patrol complete — P0: %d, P1: %d, Normal: %d",
                len(alert.p0_items), len(alert.p1_items), len(alert.normal_reports),
            )
        except Exception as e:
            logger.error("LLM analysis failed, falling back to rules: %s", e)
            analysis_mode = "rules"

    if analysis_mode == "rules":
        # Fetch holidays for rule-based mode
        holidays: set[str] = set()
        try:
            start = (today - timedelta(days=30)).isoformat()
            end = today.isoformat()
            countries = cfg.get("holiday_countries", ["CN", "TR", "EG", "SA"])
            holiday_text = client.get_holidays(start, end, countries)
            holidays = _parse_holidays(holiday_text)
        except Exception:
            pass

        all_anomalies = _run_rules_analysis(all_data, cfg, holidays)
        alert = build_alert_from_rules(all_anomalies, monitored_labels, today)
        logger.info(
            "Rules patrol complete — P0: %d, P1: %d, Normal: %d",
            len(alert.p0_items), len(alert.p1_items), len(alert.normal_reports),
        )

    # 4. Output
    if dry_run:
        print("\n" + alert.markdown_text)
        return alert

    # 5. Send text summary
    try:
        client.send_dingtalk(
            dingtalk=dingtalk_cfg,
            title=alert.title,
            text=alert.markdown_text,
            text_only=True,
        )
        logger.info("DingTalk text alert sent")
    except Exception as e:
        logger.error("Failed to send DingTalk text: %s", e)

    return alert


def main():
    dry_run = "--dry-run" in sys.argv
    config_override = None
    for arg in sys.argv:
        if arg.startswith("--config-override="):
            config_override = arg.split("=", 1)[1]
    run(dry_run=dry_run, config_override=config_override)


if __name__ == "__main__":
    main()
