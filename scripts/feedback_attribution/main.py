"""每周用户反馈归因报告生成器。

拉取周期内的 👍/👎 反馈，对每条 👎 结合该轮完整执行轨迹做一次 LLM 根因归因，
按 stage 聚类后写入自包含的周度报告（feedback_reports 表），供 TeamLens
管理员页面查看与决策。报告内嵌问题摘要与归因全文，不依赖原始 turn 存活。

用法（仓库根目录）:
    python -m scripts.feedback_attribution.main [--dry-run] [--since 2026-08-24] [--until 2026-08-31]

生产由 PM2 调度（ecosystem.config.cjs 的 sc-agent-feedback-report，每周一 08:00）。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import re
from collections import Counter
from datetime import date, datetime, timedelta

from agent.chat_history import get_conversation, list_feedback, list_reports, save_report


def _build_llm():
    """Lazy import keeps the script (and its tests) free of langchain at module load."""
    from agent.model_router import FAST_MODEL, get_llm

    return get_llm(model_name=FAST_MODEL, temperature=0, max_tokens=1200)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s - %(message)s",
)
logger = logging.getLogger("feedback_attribution")

MAX_ATTRIBUTIONS_DEFAULT = 40
QUESTION_SNIPPET_CHARS = 300
ANSWER_SNIPPET_CHARS = 2500

STAGES = (
    "检索缺失",
    "证据质量",
    "模型路由",
    "评估器漏判",
    "技能缺失",
    "路由规则",
    "提示词",
    "数据过时",
    "其他",
)
_STAGE_SLUGS = {
    "检索缺失": "retrieval_missing",
    "证据质量": "evidence_quality",
    "模型路由": "model_routing",
    "评估器漏判": "evaluator_miss",
    "技能缺失": "skill_gap",
    "路由规则": "routing_rules",
    "提示词": "prompting",
    "数据过时": "stale_data",
    "其他": "other",
}
_CONTEXT_EVENT_TYPES = {
    "retrieval_coverage",
    "model_route",
    "answer_quality",
    "answer_quality_rewrite",
    "grounding_review",
    "execution_guard",
    "security_warn",
    "tool_end",
}


def _extract_json(text: str) -> dict:
    content = (text or "").strip()
    match = re.search(r"```(?:json)?\s*(\{.*\})\s*```", content, re.DOTALL | re.IGNORECASE)
    if match:
        content = match.group(1)
    else:
        start, end = content.find("{"), content.rfind("}")
        if start >= 0 and end > start:
            content = content[start:end + 1]
    value = json.loads(content)
    if not isinstance(value, dict):
        raise ValueError("attribution result must be an object")
    return value


def default_period() -> tuple[datetime, datetime]:
    """上一个自然周（本地时区，周一 00:00 至本周一 00:00）。"""
    now = datetime.now().astimezone()
    this_monday = (now - timedelta(days=now.weekday())).replace(
        hour=0, minute=0, second=0, microsecond=0,
    )
    return this_monday - timedelta(days=7), this_monday


def report_id_for(period_start: datetime) -> str:
    iso_year, iso_week, _ = period_start.isocalendar()
    return f"{iso_year}-W{iso_week:02d}"


def _compact_turn_context(turn: dict) -> dict:
    """从持久化 turn 中提取归因所需的过程信号（保持紧凑）。"""
    events_summary: list[dict] = []
    for event in turn.get("execution_events", []):
        etype = event.get("type")
        if etype not in _CONTEXT_EVENT_TYPES:
            continue
        if etype == "tool_end":
            if event.get("status") == "failed" or event.get("error"):
                events_summary.append({
                    "type": "tool_failed",
                    "tool": event.get("tool_name") or event.get("item_id") or "",
                    "error": str(event.get("error") or "")[:200],
                })
            continue
        compact = {"type": etype}
        for key in (
            "coverage_score", "missing_sources", "missing_questions", "answered_questions",
            "enough_to_answer", "model", "model_id", "reason", "phase",
            "needs_rewrite", "unanswered", "partial",
            "unsupported_claims", "fallback_reason", "message",
        ):
            if key in event:
                value = event[key]
                if isinstance(value, str):
                    value = value[:200]
                compact[key] = value
        events_summary.append(compact)
    return {
        "question": (turn.get("question") or "")[:QUESTION_SNIPPET_CHARS],
        "answer": (turn.get("answer") or "")[:ANSWER_SNIPPET_CHARS],
        "metrics": turn.get("metrics") or {},
        "process_signals": events_summary[:60],
    }


_ATTRIBUTION_PROMPT = """你是 SC Agent 的质量归因分析器。用户对下面这轮回答给出了负面反馈，请结合该轮的执行过程信号，判断根因属于哪个环节，并给出可执行的改进建议。只输出严格 JSON。

根因环节（stage）只能取以下之一：
- 检索缺失：需要的信息根本没有被检索到（coverage 低、missing_sources/missing_questions 非空、工具失败）
- 证据质量：检索到了证据但证据本身错误/过时/不相关
- 模型路由：任务复杂度超出所用模型档位，或路由决策原因与实际不符
- 评估器漏判：answer_quality/grounding_review 判定通过，但用户指出答案确实有错
- 技能缺失：缺少对应领域的 Skill/执行指南，agent 不知道正确的排查或回答方法
- 路由规则：仓库路由/工具路由把请求导向了错误的仓库或工具集
- 提示词：系统提示或回答风格要求导致的问题（答非所问、格式、深度不当）
- 数据过时：答案依据的数据源（代码/配置/文档/项管数据）本身已过期
- 其他：以上都不符合

用户反馈原因标签：{reasons}
用户补充评论：{comment}

该轮执行上下文（JSON）：
{context}

输出：
{{
  "stage": "上述环节之一",
  "confidence": 0.0到1.0之间的小数,
  "analysis": "120字以内的根因分析，引用过程信号中的具体事实",
  "suggestion": "80字以内的具体改进建议（改哪个环节、怎么改）"
}}"""


async def _attribute_one(llm, feedback: dict, turn: dict | None) -> dict:
    base = {
        "thread_id": feedback.get("thread_id", ""),
        "run_id": feedback.get("run_id", ""),
        "question": "",
        "reasons": feedback.get("reasons") or [],
        "comment": feedback.get("comment") or "",
        "user_name": feedback.get("user_name") or "",
        "created_at": feedback.get("updated_at"),
    }
    if turn is None:
        return {
            **base,
            "stage": "其他",
            "confidence": 0.3,
            "analysis": "原始对话轮次已被清理或不存在，无法回放执行过程做精确归因。",
            "suggestion": "仅能依据用户标签判断；如反复出现可考虑延长反馈关联数据的保留期。",
            "attribution_fallback": True,
        }
    context = _compact_turn_context(turn)
    base["question"] = context["question"]
    prompt = _ATTRIBUTION_PROMPT.format(
        reasons="、".join(base["reasons"]) or "（未选择标签）",
        comment=base["comment"] or "（无）",
        context=json.dumps(context, ensure_ascii=False)[:12000],
    )
    try:
        response = await asyncio.wait_for(
            llm.ainvoke([
                {"role": "system", "content": "你是严格的质量归因分析器，只输出 JSON。"},
                {"role": "user", "content": prompt},
            ]),
            timeout=45.0,
        )
        raw = _extract_json(str(getattr(response, "content", "") or ""))
        stage = str(raw.get("stage") or "").strip()
        if stage not in STAGES:
            stage = "其他"
        try:
            confidence = max(0.0, min(1.0, float(raw.get("confidence", 0.5))))
        except (TypeError, ValueError):
            confidence = 0.5
        return {
            **base,
            "stage": stage,
            "confidence": confidence,
            "analysis": str(raw.get("analysis") or "")[:400],
            "suggestion": str(raw.get("suggestion") or "")[:300],
        }
    except Exception as exc:
        logger.warning("Attribution failed for %s/%s: %s", base["thread_id"], base["run_id"], exc)
        return {
            **base,
            "stage": "其他",
            "confidence": 0.2,
            "analysis": f"LLM 归因调用失败（{type(exc).__name__}），仅有用户标签可用。",
            "suggestion": "人工查看该轮过程回放确认根因。",
            "attribution_fallback": True,
        }


def _cluster_items(attributions: list[dict]) -> list[dict]:
    items: list[dict] = []
    by_stage: dict[str, list[dict]] = {}
    for attribution in attributions:
        by_stage.setdefault(attribution["stage"], []).append(attribution)
    for stage in STAGES:
        group = by_stage.get(stage)
        if not group:
            continue
        group_sorted = sorted(group, key=lambda a: -float(a.get("confidence") or 0))
        top = group_sorted[0]
        items.append({
            "item_id": _STAGE_SLUGS[stage],
            "stage": stage,
            "count": len(group),
            "confidence": round(
                sum(float(a.get("confidence") or 0) for a in group) / len(group), 3,
            ),
            "analysis": f"本周 {len(group)} 条负反馈归因到「{stage}」。"
                        f"最高置信度分析：{top.get('analysis', '')}",
            "suggestion": top.get("suggestion", ""),
            "turn_refs": [
                {
                    "thread_id": a["thread_id"],
                    "run_id": a["run_id"],
                    "question": a["question"],
                    "reasons": a["reasons"],
                    "comment": a["comment"],
                    "user_name": a["user_name"],
                    "confidence": a["confidence"],
                    "analysis": a["analysis"],
                    "suggestion": a["suggestion"],
                    "attribution_fallback": bool(a.get("attribution_fallback")),
                }
                for a in group_sorted
            ],
        })
    return items


def _previous_summary(period_start: datetime) -> dict | None:
    for report in list_reports(limit=12):
        if report.get("period_start") and report["period_start"] < period_start.timestamp():
            summary = report.get("summary") or {}
            return {
                "report_id": report.get("report_id"),
                "up_rate": summary.get("up_rate"),
                "down_count": summary.get("down_count"),
            }
    return None


async def build_report(
    period_start: datetime,
    period_end: datetime,
    *,
    max_attributions: int = MAX_ATTRIBUTIONS_DEFAULT,
) -> tuple[str, dict, list[dict]]:
    feedback = list_feedback(
        since=period_start.timestamp(), until=period_end.timestamp(),
    )
    ups = [f for f in feedback if f.get("verdict") == "up"]
    downs = [f for f in feedback if f.get("verdict") == "down"]

    attributions: list[dict] = []
    skipped_no_turn = 0
    if downs:
        llm = _build_llm()
        conversation_cache: dict[str, dict | None] = {}
        for entry in downs[:max_attributions]:
            thread_id = entry.get("thread_id", "")
            if thread_id not in conversation_cache:
                try:
                    conversation_cache[thread_id] = get_conversation(thread_id)
                except Exception:
                    logger.exception("Failed to load conversation %s", thread_id)
                    conversation_cache[thread_id] = None
            conversation = conversation_cache[thread_id]
            turn = None
            if conversation:
                turn = next(
                    (t for t in conversation.get("turns", [])
                     if t.get("run_id") == entry.get("run_id")),
                    None,
                )
            if turn is None:
                skipped_no_turn += 1
            attributions.append(await _attribute_one(llm, entry, turn))
    if len(downs) > max_attributions:
        logger.warning(
            "Down feedback (%d) exceeds max attributions (%d); oldest truncated.",
            len(downs), max_attributions,
        )

    items = _cluster_items(attributions)
    reason_distribution = dict(Counter(
        reason for f in downs for reason in (f.get("reasons") or [])
    ))
    stage_distribution = {item["stage"]: item["count"] for item in items}
    total = len(feedback)
    up_rate = round(len(ups) / total, 4) if total else None
    previous = _previous_summary(period_start)
    summary = {
        "period_start": period_start.timestamp(),
        "period_end": period_end.timestamp(),
        "total_feedback": total,
        "up_count": len(ups),
        "down_count": len(downs),
        "up_rate": up_rate,
        "up_rate_delta": (
            round(up_rate - previous["up_rate"], 4)
            if up_rate is not None and previous and previous.get("up_rate") is not None
            else None
        ),
        "attributed_count": len(attributions),
        "attribution_truncated": max(0, len(downs) - max_attributions),
        "turn_unavailable_count": skipped_no_turn,
        "reason_distribution": reason_distribution,
        "stage_distribution": stage_distribution,
        "previous": previous,
    }
    return report_id_for(period_start), summary, items


async def run(args: argparse.Namespace) -> int:
    if args.since or args.until:
        if not (args.since and args.until):
            logger.error("--since 和 --until 必须同时提供")
            return 2
        period_start = datetime.strptime(args.since, "%Y-%m-%d").astimezone()
        period_end = datetime.strptime(args.until, "%Y-%m-%d").astimezone()
    else:
        period_start, period_end = default_period()
    if period_end <= period_start:
        logger.error("周期结束时间必须晚于开始时间")
        return 2

    report_id, summary, items = await build_report(
        period_start, period_end, max_attributions=args.max_attributions,
    )
    logger.info(
        "Period %s ~ %s: feedback=%d (up=%d down=%d), items=%d",
        period_start.date(), period_end.date(),
        summary["total_feedback"], summary["up_count"], summary["down_count"], len(items),
    )
    if summary["total_feedback"] == 0:
        logger.info("本周期没有任何反馈，跳过报告写入。")
        return 0
    if args.dry_run:
        print(json.dumps(
            {"report_id": report_id, "summary": summary, "items": items},
            ensure_ascii=False, indent=2,
        ))
        return 0
    save_report(report_id, period_start.timestamp(), period_end.timestamp(), summary, items)
    logger.info("Report %s saved (%d attribution items).", report_id, len(items))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="生成 SC Agent 周度反馈归因报告")
    parser.add_argument("--since", help="周期开始日期 YYYY-MM-DD（与 --until 成对）")
    parser.add_argument("--until", help="周期结束日期 YYYY-MM-DD（与 --since 成对）")
    parser.add_argument("--dry-run", action="store_true", help="只打印报告 JSON，不写库")
    parser.add_argument(
        "--max-attributions", type=int, default=MAX_ATTRIBUTIONS_DEFAULT,
        help=f"单次最多归因的 👎 条数（默认 {MAX_ATTRIBUTIONS_DEFAULT}）",
    )
    args = parser.parse_args()
    return asyncio.run(run(args))


if __name__ == "__main__":
    raise SystemExit(main())
