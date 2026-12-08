"""LLM-powered data analysis engine using MoAI API (OpenAI-compatible)."""

from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass, field
from typing import Any

import httpx
from openai import OpenAI

logger = logging.getLogger(__name__)

SYSTEM_PROMPT_PER_REPORT = """你是 SoulChill（海外社交娱乐 App）的资深数据分析师。
你的任务是分析一份报表的近期数据，识别异常和趋势变化。

分析原则：
1. 不同指标的「正常波动范围」不同——留存率波动 2% 可能很严重，但充值金额波动 20% 可能是正常的（活动/节假日/大R影响）
2. 关注「持续趋势」而非「单日波动」——连续多天的同方向变化比单日跳动更值得关注
3. 前瞻性留存指标（如 retain1/retain6/retain13 = 次留/6留/13留）在最近 1-13 天为 0 是正常的（需要未来数据回填），不要报为异常
4. 同理，reten_*_day1/day3/day7 等留存指标最近几天为 0 也是正常的
5. 「环比」类字段（如「流水环比」「收入环比」）本身就是百分比变化值，其自身的波动不等于异常
6. 重点关注：a) 核心业务指标（DAU/充值/消费/送礼金额）b) 异常归零 c) 持续下滑趋势 d) 跨维度对比中的异常维度
7. 月报表用月度视角分析，不要用日维度套用

多维度时间对比（数据中已包含 45 天，覆盖多个对比周期）：
- 周同比：对比本周 vs 上周同天（如本周一 vs 上周一）
- 月同比：对比本月初 vs 上月初同日（如 7月3日 vs 6月3日）
- 如果提供了去年同期数据（标注为「去年同期」），进行年同比
- 如果提供了节假日信息，需考虑节假日对数据的影响（节假日波动不算异常）
- 注意区分「周末效应」vs「真异常」——许多指标在周末自然下降

变更上下文关联（如果提供了变更信息）：
- 发现异常后，检查异常时间点附近是否有发布或配置变更
- 不要仅凭时间接近就判定因果关系——需要分析变更内容是否可能影响该指标
- 例如：user-web 发布不太可能影响充值金额，但 pay 相关 API 的发布可能影响
- 配置变更要看 configKey 是否与异常指标相关

字段名翻译（重要）：
- 输出中**禁止直接使用英文字段名**，必须翻译为中文业务含义
- 常见字段翻译：uv→日活用户数, or_uv→自然量用户数, or_rate→自然量占比, retain1→次日留存, retain6→7日留存, retain13→14日留存, retain29→30日留存, retain59→60日留存
- 其他字段根据字面意思推断中文含义（如 recharge_amount→充值金额, consume_amount→消费金额, gift_amount→送礼金额, active_room_num→活跃房间数, broadcast_room_num→开播房间数）
- 如果无法确定含义，保留原名并加括号标注

输出格式（严格 JSON）：
```json
{
  "report": "报表中文名",
  "status": "anomaly" 或 "normal",
  "findings": [
    {
      "dimension": "维度名（如「土语区」「iOS」）或「整体」",
      "fields": ["中文字段名"],
      "observation": "用一句话描述发现（要具体，含数据，用中文字段名）",
      "severity": "P0"（需要立即关注）或 "P1"（需要跟踪观察）,
      "possible_cause": "可能原因推测（如与变更相关需说明具体变更）"
    }
  ],
  "normal_summary": "对正常部分的一句话概括"
}
```

只输出 JSON，不要输出其他内容。如果所有指标正常，status 为 "normal"，findings 为空数组。
合并关联性强的异常为同一个 finding（如「土语区充值金额和充值人数同步上升」），不要逐字段拆分。"""

SYSTEM_PROMPT_SYNTHESIS = """你是 SoulChill（海外社交娱乐 App）的数据运营负责人。
你需要将多个报表的分析结果综合起来，并通过交叉验证产出一份高质量的巡检报告。

## 核心方法论：跨报表交叉验证

你会收到「各报表分析结果」和「各报表关键指标原始数据」。你必须利用原始数据进行跨报表交叉验证，而非仅汇总各报表的独立结论。

交叉验证思路（自行发现关联，以下仅为示例）：
- 资金一致性：充值↓ → 消费是否也↓？送礼是否↓？如果只有充值↓ 但消费/送礼正常 → 可能是支付渠道问题而非用户行为变化
- 用户行为链：DAU↓ → 进房人数是否↓？房间数是否↓？如果 DAU 正常但进房↓ → 可能是功能入口问题
- 供需平衡：主播数↓ → 房间数/送礼是否受影响？如果主播↓ 但送礼稳定 → 可能集中在头部主播
- 成本收入比：免费下发↑ → 是否带来 DAU/充值的对应提升？如果没有 → 成本可能无效
- 数据质量互验：某报表指标异常 → 其他覆盖同一指标的报表是否也异常？如果只有一个报表异常 → 可能是数据采集/ETL 问题
- 注意发现非直觉的关联：某个看似无关的功能变更（如 push 策略调整）可能影响进房率或充值

验证结论必须用具体数据支撑，例如：
- "充值报表显示 7/4 充值金额降至 X，同日消费报表消费金额降至 Y，送礼报表送礼金额降至 Z，三者同步下降约 N%，指向整体高价值用户活跃度下降"
- "充值报表显示 7/4 充值金额降至 X，但消费报表消费金额保持 Y 水平稳定，两者矛盾，充值异常更可能是支付渠道问题"

## 协同走势与隐性关联分析

除了显而易见的因果关联，你必须主动寻找「同一时间段内走势一致但无明显业务因果」的指标组合：
- 扫描所有报表的时序数据，找出在相同日期出现「同涨/同跌/同拐点」的指标对
- 这些协同变化可能揭示：隐藏的共同上游依赖（如同一数据管道故障）、未知的业务耦合、外部事件影响
- 示例：push 报表的到达率突降 + 日留存报表的注册率突升 → 看似无关，但可能都受到同一客户端版本更新的影响
- 即使找不到原因，也要在报告中指出这些协同模式，供运营团队后续排查

## 其他分析原则

1. 区分「真异常」和「数据特性」：前瞻留存为 0、环比字段波动大 等是数据特性，不算异常
2. 突出最重要的 2-5 个发现，避免信息过载

变更根因关联：
- 如果提供了变更上下文，分析变更与异常的因果关系
- 不能仅凭时间接近就断定因果——需判断变更内容是否逻辑上会影响异常指标
- 标注关联置信度：「高度相关」/「可能相关」/「无关」

时间维度对比：
- 充分利用周同比和月同比发现周期性规律
- 周末/节假日的自然波动不应被标记为异常

字段名翻译（重要）：
- 输出中**禁止直接使用英文字段名**，必须翻译为中文业务含义
- 例如：or_rate→自然量占比, or_uv→自然量用户数, uv→日活用户数, retain1→次日留存, recharge_amount→充值金额
- 如果无法确定含义，保留原名并加括号标注

输出格式（严格 JSON）：
```json
{
  "executive_summary": "一段话概括今日数据全貌（2-3句话）",
  "key_findings": [
    {
      "title": "发现标题（一句话）",
      "severity": "P0" 或 "P1",
      "detail": "详细描述，包含具体数据、涉及的报表/维度、交叉验证结论",
      "cross_validation": "交叉验证说明：哪些报表的数据互相印证或矛盾",
      "affected_reports": ["报表名1", "报表名2"],
      "related_changes": "关联的变更事件（若有），含置信度",
      "recommended_action": "建议操作"
    }
  ],
  "co_trends": [
    {
      "pattern": "描述协同走势（如：指标A和指标B在X日同时拐点下降）",
      "reports": ["涉及的报表名"],
      "hypothesis": "可能的共同原因或需要排查的方向"
    }
  ],
  "normal_reports": ["正常报表名列表"],
  "image_reports": ["建议附图的报表名列表（有P0异常的）"]
}
```

只输出 JSON，不要输出其他内容。key_findings 最多 10 条，优先 P0。co_trends 列出 0-5 条协同走势。"""


@dataclass
class LLMConfig:
    base_url: str = "http://api-moai.momo.com/api/v1"
    api_key: str = ""
    model: str = "alibaba_alt_1/deepseek-v4-flash-0731"
    max_tokens: int = 4096
    timeout: int = 120
    max_workers: int = 5

    def __post_init__(self):
        if not self.api_key:
            self.api_key = os.getenv("OPENAI_API_KEY", "")


@dataclass
class ReportFinding:
    dimension: str
    fields: list[str]
    observation: str
    severity: str
    possible_cause: str


@dataclass
class ReportAnalysis:
    report_label: str
    status: str  # "anomaly" or "normal"
    findings: list[ReportFinding]
    normal_summary: str


@dataclass
class SynthesisResult:
    executive_summary: str
    key_findings: list[dict]
    normal_reports: list[str]
    image_reports: list[str]
    co_trends: list[dict] = field(default_factory=list)


def _format_data_for_prompt(
    report_label: str,
    dim_data: list[tuple[str, list[dict]]],
) -> str:
    """Format report data into a compact text representation for the LLM."""
    parts = [f"# 报表：{report_label}\n"]

    for dim_label, rows in dim_data:
        if not rows:
            parts.append(f"## {dim_label}：无数据\n")
            continue

        parts.append(f"## {dim_label}（{len(rows)}天数据）")

        # Use first row keys as columns, limit to keep token usage manageable
        cols = list(rows[0].keys())
        if len(cols) > 30:
            cols = cols[:30]
            parts.append(f"（仅展示前 30 列，共 {len(rows[0])} 列）")

        header = " | ".join(str(c) for c in cols)
        parts.append(header)
        parts.append("-" * min(len(header), 120))

        for row in rows:
            vals = [str(row.get(c, ""))[:20] for c in cols]
            parts.append(" | ".join(vals))

        parts.append("")

    return "\n".join(parts)


def _call_llm(
    client: OpenAI,
    model: str,
    system_prompt: str,
    user_prompt: str,
    max_tokens: int = 4096,
) -> str:
    """Call MoAI LLM and return the response text."""
    try:
        resp = client.chat.completions.create(
            model=model,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            max_tokens=max_tokens,
            temperature=0.3,
        )
        return resp.choices[0].message.content or ""
    except Exception as e:
        logger.error("LLM call failed: %s", e)
        raise


def _parse_json_response(text: str) -> dict:
    """Extract JSON from LLM response, handling markdown code blocks."""
    # Try direct parse first
    text = text.strip()
    if text.startswith("{"):
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            pass

    # Try extracting from ```json ... ``` block
    m = re.search(r"```(?:json)?\s*\n?(.*?)\n?```", text, re.DOTALL)
    if m:
        try:
            return json.loads(m.group(1).strip())
        except json.JSONDecodeError:
            pass

    # Last resort: find first { ... } block
    depth = 0
    start = -1
    for i, ch in enumerate(text):
        if ch == "{":
            if depth == 0:
                start = i
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0 and start >= 0:
                try:
                    return json.loads(text[start:i + 1])
                except json.JSONDecodeError:
                    start = -1

    # Try to repair truncated JSON (LLM may exceed max_tokens)
    if start >= 0:
        partial = text[start:]
        for suffix in ['}]}', '"}]}', '"]}', ']}', '}]}}', '"}]}}']:
            try:
                return json.loads(partial + suffix)
            except json.JSONDecodeError:
                continue

    raise ValueError(f"Could not parse JSON from LLM response: {text[:200]}...")


def analyze_report(
    client: OpenAI,
    config: LLMConfig,
    report_label: str,
    dim_data: list[tuple[str, list[dict]]],
    change_context: str = "",
) -> ReportAnalysis:
    """Analyze a single report's data using LLM.

    Args:
        client: OpenAI client instance.
        config: LLM configuration.
        report_label: Chinese name of the report.
        dim_data: list of (dimension_label, rows) from Eden query.
        change_context: optional change context string (Phase 2).

    Returns:
        ReportAnalysis with LLM-generated findings.
    """
    data_text = _format_data_for_prompt(report_label, dim_data)

    user_prompt = f"请分析以下报表数据，识别异常和趋势问题：\n\n{data_text}"
    if change_context:
        user_prompt += f"\n\n## 近期变更上下文\n{change_context}"

    try:
        raw = _call_llm(
            client, config.model,
            SYSTEM_PROMPT_PER_REPORT, user_prompt,
            max_tokens=config.max_tokens,
        )
        parsed = _parse_json_response(raw)

        findings = []
        for f in parsed.get("findings", []):
            findings.append(ReportFinding(
                dimension=f.get("dimension", "整体"),
                fields=f.get("fields", []),
                observation=f.get("observation", ""),
                severity=f.get("severity", "P1"),
                possible_cause=f.get("possible_cause", ""),
            ))

        return ReportAnalysis(
            report_label=report_label,
            status=parsed.get("status", "normal"),
            findings=findings,
            normal_summary=parsed.get("normal_summary", ""),
        )

    except Exception as e:
        logger.error("LLM analysis failed for %s: %s", report_label, e)
        return ReportAnalysis(
            report_label=report_label,
            status="error",
            findings=[],
            normal_summary=f"LLM 分析失败: {e}",
        )


def _build_cross_validation_data(
    all_data: dict[str, list[tuple[str, list[dict]]]],
    recent_days: int = 7,
) -> str:
    """Extract key metrics from all reports for cross-validation.

    Takes the most recent N days of "整体" dimension data from each report,
    producing a compact summary the synthesis LLM can use to cross-reference.
    """
    parts = ["# 各报表关键指标原始数据（近 %d 天，用于交叉验证）\n" % recent_days]

    for label, dim_data in all_data.items():
        overall_rows: list[dict] = []
        for dim_label, rows in dim_data:
            if dim_label == "整体" and rows:
                overall_rows = rows
                break
        if not overall_rows:
            for dim_label, rows in dim_data:
                if rows and dim_label not in ("去年同期", "节假日信息"):
                    overall_rows = rows
                    break

        if not overall_rows:
            continue

        date_keys = [k for k in overall_rows[0] if "date" in k.lower() or "dt" in k.lower() or "day" in k.lower() or "stat_" in k.lower()]
        if date_keys:
            dk = date_keys[0]
            try:
                sorted_rows = sorted(overall_rows, key=lambda r: str(r.get(dk, "")), reverse=True)
            except Exception:
                sorted_rows = overall_rows
        else:
            sorted_rows = overall_rows
        recent = sorted_rows[:recent_days]

        all_cols = list(recent[0].keys()) if recent else []
        skip_prefixes = ("retain", "reten", "or_")
        key_cols = [
            c for c in all_cols
            if not any(c.startswith(p) for p in skip_prefixes)
        ]
        if len(key_cols) > 15:
            key_cols = key_cols[:15]

        parts.append(f"## {label}")
        header = " | ".join(str(c) for c in key_cols)
        parts.append(header)
        parts.append("-" * min(len(header), 100))
        for row in recent:
            vals = [str(row.get(c, ""))[:15] for c in key_cols]
            parts.append(" | ".join(vals))
        parts.append("")

    return "\n".join(parts)


def synthesize_reports(
    client: OpenAI,
    config: LLMConfig,
    analyses: list[ReportAnalysis],
    change_context: str = "",
    all_data: dict[str, list[tuple[str, list[dict]]]] | None = None,
) -> SynthesisResult:
    """Synthesize all per-report analyses into a single comprehensive report.

    Args:
        client: OpenAI client instance.
        config: LLM configuration.
        analyses: list of per-report analysis results.
        change_context: optional change context string.
        all_data: raw report data for cross-validation.

    Returns:
        SynthesisResult with executive summary and key findings.
    """
    anomaly_reports = [a for a in analyses if a.status == "anomaly"]
    normal_reports = [a for a in analyses if a.status == "normal"]
    error_reports = [a for a in analyses if a.status == "error"]

    if not anomaly_reports:
        normal_names = [a.report_label for a in normal_reports]
        return SynthesisResult(
            executive_summary="今日所有报表指标正常，无异常波动。",
            key_findings=[],
            normal_reports=normal_names,
            image_reports=[],
        )

    # Build synthesis input
    parts = ["# 各报表分析结果汇总\n"]
    for a in anomaly_reports:
        parts.append(f"## {a.report_label} — 发现异常")
        for f in a.findings:
            parts.append(f"- [{f.severity}] {f.dimension}: {f.observation}")
            if f.possible_cause:
                parts.append(f"  可能原因: {f.possible_cause}")
        parts.append("")

    if normal_reports:
        names = ", ".join(a.report_label for a in normal_reports)
        parts.append(f"## 正常报表\n{names}\n")

    if error_reports:
        names = ", ".join(a.report_label for a in error_reports)
        parts.append(f"## 分析失败\n{names}\n")

    # Add cross-validation raw data
    if all_data:
        cross_val_text = _build_cross_validation_data(all_data)
        parts.append(cross_val_text)

    user_prompt = "\n".join(parts)
    if change_context:
        user_prompt += f"\n\n# 近期变更上下文\n{change_context}"

    try:
        raw = _call_llm(
            client, config.model,
            SYSTEM_PROMPT_SYNTHESIS, user_prompt,
            max_tokens=min(config.max_tokens * 2, 8192),
        )
        parsed = _parse_json_response(raw)

        return SynthesisResult(
            executive_summary=parsed.get("executive_summary", ""),
            key_findings=parsed.get("key_findings", []),
            normal_reports=parsed.get("normal_reports", [a.report_label for a in normal_reports]),
            image_reports=parsed.get("image_reports", []),
            co_trends=parsed.get("co_trends", []),
        )

    except Exception as e:
        logger.error("LLM synthesis failed: %s", e)
        # Fallback: use per-report findings directly
        key_findings = []
        image_reports = []
        for a in anomaly_reports:
            for f in a.findings:
                key_findings.append({
                    "title": f"{a.report_label}-{f.dimension}: {f.observation}",
                    "severity": f.severity,
                    "detail": f.observation,
                    "affected_reports": [a.report_label],
                    "recommended_action": "请人工确认",
                })
                if f.severity == "P0":
                    image_reports.append(a.report_label)

        return SynthesisResult(
            executive_summary=f"共 {len(anomaly_reports)} 个报表发现异常（LLM 综合分析失败，展示逐报表结果）",
            key_findings=key_findings[:10],
            normal_reports=[a.report_label for a in normal_reports],
            image_reports=list(set(image_reports)),
        )
