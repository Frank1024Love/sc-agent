"""动态工具路由 — 根据用户意图选择工具子集，减少模型选择困难。

采用混合策略：正则明确的直接走正则（零延迟），模糊的用快模型分类。
支持意图→Skill 自动推荐：当检测到特定意图时，返回对应 Skill 加载提示。
"""

import logging
import os
import re
from typing import Optional, NamedTuple

from langchain_core.tools import BaseTool
from agent.internal_mcp import INTERNAL_READ_TOOLS, LOGSEARCH_SEQUENCE
from agent.request_features import required_request_tools

logger = logging.getLogger(__name__)


# Intent patterns: (intent_name, keyword_patterns)
_INTENT_PATTERNS = [
    ("bug_analysis", [
        r"bug", r"缺陷", r"报错", r"异常", r"错误", r"故障", r"crash",
        r"分析.*问题", r"排查", r"定位", r"根因", r"堆栈", r"stack\s*trace",
        r"fatal", r"exception", r"error", r"fail",
        r"黑名单", r"风控", r"拦截",
    ]),
    ("code_query", [
        r"代码.*在哪", r"怎么实现", r"调用链", r"谁调用", r"调用了谁",
        r"代码.*(?:哪里|位置|上报)",
        r"函数.*定义", r"类.*定义", r"接口.*实现", r"源码",
        r"搜索.*代码", r"找.*函数", r"找.*方法", r"查.*代码",
        r"路由.*定义", r"仓库.*定义", r"项目.*定义",
        r"逻辑", r"业务.*流程",
    ]),
    ("knowledge_query", [
        r"活动", r"玩法", r"规则", r"策略", r"配置", r"方案",
        r"需求", r"prd", r"产品文档", r"钉钉.*文档", r"知识库", r"文档.*内容", r"版本", r"任务",
        r"有哪些", r"怎么.*用", r"什么.*功能", r"介绍",
        r"数据", r"统计", r"分析",
    ]),
    ("alarm_analysis", [
        r"报警", r"告警", r"alarm", r"hubble", r"监控",
    ]),
    ("test_impact", [
        r"影响面", r"回归", r"测试用例", r"受影响", r"case.*影响",
        r"影响.*case", r"影响.*哪些", r"test.*impact", r"impact.*analysis",
        r"回归范围", r"回归测试", r"影响面.*分析",
    ]),
    ("deployment", [
        r"发布", r"上线", r"部署", r"deploy", r"merge.*request", r"mr",
        r"提.*mr", r"创建.*mr",
    ]),
    ("server_ops", [
        r"服务器", r"SSH", r"日志", r"log", r"连接.*机器", r"查.*日志",
    ]),
]

# Tool sets per intent (tool names)
_INTENT_TOOL_SETS: dict[str, set[str]] = {
    "bug_analysis": {
        "deep_code_analyze", "cross_repo_trace", "smart_code_read",
        "code_blame", "code_search", "cg_search",
        "repo_pull", "list_repos",
        "recall_memory", "query_topology", "get_system_rules",
        "dingtalk_notify", "load_skill", "list_skills",
        "store_structured_memory", "store_memory",
        "ssh_exec", "ssh_search_log",
        "http_request", "run_shell",
        "query_pangu_config",
        "get_bug", "diagnose_bug", "bug_stats", "bug_density_report",
        "risk_analysis", "requirement_context", "get_requirement",
    },
    "code_query": {
        "deep_code_analyze", "cross_repo_trace", "smart_code_read",
        "cg_search", "cg_callers", "cg_callees", "cg_impact", "cg_context",
        "code_search", "code_read", "code_blame",
        "inspect_frontend_page",
        "repo_pull", "list_repos",
        "recall_memory", "query_topology",
        "load_skill", "list_skills",
        "query_pangu_config", "render_diagram",
    },
    "alarm_analysis": {
        "deep_code_analyze", "smart_code_read", "code_search", "cg_search",
        "code_read", "code_blame", "repo_pull", "list_repos",
        "recall_memory", "query_topology",
        "ssh_exec", "ssh_search_log",
        "dingtalk_notify",
        "load_skill", "list_skills",
        "http_request", "run_shell",
        "store_structured_memory", "store_memory",
    },
    "deployment": {
        "repo_pull", "list_repos",
        "recall_memory", "query_topology",
        "load_skill", "list_skills",
        "run_shell", "http_request",
        "dingtalk_notify",
        "release_notes", "get_version", "get_schedule", "get_gantt",
    },
    "knowledge_query": {
        "recall_memory", "search_knowledge", "code_context",
        "query_topology", "get_system_rules",
        "web_search", "http_request",
        "query_pangu_config",
        "load_skill", "list_skills",
        "deep_code_analyze", "cross_repo_trace", "smart_code_read",
        "cg_search", "cg_context", "cg_callers", "cg_callees",
        "cg_impact", "cg_trace", "cg_explore",
        "code_search", "code_read", "code_blame", "run_shell",
        "inspect_frontend_page",
        "repo_pull", "list_repos",
        "get_requirement", "get_product_doc", "get_version", "get_schedule",
        "get_gantt", "requirement_context", "daily_standup", "sprint_summary",
        "weekly_report", "team_workload", "bottleneck_analysis", "bug_stats",
        "bug_density_report", "risk_analysis", "release_notes", "search",
        "search_product_docs", "list_projects", "list_team_members",
        "list_versions", "list_my_bugs", "list_my_requirements", "render_diagram",
    },
    "test_impact": {
        "run_shell", "code_read", "read_file",
        "deep_code_analyze", "smart_code_read", "code_search",
        "cg_search", "cg_context", "cg_impact", "cg_callers", "cg_callees",
        "repo_pull", "list_repos",
        "recall_memory", "query_topology",
        "load_skill", "list_skills",
        "store_memory", "store_structured_memory",
    },
    "server_ops": {
        "ssh_exec", "ssh_search_log",
        "recall_memory",
        "load_skill", "list_skills",
        "run_shell", "read_file",
        "code_search", "code_read", "repo_pull",
    },
}

# Tools that should always be available regardless of intent
_ALWAYS_AVAILABLE = {
    "recall_memory", "get_current_time", "calculator", "render_diagram",
}

# Conservative fallback for messages without a clear intent. Keeping this set
# small prevents every LLM iteration from carrying the full MCP catalog.
_DEFAULT_TOOL_SET = {
    "recall_memory", "search_knowledge", "code_context", "query_topology",
    "get_system_rules", "load_skill", "list_skills",
    "list_repos", "code_search", "code_read", "smart_code_read",
    "inspect_frontend_page",
    "cg_search", "cg_context", "cg_callers", "cg_callees", "cg_impact",
    "cg_trace", "cg_explore", "cg_node", "cg_files", "cg_status",
    "http_request", "run_shell",
    "get_bug", "get_requirement", "list_my_bugs", "list_my_requirements",
    "query_pangu_config",
}

_INTENT_MCP_KEYWORDS: dict[str, tuple[str, ...]] = {
    "bug_analysis": ("bug", "diagnos", "code", "log", "memory", "knowledge", "topology"),
    "code_query": ("code", "repo", "symbol", "call", "impact", "context", "topology"),
    "knowledge_query": (
        "knowledge", "memory", "search", "context", "rule", "config", "topology",
        "requirement", "product", "document", "dingtalk", "doc", "version", "activity", "issue", "task",
    ),
    "alarm_analysis": ("alarm", "hubble", "log", "diagnos", "code", "memory", "topology"),
    "test_impact": ("test", "impact", "case", "code", "repo", "memory", "topology"),
    "deployment": ("deploy", "release", "gitlab", "merge", "mr", "repo", "notify"),
    "server_ops": ("ssh", "server", "log", "shell", "http", "repo"),
}

for _intent in ("bug_analysis", "alarm_analysis", "server_ops"):
    _INTENT_TOOL_SETS[_intent].update(INTERNAL_READ_TOOLS)
_INTENT_TOOL_SETS["knowledge_query"].add("sc_mcp__search_pangu_config_history")
_INTENT_TOOL_SETS["knowledge_query"].update({
    "sc_mcp__get_user_info", "sc_mcp__search_user_info",
    "sc_mcp__get_room_info", "sc_mcp__search_room_info",
})

# TeamLens analysis is accuracy-first. ``0`` means that routing does not prune
# the analysis catalog; the execution budget still protects against runaway
# loops. A positive value remains available for constrained deployments.
MAX_ROUTED_TOOLS = int(os.getenv("AGENT_MAX_BOUND_TOOLS", "0"))


_INTENT_SKILL_HINTS: dict[str, dict[str, str]] = {
    "test_impact": {
        "skill_name": "test-impact-analysis",
        "hint": (
            "[Skill Auto-Load 指令]\n"
            "检测到「测试影响面分析」意图。**必须**先调用 load_skill(\"test-impact-analysis\") "
            "加载分析流程和测试用例数据文件路径，然后严格按 Skill 指南中的步骤执行：\n"
            "1. 获取变更文件列表（git diff）\n"
            "2. 加载 Skill 中的 code_tag_mapping.json 匹配变更文件→测试标签\n"
            "3. 加载 Skill 中的 tagged TSV 匹配受影响的具体测试用例\n"
            "4. 可选：用 cg_callers/cg_impact 追踪间接影响\n"
            "5. 输出 Markdown 格式影响面报告（含具体 case 列表）"
        ),
    },
    "alarm_analysis": {
        "skill_name": "sc-alarm-analyzer",
        "hint": (
            "[Skill Auto-Load 指令]\n"
            "检测到「报警分析」意图。请先调用 load_skill(\"sc-alarm-analyzer\") "
            "加载报警分析流程，然后按 Skill 指南执行。"
        ),
    },
}

_ES_QUERY_SKILL_HINT = (
    "[Skill Auto-Load 指令]\n"
    "请求需要日志证据或明确涉及 Elasticsearch。**必须**先调用 "
    "load_skill(\"es-query-router\") 加载 ES 查询路由，再按其中规则选择 MCP、"
    "集群、索引和查询字段。只有在回答确实需要日志证据时才执行查询。"
)
_EXPLICIT_ES_QUERY_PATTERN = re.compile(
    r"elasticsearch|(?<![a-z0-9])es(?![a-z0-9])|"
    r"sc-(?:bus|php|im|client-monitor)-log|"
    r"soulchill[_-](?:php|api)[_-]log|nginx-log",
    re.IGNORECASE,
)


class IntentRouteResult(NamedTuple):
    tools: list[BaseTool]
    intent: Optional[str]
    skill_hint: Optional[str]


_READ_ONLY_PREFIXES = (
    "get_", "list_", "search_", "query_", "read_", "recall_", "resolve_",
    "find_", "lookup_", "diagnose_", "analyze_", "inspect_", "check_",
    "fetch_", "load_", "code_", "cg_", "deep_code_", "smart_code_",
)
_READ_ONLY_EXACT = {
    "calculator", "get_current_time", "web_search", "cross_repo_trace",
    "ssh_search_log", "search", "bottleneck_analysis", "bug_density_report",
    "bug_stats", "daily_standup", "release_notes", "requirement_context",
    "risk_analysis", "sprint_summary", "team_workload", "weekly_report",
    "render_diagram",
}
_READ_ONLY_EXACT.update(INTERNAL_READ_TOOLS)
_SIDE_EFFECT_PREFIXES = (
    "save_", "store_", "create_", "update_", "delete_", "write_", "send_",
    "notify_", "post_", "put_", "run_", "execute_", "push_", "merge_",
    "deploy_", "restart_", "index_", "sync_", "scan_", "watch_",
)
_SIDE_EFFECT_EXACT = {
    "http_request", "run_shell", "write_file", "repo_pull", "ssh_exec",
    "dingtalk_notify", "use_tool",
}
_ANALYSIS_EXECUTION_TOOLS = {"repo_pull", "run_shell"}


def is_read_only_tool(tool: BaseTool) -> bool:
    """Return whether a tool is safe for the no-confirmation TeamLens profile.

    Tool-provided ``metadata.side_effect`` takes precedence.  Dynamic tools
    without metadata must use a known read verb; unknown capability defaults to
    excluded instead of silently becoming executable.
    """
    metadata = getattr(tool, "metadata", None) or {}
    side_effect = str(metadata.get("side_effect", "")).lower()
    if side_effect in {"none", "read", "readonly"}:
        return True
    if side_effect and side_effect not in {"unknown"}:
        return False

    name = tool.name.lower()
    if name in _SIDE_EFFECT_EXACT or name.startswith(_SIDE_EFFECT_PREFIXES):
        return False
    return name in _READ_ONLY_EXACT or name.startswith(_READ_ONLY_PREFIXES)


def is_analysis_tool(tool: BaseTool) -> bool:
    """Allow evidence gathering tools used by TeamLens analysis conversations.

    ``run_shell`` is intentionally available for Skill scripts and local,
    evidence-oriented inspection. ToolGuard continues to reject destructive
    commands. Business writes, notifications, deployment and remote execution
    remain outside this profile.
    """
    return is_read_only_tool(tool) or tool.name.lower() in _ANALYSIS_EXECUTION_TOOLS


def get_skill_hint(
    intent: Optional[str],
    *,
    required_sources: tuple[str, ...] = (),
    message: str = "",
) -> Optional[str]:
    """Return all applicable Skill auto-load hints for one request."""
    hints: list[str] = []
    entry = _INTENT_SKILL_HINTS.get(intent or "")
    if entry:
        hints.append(entry["hint"])

    needs_log_evidence = (
        "logs" in required_sources
        or bool(_EXPLICIT_ES_QUERY_PATTERN.search(message))
    )
    if needs_log_evidence:
        hints.append(_ES_QUERY_SKILL_HINT)

    return "\n\n".join(hints) if hints else None


_INTENT_NAMES = [name for name, _ in _INTENT_PATTERNS]

_LLM_INTENT_PROMPT = """你是一个意图分类器。根据用户消息判断其主要意图，只输出意图名称（一个单词）。

可选意图：
- bug_analysis: 分析 Bug、排查报错、定位异常、堆栈分析
- code_query: 查找代码定义、调用链、实现逻辑
- knowledge_query: 查询功能规则、活动玩法、配置、数据统计
- alarm_analysis: 分析 Hubble 报警、监控告警
- test_impact: 分析代码变更影响面、回归测试范围、测试用例受影响
- deployment: 发布上线、提 MR、部署
- server_ops: 服务器操作、SSH、查日志
- none: 以上都不匹配

只输出意图名称，不要输出任何解释。"""


def _regex_detect(message: str) -> tuple[Optional[str], dict[str, int]]:
    """Regex-based intent detection. Returns (best_intent, scores)."""
    message_lower = message.lower()
    scores: dict[str, int] = {}
    for intent, patterns in _INTENT_PATTERNS:
        score = sum(1 for p in patterns if re.search(p, message_lower))
        if score > 0:
            scores[intent] = score
    if not scores:
        return None, scores
    return max(scores, key=scores.get), scores


def detect_intent(message: str) -> Optional[str]:
    """Detect user intent — regex for clear cases, sync wrapper for ambiguous."""
    best, scores = _regex_detect(message)
    if _is_confident(best, scores):
        return best
    return best


async def detect_intent_async(message: str) -> Optional[str]:
    """Detect user intent with LLM fallback for ambiguous cases.

    Strategy:
    - Regex score >= 2 with clear winner: use regex (zero latency)
    - Regex score == 1 or tied: use fast LLM
    - No regex match: return None (no filtering)
    - LLM failure: fallback to regex result
    """
    best, scores = _regex_detect(message)

    if not scores:
        return None

    if _is_confident(best, scores):
        logger.debug("Intent detection: regex confident → %s (scores=%s)", best, scores)
        return best

    llm_result = await _llm_classify_intent(message)
    if llm_result:
        logger.info("Intent detection: LLM override %s → %s (regex_scores=%s)", best, llm_result, scores)
        return llm_result

    logger.info("Intent detection: LLM failed, fallback to regex → %s", best)
    return best


def _is_confident(best: Optional[str], scores: dict[str, int]) -> bool:
    """Check if regex result is confident enough to skip LLM."""
    if not best or not scores:
        return False
    best_score = scores[best]
    if best_score >= 2:
        runner_up = max((s for k, s in scores.items() if k != best), default=0)
        if best_score > runner_up:
            return True
    return False


async def _llm_classify_intent(message: str) -> Optional[str]:
    """Use fast LLM to classify intent. Returns intent name or None."""
    try:
        from agent.model_router import get_llm, FAST_MODEL
        llm = get_llm(model_name=FAST_MODEL, temperature=0)
        resp = await llm.ainvoke([
            {"role": "system", "content": _LLM_INTENT_PROMPT},
            {"role": "user", "content": message[:300]},
        ])
        result = (resp.content or "").strip().lower()
        if result in _INTENT_NAMES:
            return result
        for name in _INTENT_NAMES:
            if name in result:
                return name
        if "none" in result:
            return None
        return None
    except Exception as e:
        logger.warning("LLM intent classification failed: %s", e)
        return None


async def filter_tools_by_intent(
    all_tools: list[BaseTool],
    message: str,
    mcp_tools: Optional[list[BaseTool]] = None,
    *,
    profile: str = "default",
) -> IntentRouteResult:
    """Filter tools based on detected intent (async with LLM fallback).

    Returns IntentRouteResult(tools, intent, skill_hint).
    Falls back to a small discovery set when intent is unclear.
    """
    intent = await detect_intent_async(message)
    skill_hint = get_skill_hint(intent, message=message)

    result = select_tools_for_intent(
        all_tools,
        mcp_tools or [],
        intent,
        read_only=profile == "teamlens_readonly",
        analysis_safe=profile == "teamlens_analysis",
    )
    logger.info(
        "Tool routing: intent=%s selected=%d available=%d",
        intent or "none",
        len(result),
        len(all_tools) + len(mcp_tools or []),
    )
    return IntentRouteResult(tools=result, intent=intent, skill_hint=skill_hint)


def select_tools_for_intent(
    builtin_tools: list[BaseTool],
    mcp_tools: list[BaseTool],
    intent: Optional[str],
    *,
    max_tools: int = MAX_ROUTED_TOOLS,
    read_only: bool = False,
    analysis_safe: bool = False,
) -> list[BaseTool]:
    """Select and rank tools for one task intent.

    The TeamLens analysis profile intentionally keeps every analysis-capable
    tool visible. Intent affects priority only; it must not remove a tool that
    could provide missing evidence. ``max_tools <= 0`` disables truncation.
    """
    allowed_names = set(_DEFAULT_TOOL_SET)
    if intent:
        allowed_names |= _INTENT_TOOL_SETS.get(intent, set())
    allowed_names |= _ALWAYS_AVAILABLE
    keywords = _INTENT_MCP_KEYWORDS.get(intent or "", ())

    ranked: list[tuple[int, int, BaseTool]] = []
    for order, tool in enumerate([*builtin_tools, *mcp_tools]):
        if read_only and not is_read_only_tool(tool):
            continue
        if analysis_safe and not is_analysis_tool(tool):
            continue
        name = tool.name.lower()
        score = 0
        if name in _ALWAYS_AVAILABLE:
            score += 100
        if name in allowed_names:
            score += 80
        keyword_hits = sum(1 for keyword in keywords if keyword in name)
        score += keyword_hits * 20
        if order >= len(builtin_tools) and is_read_only_tool(tool):
            # New MCP reads remain discoverable without changing intent maps.
            score = max(score, 10)
        if analysis_safe:
            # Keep the complete analysis catalog available. A low score leaves
            # intent-specific tools first without making other evidence tools
            # unreachable to the model or later code/config follow-ups.
            score = max(score, 10)
        if score > 0:
            ranked.append((score, -order, tool))

    ranked.sort(key=lambda item: (item[0], item[1]), reverse=True)
    selected: list[BaseTool] = []
    seen_names: set[str] = set()
    for _, _, tool in ranked:
        if tool.name in seen_names:
            continue
        seen_names.add(tool.name)
        selected.append(tool)
        if max_tools > 0 and len(selected) >= max(5, max_tools):
            break

    if len(selected) >= 5 or max_tools <= 0:
        return selected

    # A tiny/local installation may expose fewer than five matching tools.
    # In that case returning all tools is still bounded by the installation.
    fallback: list[BaseTool] = []
    for tool in [*builtin_tools, *mcp_tools]:
        if read_only and not is_read_only_tool(tool):
            continue
        if analysis_safe and not is_analysis_tool(tool):
            continue
        if tool.name in seen_names:
            continue
        seen_names.add(tool.name)
        fallback.append(tool)
        if len(selected) + len(fallback) >= max(5, max_tools):
            break
    return selected + fallback


def prioritize_tools_for_request(
    tools: list[BaseTool],
    *,
    candidate_tools: tuple[str, ...] = (),
    required_sources: tuple[str, ...] = (),
    message: str = "",
) -> list[BaseTool]:
    """Order the authorized catalog before bounding model-visible schemas."""
    priority: list[str] = []
    # User-visible product/page tools must survive the first bounded schema
    # window when this request actually requires them.
    required_names = set(required_request_tools(message)) if message else {
        "search", "get_requirement", "search_product_docs", "get_product_doc",
        "inspect_frontend_page", "list_repos", "repo_pull",
    } | INTERNAL_READ_TOOLS
    priority.extend(
        name for name in candidate_tools
        if name in required_names
    )
    if "code" in required_sources:
        priority.extend((
            "cg_context", "cg_search", "cg_callers", "cg_callees",
            "cg_trace", "cg_explore", "cg_impact", "deep_code_analyze",
            "cross_repo_trace", "smart_code_read", "code_search", "code_read",
            "code_blame", "inspect_frontend_page", "repo_pull", "list_repos",
        ))
    if "config" in required_sources:
        priority.extend((
            "query_pangu_config", "list_skills", "load_skill", "run_shell",
        ))
    if "logs" in required_sources:
        priority.extend((
            *LOGSEARCH_SEQUENCE,
            "sc_mcp__search_php_error_log", "sc_mcp__search_business_log",
            "sc_mcp__search_sc_im_tcp_log",
            "ssh_search_log", "list_skills", "load_skill", "run_shell",
        ))
    query_terms = _routing_terms(message[:1000])
    if query_terms:
        ranked = sorted(
            (
                (_tool_relevance(tool, query_terms, message), index, tool)
                for index, tool in enumerate(tools)
            ),
            key=lambda item: (-item[0], item[1]),
        )
        priority.extend(
            tool.name for score, _, tool in ranked if score > 0
        )
    priority.extend(candidate_tools)
    order = {
        name: index for index, name in enumerate(dict.fromkeys(priority))
    }
    original = {id(tool): index for index, tool in enumerate(tools)}
    return sorted(
        tools,
        key=lambda tool: (order.get(tool.name, len(order)), original[id(tool)]),
    )


def _routing_terms(value: str) -> set[str]:
    """Match both MCP names and Chinese descriptions without a fixed tool map."""
    text = value.lower()
    latin = set(re.findall(r"[a-z][a-z0-9]{2,}", text))
    chinese = re.findall(r"[\u4e00-\u9fff]{2,}", text)
    return latin | {
        chunk[index:index + 2]
        for chunk in chinese
        for index in range(len(chunk) - 1)
    }


def _tool_relevance(tool: BaseTool, query_terms: set[str], message: str) -> int:
    metadata = getattr(tool, "metadata", None) or {}
    tags = (
        metadata.get("capabilities") or metadata.get("tags")
        or getattr(tool, "tags", None) or ()
    )
    if isinstance(tags, str):
        tags = (tags,)
    name_terms = _routing_terms(tool.name)
    description_terms = _routing_terms(getattr(tool, "description", "") or "")
    tag_terms = _routing_terms(" ".join(str(tag) for tag in tags))
    score = (
        4 * len(query_terms & name_terms)
        + 2 * len(query_terms & tag_terms)
        + len(query_terms & description_terms)
    )
    if score:
        if re.search(r"搜索|查找|查询|列出|列表|有哪些|检索", message) and tool.name.startswith(("search_", "list_")):
            score += 2
        if re.search(r"详情|完整|具体|定义|参数", message) and tool.name.startswith(("get_", "read_")):
            score += 2
    return score


def bound_tools_for_execution(
    tools: list[BaseTool],
    *,
    max_tools: int,
) -> list[BaseTool]:
    """Return the currently visible execution subset without mutating catalog.

    The request analyzer and deterministic follow-ups retain the complete safe
    catalog. Only tool schemas attached to a single model call are bounded, so
    callers can expand this prefix when evidence retrieval does not progress.
    """
    if max_tools <= 0 or len(tools) <= max_tools:
        return list(tools)
    return list(tools[:max(5, max_tools)])


def search_tool_catalog(tools: list[BaseTool], query: str, limit: int = 6) -> list[BaseTool]:
    """Discover by name/description within the already permission-filtered catalog."""
    from agent.evidence import _relevance_terms

    terms = _relevance_terms(query)
    scored = [(len(terms & _relevance_terms(tool.name + " " + tool.description)), index, tool)
              for index, tool in enumerate(tools)]
    return [tool for score, _, tool in sorted(scored, key=lambda entry: (-entry[0], entry[1]))
            if score > 0][:limit]
