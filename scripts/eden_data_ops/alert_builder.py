"""Build DingTalk alert messages from analysis results.

Supports two input formats:
  - LLM analysis: SynthesisResult from llm_analyzer
  - Rules analysis: Anomaly list from anomaly_detector (fallback)
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date

from .anomaly_detector import Anomaly, SEVERITY_P0, SEVERITY_P1
from .llm_analyzer import SynthesisResult

logger = logging.getLogger(__name__)


@dataclass
class AlertSummary:
    title: str
    markdown_text: str
    p0_items: list[dict]
    p1_items: list[dict]
    normal_reports: list[str]
    image_report_names: list[str]

    @property
    def has_alerts(self) -> bool:
        return bool(self.p0_items or self.p1_items)


# ── LLM mode ──


def build_alert_from_llm(
    synthesis: SynthesisResult,
    monitored_reports: list[str],
    today: date | None = None,
) -> AlertSummary:
    if today is None:
        today = date.today()

    title = f"[SoulChill 数据巡检] {today.isoformat()}"

    p0 = [f for f in synthesis.key_findings if f.get("severity") == "P0"]
    p1 = [f for f in synthesis.key_findings if f.get("severity") == "P1"]

    md = _format_llm_markdown(title, synthesis, p0, p1)

    return AlertSummary(
        title=title,
        markdown_text=md,
        p0_items=p0,
        p1_items=p1,
        normal_reports=synthesis.normal_reports,
        image_report_names=synthesis.image_reports,
    )


def _format_llm_markdown(
    title: str,
    synthesis: SynthesisResult,
    p0: list[dict],
    p1: list[dict],
) -> str:
    lines = []

    if synthesis.executive_summary:
        lines.append(f"**概览**：{synthesis.executive_summary}")
        lines.append("")

    if p0:
        lines.append(f"**P0 异常 ({len(p0)}项):**")
        for f in p0:
            lines.append(f"- **{f.get('title', '')}**")
            if f.get("detail"):
                lines.append(f"  {f['detail']}")
            if f.get("cross_validation"):
                lines.append(f"  📊 交叉验证: {f['cross_validation']}")
            if f.get("related_changes"):
                lines.append(f"  🔗 关联变更: {f['related_changes']}")
            if f.get("recommended_action"):
                lines.append(f"  → {f['recommended_action']}")
        lines.append("")

    if p1:
        lines.append(f"**P1 关注 ({len(p1)}项):**")
        for f in p1:
            lines.append(f"- **{f.get('title', '')}**")
            if f.get("detail"):
                lines.append(f"  {f['detail']}")
            if f.get("cross_validation"):
                lines.append(f"  📊 交叉验证: {f['cross_validation']}")
            if f.get("related_changes"):
                lines.append(f"  🔗 关联变更: {f['related_changes']}")
        lines.append("")

    if not p0 and not p1:
        lines.append("所有报表指标正常，无异常。")
        lines.append("")

    if synthesis.co_trends:
        lines.append(f"**协同走势 ({len(synthesis.co_trends)}项):**")
        for ct in synthesis.co_trends:
            reports = ", ".join(ct.get("reports", []))
            lines.append(f"- 🔄 {ct.get('pattern', '')}")
            if ct.get("hypothesis"):
                lines.append(f"  → 可能原因: {ct['hypothesis']}")
        lines.append("")

    if synthesis.normal_reports:
        normal_str = ", ".join(synthesis.normal_reports[:10])
        suffix = f" 等{len(synthesis.normal_reports)}项" if len(synthesis.normal_reports) > 10 else ""
        lines.append(f"**全部正常 ({len(synthesis.normal_reports)}项):** {normal_str}{suffix}")
        lines.append("")

    return "\n".join(lines)


# ── Rules mode (fallback) ──


def build_alert_from_rules(
    all_anomalies: list[Anomaly],
    monitored_reports: list[str],
    today: date | None = None,
) -> AlertSummary:
    if today is None:
        today = date.today()

    title = f"[SoulChill 数据巡检] {today.isoformat()}"

    p0_anomalies = [a for a in all_anomalies if a.severity == SEVERITY_P0]
    p1_anomalies = [a for a in all_anomalies if a.severity == SEVERITY_P1]

    # Deduplicate
    seen: set[tuple[str, str, str]] = set()
    deduped_p0: list[Anomaly] = []
    for a in p0_anomalies:
        key = (a.report_label, a.dimension, a.field_name)
        if key not in seen:
            seen.add(key)
            deduped_p0.append(a)

    deduped_p1: list[Anomaly] = []
    for a in p1_anomalies:
        key = (a.report_label, a.dimension, a.field_name)
        if key not in seen:
            seen.add(key)
            deduped_p1.append(a)

    alerted_labels = {a.report_label for a in all_anomalies}
    normal_labels = [r for r in monitored_reports if r not in alerted_labels]
    image_reports = list({a.report_label for a in deduped_p0})

    p0_items = [
        {"title": f"{a.report_label}-{a.dimension}: {a.field_name} {a.detail}",
         "severity": "P0", "detail": a.detail, "affected_reports": [a.report_label]}
        for a in deduped_p0
    ]
    p1_items = [
        {"title": f"{a.report_label}-{a.dimension}: {a.field_name} {a.detail}",
         "severity": "P1", "detail": a.detail, "affected_reports": [a.report_label]}
        for a in deduped_p1
    ]

    md = _format_rules_markdown(title, deduped_p0, deduped_p1, normal_labels)

    return AlertSummary(
        title=title,
        markdown_text=md,
        p0_items=p0_items,
        p1_items=p1_items,
        normal_reports=normal_labels,
        image_report_names=image_reports,
    )


def _format_rules_markdown(
    title: str,
    p0: list[Anomaly],
    p1: list[Anomaly],
    normal: list[str],
) -> str:
    lines = []

    if p0:
        lines.append(f"**P0 异常 ({len(p0)}项):**")
        for a in p0:
            dim_str = f"-{a.dimension}" if a.dimension != "整体" else ""
            lines.append(f"- {a.report_label}{dim_str}: {a.field_name} {a.detail}")
        lines.append("")

    if p1:
        lines.append(f"**P1 关注 ({len(p1)}项):**")
        for a in p1:
            dim_str = f"-{a.dimension}" if a.dimension != "整体" else ""
            lines.append(f"- {a.report_label}{dim_str}: {a.field_name} {a.detail}")
        lines.append("")

    if not p0 and not p1:
        lines.append("所有报表指标正常，无异常。")
        lines.append("")

    if normal:
        normal_str = ", ".join(normal[:10])
        suffix = f" 等{len(normal)}项" if len(normal) > 10 else ""
        lines.append(f"**全部正常 ({len(normal)}项):** {normal_str}{suffix}")
        lines.append("")

    return "\n".join(lines)
