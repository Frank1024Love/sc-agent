"""Context 管理器 — 压缩旧消息、提取关键发现、工具重试。

核心职责：
1. compress_old_messages: 将超出阈值的旧 ToolMessage 压缩为摘要 (MicroCompact)
2. estimate_token_count: 粗略估算消息列表的 token 数
3. auto_compact: 当 token 接近上限时，用 LLM 生成对话摘要替换旧消息 (AutoCompact)
4. extract_findings: 从工具结果中提取结构化发现
5. retry_tool: 带指数退避的工具重试包装
6. track_metrics: 记录每次工具调用的 token/延迟/成功率
"""

import asyncio
import json
import logging
import os
import re
import time
from typing import Optional

from langchain_core.messages import (
    AIMessage, HumanMessage, ToolMessage, SystemMessage, BaseMessage,
)

logger = logging.getLogger(__name__)


def _relevance_terms(text: str) -> set[str]:
    normalized = (text or "").lower()
    latin = set(re.findall(r"[a-z_][a-z0-9_.:/-]{2,}", normalized))
    chinese_chunks = re.findall(r"[\u4e00-\u9fff]{2,}", normalized)
    chinese = {
        chunk[index:index + 2]
        for chunk in chinese_chunks
        for index in range(max(1, len(chunk) - 1))
    }
    return latin | chinese


def select_relevant_history(
    history_messages: list[dict],
    current_message: str,
    *,
    max_messages: int = 12,
    max_chars: int = 24000,
) -> list[dict]:
    """Select a bounded mix of recent and topically relevant chat history."""
    if not history_messages or max_messages <= 0 or max_chars <= 0:
        return []

    recent_count = min(6, max_messages, len(history_messages))
    recent_start = len(history_messages) - recent_count
    selected_indices = set(range(recent_start, len(history_messages)))
    query_terms = _relevance_terms(current_message)

    candidates: list[tuple[float, int]] = []
    for index, message in enumerate(history_messages[:recent_start]):
        content = str(message.get("content", ""))
        terms = _relevance_terms(content)
        overlap = len(query_terms & terms)
        recency = index / max(1, len(history_messages))
        role_bonus = 0.05 if message.get("role") == "user" else 0.0
        candidates.append((overlap + recency * 0.2 + role_bonus, index))

    remaining = max_messages - len(selected_indices)
    for _, index in sorted(candidates, reverse=True)[:remaining]:
        selected_indices.add(index)

    ordered = [history_messages[index] for index in sorted(selected_indices)]
    kept_reversed: list[dict] = []
    used_chars = 0
    for message in reversed(ordered):
        content = str(message.get("content", ""))
        remaining_chars = max_chars - used_chars
        if remaining_chars <= 0:
            break
        if len(content) > remaining_chars:
            content = content[-remaining_chars:]
        copied = dict(message)
        copied["content"] = content
        kept_reversed.append(copied)
        used_chars += len(content)
    return list(reversed(kept_reversed))


def build_follow_up_context(
    history_messages: list[dict],
    *,
    max_chars: int = 6000,
) -> str:
    """Build bounded context from the immediately preceding user/assistant turn."""
    if not history_messages or max_chars <= 0:
        return ""

    previous_user = next(
        (item for item in reversed(history_messages) if item.get("role") == "user"),
        None,
    )
    previous_assistant = next(
        (item for item in reversed(history_messages) if item.get("role") == "assistant"),
        None,
    )
    if not previous_user and not previous_assistant:
        return ""

    parts = ["[上一轮对话上下文]"]
    if previous_assistant:
        parts.append("上一轮回答: " + str(previous_assistant.get("content", ""))[:3000])
    if previous_user and previous_user.get("vision_context"):
        parts.append("上一轮视觉摘要: " + str(previous_user["vision_context"])[:3000])
    if previous_user:
        # Keep the question last because request_analyzer intentionally reads the
        # tail of this bounded context as the referent for the current follow-up.
        parts.append("上一轮用户问题: " + str(previous_user.get("content", ""))[:2000])
    return "\n".join(parts)[-max_chars:]


def build_previous_working_state_brief(execution_events: list[dict]) -> str:
    """Restore the latest persisted WorkingState as a compact session hint."""
    latest = next(
        (
            event for event in reversed(execution_events or [])
            if event.get("type") == "retrieval_trace" and event.get("working_state")
        ),
        None,
    )
    if not latest:
        return ""
    state = latest.get("working_state") or {}
    parts = ["[Previous Working State]"]
    if state.get("goal"):
        parts.append(f"上一轮目标: {state['goal']}")
    if state.get("entities"):
        parts.append("已识别实体: " + json.dumps(state["entities"], ensure_ascii=False, default=str))
    facts = state.get("confirmed_facts") or []
    if facts:
        rendered = [
            str(fact.get("text", fact)) if isinstance(fact, dict) else str(fact)
            for fact in facts[-5:]
        ]
        parts.append("上一轮证据摘录（本轮尚未重新验证）: " + "；".join(rendered))
    if state.get("unknowns"):
        parts.append("上一轮未确认: " + "；".join(map(str, state["unknowns"][:5])))
    return "\n".join(parts) if len(parts) > 1 else ""


# ---------------------------------------------------------------------------
# 1. Context 压缩（三级）
# ---------------------------------------------------------------------------

ENABLE_CONTEXT_COMPRESSION = os.getenv("ENABLE_CONTEXT_COMPRESSION", "true").lower() in (
    "1", "true", "yes", "on",
)
KEEP_RECENT_TOOL_N = int(os.getenv("KEEP_RECENT_TOOL_N", "8"))
MICROCOMPACT_AFTER_N = int(os.getenv("MICROCOMPACT_AFTER_N", "10"))
FULL_COMPACT_THRESHOLD_CHARS = 100_000

COMPACTABLE_TOOLS = {
    "code_read", "code_search", "smart_code_read", "code_blame",
    "cg_search", "cg_callers", "cg_callees", "cg_impact", "cg_context",
    "cg_node", "cg_files", "cg_status",
    "deep_code_analyze", "cross_repo_trace",
    "recall_memory", "query_topology", "search_knowledge", "code_context",
    "ssh_exec", "ssh_search_log", "run_shell",
    "web_search", "http_request",
}


def _summarize_tool_result(tool_name: str, content: str) -> str:
    """将一条 ToolMessage 压缩为一行摘要。"""
    content = content.strip()
    if not content:
        return f"[{tool_name}] (空结果)"

    if content.startswith("未在") or content.startswith("无结果") or "not found" in content.lower():
        return f"[{tool_name}] 未找到结果"

    if "工具" in content and "失败" in content:
        return f"[{tool_name}] 调用失败"

    match_count = re.search(r'(\d+)\s*(匹配|结果|symbols?|callers?|callees?)', content)
    count_hint = f" ({match_count.group(0)})" if match_count else ""

    key_findings = []
    for line in content.split("\n"):
        line = line.strip()
        if not line:
            continue
        if line.startswith("##"):
            key_findings.append(line.replace("##", "").strip())
        elif line.startswith("**") and "**" in line[2:]:
            name_match = re.search(r'\*\*(.+?)\*\*', line)
            if name_match:
                key_findings.append(name_match.group(1))

    if key_findings:
        summary = "; ".join(key_findings[:3])
        if len(key_findings) > 3:
            summary += f" (+{len(key_findings)-3} more)"
        return f"[{tool_name}]{count_hint} → {summary}"

    first_line = content.split("\n")[0][:120]
    return f"[{tool_name}]{count_hint} → {first_line}"


def compress_old_messages(messages: list[BaseMessage]) -> list[BaseMessage]:
    """三级上下文压缩。

    Level 1 (Microcompact): 清理 COMPACTABLE_TOOLS 的旧 tool_result，保留最近 N 条。
    Level 2 (Deep compact): 总字符超阈值时，截断旧 AIMessage 内容。
    Always: 剥离旧 AIMessage 的 reasoning_content。
    """
    if not ENABLE_CONTEXT_COMPRESSION:
        return messages

    tool_msg_indices = []
    tool_name_map = {}
    for i, msg in enumerate(messages):
        if isinstance(msg, ToolMessage):
            tool_msg_indices.append(i)
        elif isinstance(msg, AIMessage) and msg.tool_calls:
            for tc in msg.tool_calls:
                tool_name_map[tc["id"]] = tc["name"]

    # Level 1: Microcompact — only clear compactable tool results
    compress_set = set()
    if len(tool_msg_indices) > MICROCOMPACT_AFTER_N:
        for idx in tool_msg_indices[:-KEEP_RECENT_TOOL_N]:
            tool_name = tool_name_map.get(
                messages[idx].tool_call_id if isinstance(messages[idx], ToolMessage) else "",
                ""
            )
            if tool_name in COMPACTABLE_TOOLS:
                compress_set.add(idx)

    new_messages = []
    for i, msg in enumerate(messages):
        if i in compress_set and isinstance(msg, ToolMessage):
            tool_name = tool_name_map.get(msg.tool_call_id, "tool")
            summary = _summarize_tool_result(tool_name, msg.content)
            new_messages.append(ToolMessage(content=summary, tool_call_id=msg.tool_call_id))
        elif isinstance(msg, AIMessage) and msg.additional_kwargs.get("reasoning_content"):
            stripped = AIMessage(
                content=msg.content,
                tool_calls=msg.tool_calls if msg.tool_calls else [],
                additional_kwargs={
                    k: v for k, v in msg.additional_kwargs.items()
                    if k != "reasoning_content"
                },
            )
            new_messages.append(stripped)
        else:
            new_messages.append(msg)

    # Level 2: Deep compact — truncate old AI content when total chars too high
    total_chars = sum(len(getattr(m, 'content', '') or '') for m in new_messages)
    if total_chars > FULL_COMPACT_THRESHOLD_CHARS:
        keep_last = 6
        for i in range(len(new_messages) - keep_last):
            msg = new_messages[i]
            if isinstance(msg, AIMessage) and not msg.tool_calls:
                content = msg.content or ""
                if len(content) > 200:
                    new_messages[i] = AIMessage(
                        content=content[:200] + f"…[截断，原 {len(content)} 字符]",
                        tool_calls=[],
                        additional_kwargs={
                            k: v for k, v in msg.additional_kwargs.items()
                            if k != "reasoning_content"
                        },
                    )

    return new_messages


# ---------------------------------------------------------------------------
# 2. Token 估算 + AutoCompact
# ---------------------------------------------------------------------------

CONTEXT_WINDOW = int(os.getenv("CONTEXT_WINDOW_TOKENS", "128000"))
AUTO_COMPACT_THRESHOLD = int(os.getenv("AUTO_COMPACT_THRESHOLD", "0"))
MAX_CONSECUTIVE_AUTOCOMPACT_FAILURES = 3
_MAX_FAIL_ENTRIES = 50
_autocompact_fail_counts: dict[int, int] = {}  # id(messages) → fail count (reset on success)


def get_auto_compact_threshold() -> int:
    if AUTO_COMPACT_THRESHOLD > 0:
        return AUTO_COMPACT_THRESHOLD
    return int(CONTEXT_WINDOW * 0.75)


def estimate_token_count(messages: list[BaseMessage], llm=None) -> int:
    """Estimate message tokens, preferring the active model's tokenizer.

    ``ChatOpenAI.get_num_tokens_from_messages`` uses the model tokenizer when
    available.  Some internal OpenAI-compatible model names are unknown to the
    tokenizer library, so the existing conservative character estimate remains
    the fail-safe fallback.
    """
    if llm is not None:
        counter = getattr(llm, "get_num_tokens_from_messages", None)
        if callable(counter):
            try:
                exact_count = int(counter(messages))
                if exact_count > 0:
                    return exact_count
            except Exception as exc:
                logger.debug("Model tokenizer unavailable, using conservative estimate: %s", exc)

    total_chars = 0
    for m in messages:
        total_chars += len(getattr(m, "content", "") or "")
        if isinstance(m, AIMessage) and m.tool_calls:
            for tc in m.tool_calls:
                total_chars += len(tc.get("name", "")) + len(str(tc.get("args", "")))
    return int(total_chars / 3 * 1.15)


_COMPACT_SYSTEM_PROMPT = """你是一个对话摘要助手。请将以下对话历史压缩为一份结构化摘要，供 AI 助手继续工作时参考。

## 必须保留的信息
1. **用户的原始需求**（完整意图，不可丢失）
2. **关键发现**（文件路径、符号名、错误信息、配置值等具体事实）
3. **已做出的决策**（选择了什么方案、为什么）
4. **已完成的步骤**（哪些工具调用已经执行、结果如何）
5. **待办事项**（还需要做什么）
6. **重要的代码片段**（关键函数签名、修改点）

## 输出格式
```
## 用户需求
<一句话概述>

## 已完成
- <步骤1>: <结果>
- <步骤2>: <结果>

## 关键发现
- <发现1>
- <发现2>

## 决策记录
- <决策1>: <理由>

## 待办
- <下一步1>
- <下一步2>

## 关键代码/路径
- <文件路径或代码片段>
```

请根据对话内容生成摘要，不要遗漏任何关键事实。"""


async def auto_compact(
    messages: list[BaseMessage],
    llm_summarize,
    session_start_idx: int = 0,
) -> list[BaseMessage]:
    """当 token 接近上限时，用 LLM 生成对话摘要替换旧消息（AutoCompact）。

    保留策略：
    - system prompt（messages[0] 如果是 SystemMessage）
    - 最后一轮用户消息及其后所有内容
    - 最近 KEEP_RECENT_TOOL_N 条工具结果

    其余消息发给 llm_summarize 生成摘要后替换。
    """
    ctx_id = id(messages)
    if len(_autocompact_fail_counts) > _MAX_FAIL_ENTRIES:
        _autocompact_fail_counts.clear()
    fail_count = _autocompact_fail_counts.get(ctx_id, 0)

    if fail_count >= MAX_CONSECUTIVE_AUTOCOMPACT_FAILURES:
        logger.warning(
            "AutoCompact circuit breaker open (%d consecutive failures), skipping",
            fail_count,
        )
        return messages

    if len(messages) < 6:
        return messages

    head: list[BaseMessage] = []
    # Preserve policy, user style and explicit session constraints verbatim.
    # Tool evidence wrappers remain expendable, unlike operating instructions.
    pinned = {
        index for index, msg in enumerate(messages)
        if isinstance(msg, SystemMessage) and (
            index == 0 or "[Persistent Conversation Context]" in str(msg.content)
            or "## 回复风格：" in str(msg.content) or "## 回答深度：" in str(msg.content)
        )
    }
    head = [msg for index, msg in enumerate(messages) if index in pinned]
    work_messages = [msg for index, msg in enumerate(messages) if index not in pinned]

    last_human_idx = -1
    for i in range(len(work_messages) - 1, -1, -1):
        if isinstance(work_messages[i], HumanMessage):
            last_human_idx = i
            break

    if last_human_idx <= 0:
        return messages

    to_compact = work_messages[:last_human_idx]
    to_keep = work_messages[last_human_idx:]

    if len(to_compact) < 4:
        return messages

    compact_text_parts = []
    for m in to_compact:
        role = m.__class__.__name__.replace("Message", "").lower()
        content = (getattr(m, "content", "") or "")[:2000]
        if isinstance(m, AIMessage) and m.tool_calls:
            tc_names = ", ".join(tc.get("name", "?") for tc in m.tool_calls)
            compact_text_parts.append(f"[{role}] (调用工具: {tc_names})")
        elif isinstance(m, ToolMessage):
            compact_text_parts.append(f"[tool:{getattr(m, 'tool_call_id', '?')}] {content[:500]}")
        elif content:
            compact_text_parts.append(f"[{role}] {content}")

    conversation_for_summary = "\n".join(compact_text_parts)
    if len(conversation_for_summary) > 50000:
        conversation_for_summary = conversation_for_summary[:50000] + "\n...(截断)"

    summary_messages = [
        SystemMessage(content=_COMPACT_SYSTEM_PROMPT),
        HumanMessage(content=f"以下是需要压缩的对话历史：\n\n{conversation_for_summary}"),
    ]

    try:
        response = await asyncio.wait_for(
            llm_summarize.ainvoke(summary_messages), timeout=60,
        )
        summary_text = response.content or ""
        if not summary_text or len(summary_text) < 50:
            logger.warning("AutoCompact: LLM returned empty/too-short summary, skipping")
            _autocompact_fail_counts[ctx_id] = fail_count + 1
            return messages

        _autocompact_fail_counts.pop(ctx_id, None)

        summary_msg = HumanMessage(
            content=f"[AutoCompact 对话摘要 — 以下是之前对话的压缩总结]\n\n{summary_text}"
        )

        result = head + [summary_msg] + to_keep
        old_tokens = estimate_token_count(messages)
        new_tokens = estimate_token_count(result)
        logger.info(
            "AutoCompact: %d messages → %d messages, ~%d tokens → ~%d tokens (saved ~%d)",
            len(messages), len(result), old_tokens, new_tokens, old_tokens - new_tokens,
        )
        return result

    except Exception:
        logger.exception("AutoCompact failed")
        _autocompact_fail_counts[ctx_id] = fail_count + 1
        return messages


# ---------------------------------------------------------------------------
# 3. Tool Result → 关键发现提取
# ---------------------------------------------------------------------------

def extract_findings(tool_name: str, tool_args: dict, result: str) -> list[dict]:
    """从工具结果中提取结构化发现，存入 working_memory。"""
    findings = []
    if not result or isinstance(result, Exception):
        return findings

    result_str = str(result)

    if tool_name in ("cg_search", "deep_code_analyze", "cg_context"):
        for m in re.finditer(r'\*\*(\w[\w.:<>]+)\*\*\s*\((\w+)\).*?[—-]\s*`([^`]+)`', result_str):
            findings.append({
                "type": "symbol",
                "symbol": m.group(1),
                "kind": m.group(2),
                "file": m.group(3),
                "source_tool": tool_name,
            })
        for m in re.finditer(r'"name":\s*"([^"]+)".*?"kind":\s*"([^"]+)".*?"file_path":\s*"([^"]+)"', result_str):
            findings.append({
                "type": "symbol",
                "symbol": m.group(1),
                "kind": m.group(2),
                "file": m.group(3),
                "source_tool": tool_name,
            })

    elif tool_name in ("cg_callers", "cg_callees"):
        direction = "caller" if "caller" in tool_name else "callee"
        for m in re.finditer(r'\*\*(\w[\w.:<>]+)\*\*.*?`([^`]+)`', result_str):
            findings.append({
                "type": direction,
                "symbol": m.group(1),
                "file": m.group(2),
                "source_tool": tool_name,
            })

    elif tool_name == "code_blame":
        for m in re.finditer(r'(\w+)\s+\((.+?)\s+(\d{4}-\d{2}-\d{2})', result_str):
            findings.append({
                "type": "blame",
                "commit": m.group(1),
                "author": m.group(2).strip(),
                "date": m.group(3),
                "source_tool": tool_name,
            })

    elif tool_name == "code_search":
        file_count = len(re.findall(r'\*\*\d+\.\s', result_str))
        match_count = re.search(r'\((\d+)\s*匹配', result_str)
        if file_count > 0:
            findings.append({
                "type": "search_result",
                "keyword": tool_args.get("keyword", ""),
                "files_found": file_count,
                "matches": int(match_count.group(1)) if match_count else file_count,
                "source_tool": tool_name,
            })

    return findings


# ---------------------------------------------------------------------------
# 3. 工具自动重试
# ---------------------------------------------------------------------------

MAX_RETRIES = int(os.getenv("TOOL_MAX_RETRIES", "0"))
RETRY_BASE_DELAY = 1.0
TOOL_INVOKE_TIMEOUT_S = int(os.environ.get("TOOL_INVOKE_TIMEOUT_S", "25"))
RETRYABLE_ERRORS = [
    "timeout", "timed out", "connection", "ECONNREFUSED",
    "502", "503", "429", "rate limit",
]


def _is_retryable(error_str: str) -> bool:
    error_lower = error_str.lower()
    return any(pattern in error_lower for pattern in RETRYABLE_ERRORS)


async def retry_tool(
    tool_fn,
    args: dict,
    tool_name: str = "",
    max_retries: int = MAX_RETRIES,
) -> tuple[str, dict]:
    """带指数退避的工具重试。

    Returns:
        (result_str, metrics_dict)
    """
    last_error = None
    metrics = {
        "tool": tool_name,
        "args_summary": str(args)[:100],
        "attempts": 0,
        "success": False,
        "duration_ms": 0,
    }

    for attempt in range(max_retries + 1):
        metrics["attempts"] = attempt + 1
        t0 = time.monotonic()
        try:
            result = await asyncio.wait_for(
                tool_fn.ainvoke(args), timeout=TOOL_INVOKE_TIMEOUT_S,
            )
            metrics["duration_ms"] = round((time.monotonic() - t0) * 1000)
            metrics["success"] = True
            return str(result), metrics
        except asyncio.TimeoutError:
            metrics["duration_ms"] = round((time.monotonic() - t0) * 1000)
            last_error = f"timeout after {TOOL_INVOKE_TIMEOUT_S}s"
            if attempt < max_retries:
                delay = RETRY_BASE_DELAY * (2 ** attempt)
                await asyncio.sleep(delay)
            else:
                break
        except Exception as e:
            metrics["duration_ms"] = round((time.monotonic() - t0) * 1000)
            last_error = str(e)
            if attempt < max_retries and _is_retryable(last_error):
                delay = RETRY_BASE_DELAY * (2 ** attempt)
                await asyncio.sleep(delay)
            else:
                break

    metrics["error"] = last_error
    return f"工具 {tool_name} 调用失败 (尝试 {metrics['attempts']} 次): {last_error}", metrics


# ---------------------------------------------------------------------------
# 4. 使用量监控
# ---------------------------------------------------------------------------

class ToolMetrics:
    """轻量级工具调用指标收集器。"""

    def __init__(self):
        self._calls: list[dict] = []

    def record(self, metrics: dict):
        self._calls.append({
            **metrics,
            "timestamp": time.time(),
        })

    @property
    def total_calls(self) -> int:
        return len(self._calls)

    @property
    def total_duration_ms(self) -> int:
        return sum(c.get("duration_ms", 0) for c in self._calls)

    @property
    def success_rate(self) -> float:
        if not self._calls:
            return 1.0
        return sum(1 for c in self._calls if c.get("success")) / len(self._calls)

    @property
    def failed_tools(self) -> list[str]:
        return [c["tool"] for c in self._calls if not c.get("success")]

    def summary(self) -> dict:
        by_tool: dict[str, list] = {}
        for c in self._calls:
            by_tool.setdefault(c.get("tool", "?"), []).append(c)

        tool_stats = {}
        for name, calls in by_tool.items():
            tool_stats[name] = {
                "count": len(calls),
                "avg_ms": round(sum(c.get("duration_ms", 0) for c in calls) / len(calls)),
                "success": sum(1 for c in calls if c.get("success")),
                "failed": sum(1 for c in calls if not c.get("success")),
            }

        return {
            "total_calls": self.total_calls,
            "total_duration_ms": self.total_duration_ms,
            "success_rate": round(self.success_rate, 3),
            "by_tool": tool_stats,
        }
