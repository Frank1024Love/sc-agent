"""Execution budgets for the interactive agent tool loop.

The budget is intentionally independent from LangChain so it can be tested
without loading model or MCP dependencies.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import time
from collections import Counter
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Optional


@dataclass(frozen=True)
class ExecutionLimits:
    max_iterations: int
    max_tool_calls: int
    max_same_signature: int
    max_no_progress_rounds: int
    max_seconds: int


@dataclass(frozen=True)
class ToolCallDecision:
    allowed: bool
    signature: str
    reason: str = ""


_DEFAULT_LIMITS = {
    "trivial": ExecutionLimits(1, 0, 1, 1, 30),
    # Tool-backed chat has no fixed global iteration, tool-call or wall-time
    # budget. Duplicate, per-tool and evidence-progress guards stop thrashing;
    # the outer recursion limit remains the catastrophic safety guard.
    "simple": ExecutionLimits(0, 0, 2, 4, 0),
    "moderate": ExecutionLimits(0, 0, 2, 5, 0),
    "complex": ExecutionLimits(0, 0, 2, 6, 0),
}

_SEARCH_TOOLS = frozenset({
    "code_search", "cg_search", "list_repos", "search_knowledge",
    "web_search", "search", "resolve_service_path",
})

_FOLLOW_UP_RE = re.compile(
    r"^(?:那|那么|再|还有|如果|换成|改成|这个|这些|它|其|继续|另外|"
    r"这里(?:的)?|上图|刚才|前面|上一(?:个|轮|张)|上述)"
)
_MULTI_STEP_KNOWLEDGE_RE = re.compile(
    r"有哪些|有多少|多少个|几个|列出|列表|索引|统计|汇总|搜索|查找|盘点|"
    r"逻辑|规则|策略|流程|对比|分析"
)


def adjust_complexity_for_context(
    complexity: str,
    *,
    intent: Optional[str],
    message: str,
    previous_user_message: str = "",
) -> str:
    """Keep tool-backed questions and contextual follow-ups out of the simple tier."""
    if complexity in {"moderate", "complex"}:
        return complexity
    if complexity == "trivial":
        return complexity
    if intent == "code_query":
        return "moderate"
    if intent == "knowledge_query":
        return "moderate"
    if previous_user_message and _FOLLOW_UP_RE.search(message.strip()):
        return "moderate"
    return complexity


def is_contextual_follow_up(message: str) -> bool:
    return bool(_FOLLOW_UP_RE.search(message.strip()))


def _positive_env(name: str, default: int) -> int:
    try:
        value = int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


def _non_negative_env(name: str, default: int) -> int:
    """Resolve a limit where zero explicitly means unlimited."""
    try:
        value = int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default
    return value if value >= 0 else default


def limits_for_complexity(complexity: str) -> ExecutionLimits:
    """Resolve tiered defaults with optional environment overrides."""
    tier = complexity if complexity in _DEFAULT_LIMITS else "moderate"
    defaults = _DEFAULT_LIMITS[tier]
    suffix = tier.upper()
    return ExecutionLimits(
        max_iterations=_non_negative_env(
            f"AGENT_MAX_ITERATIONS_{suffix}", defaults.max_iterations
        ),
        max_tool_calls=_non_negative_env(
            f"AGENT_MAX_TOOL_CALLS_{suffix}", defaults.max_tool_calls
        ),
        max_same_signature=_positive_env(
            "AGENT_MAX_SAME_TOOL_SIGNATURE", defaults.max_same_signature
        ),
        max_no_progress_rounds=_positive_env(
            f"AGENT_MAX_NO_PROGRESS_ROUNDS_{suffix}",
            _positive_env("AGENT_MAX_NO_PROGRESS_ROUNDS", defaults.max_no_progress_rounds),
        ),
        max_seconds=_non_negative_env(
            f"AGENT_MAX_EXECUTION_SECONDS_{suffix}", defaults.max_seconds
        ),
    )


class ExecutionBudget:
    """Tracks tool-loop cost and detects repeated work without useful progress."""

    def __init__(
        self,
        complexity: str,
        *,
        limits: Optional[ExecutionLimits] = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.complexity = complexity
        self.limits = limits or limits_for_complexity(complexity)
        self._clock = clock
        self._started_at = clock()
        self._signatures: Counter[str] = Counter()
        self._tool_counts: Counter[str] = Counter()
        self._family_counts: Counter[str] = Counter()
        self._result_fingerprints: set[str] = set()
        self.iterations = 0
        self.tool_calls = 0
        self.skipped_duplicates = 0
        self.no_progress_rounds = 0
        self.stop_reason = ""
        self.steering_extensions = 0
        self._max_iterations = self.limits.max_iterations
        self._max_tool_calls = self.limits.max_tool_calls
        self._max_seconds = self.limits.max_seconds
        self._max_calls_per_tool = _positive_env("AGENT_MAX_CALLS_PER_TOOL", 48)
        self._max_search_calls = _positive_env("AGENT_MAX_SEARCH_CALLS", 24)
        self._guard_extension = 0

    @staticmethod
    def tool_signature(name: str, args: dict[str, Any]) -> str:
        normalized = json.dumps(args or {}, ensure_ascii=False, sort_keys=True, default=str)
        digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]
        return f"{name}:{digest}"

    def before_iteration(self, iteration: int) -> Optional[str]:
        if self._max_iterations > 0 and iteration >= self._max_iterations:
            return self._stop("已达到本次任务的最大分析轮次")
        if self._max_tool_calls > 0 and self.tool_calls >= self._max_tool_calls:
            return self._stop("已达到本次任务的工具调用预算")
        if self.no_progress_rounds >= self.limits.max_no_progress_rounds:
            return self._stop("连续多轮没有发现新信息")
        if self._max_seconds > 0 and self.elapsed_seconds >= self._max_seconds:
            return self._stop("已达到本次任务的执行时间预算")
        self.iterations = max(self.iterations, iteration + 1)
        return None

    def reserve_tool_call(self, name: str, args: dict[str, Any]) -> ToolCallDecision:
        signature = self.tool_signature(name, args)
        if self._max_tool_calls > 0 and self.tool_calls >= self._max_tool_calls:
            return ToolCallDecision(False, signature, "工具调用预算已用完")
        if self._signatures[signature] >= self.limits.max_same_signature:
            self.skipped_duplicates += 1
            return ToolCallDecision(False, signature, "相同工具和参数已经执行过，无需重复调用")
        tool_limit = self._max_calls_per_tool + self._guard_extension
        if self._tool_counts[name] >= tool_limit:
            return ToolCallDecision(False, signature, f"{name} 调用已达单工具上限 ({tool_limit})")
        if name in _SEARCH_TOOLS:
            search_limit = self._max_search_calls + self._guard_extension
            if self._family_counts["search"] >= search_limit:
                return ToolCallDecision(
                    False,
                    signature,
                    f"搜索类工具调用已达上限 ({search_limit})，请基于已有证据收敛",
                )
        self._signatures[signature] += 1
        self._tool_counts[name] += 1
        if name in _SEARCH_TOOLS:
            self._family_counts["search"] += 1
        self.tool_calls += 1
        return ToolCallDecision(True, signature)

    def record_batch_results(
        self,
        results: Iterable[tuple[str, str, bool]],
    ) -> None:
        """Record (signature, result, success) tuples for one tool round."""
        found_new_information = False
        for _signature, result, success in results:
            if not success or not result.strip():
                continue
            # Query rewrites and different tools often return the same text.
            # Progress is about new observations, not a new call signature.
            payload = re.sub(r"\s+", " ", result.strip()).lower()
            fingerprint = hashlib.sha256(payload.encode("utf-8")).hexdigest()
            if fingerprint not in self._result_fingerprints:
                self._result_fingerprints.add(fingerprint)
                found_new_information = True
        if found_new_information:
            self.no_progress_rounds = 0
        else:
            self.no_progress_rounds += 1

    def note_steering(self) -> None:
        """Reset stagnation and grant one bounded reserve for a late correction."""
        self.no_progress_rounds = 0
        if self.steering_extensions > 0:
            return
        self._max_iterations = (
            max(self._max_iterations, self.iterations + 2)
            if self._max_iterations > 0
            else self.iterations + 8
        )
        self._max_tool_calls = (
            max(self._max_tool_calls, self.tool_calls + 3)
            if self._max_tool_calls > 0
            else self.tool_calls + 24
        )
        self._max_seconds = (
            max(self._max_seconds, math.ceil(self.elapsed_seconds) + 30)
            if self._max_seconds > 0
            else math.ceil(self.elapsed_seconds) + 120
        )
        self._guard_extension = 8
        self.steering_extensions = 1

    @property
    def elapsed_seconds(self) -> float:
        return max(0.0, self._clock() - self._started_at)

    def snapshot(self) -> dict[str, Any]:
        return {
            "complexity": self.complexity,
            "iterations": self.iterations,
            "tool_calls": self.tool_calls,
            "skipped_duplicates": self.skipped_duplicates,
            "no_progress_rounds": self.no_progress_rounds,
            "steering_extensions": self.steering_extensions,
            "tool_counts": dict(self._tool_counts),
            "family_counts": dict(self._family_counts),
            "elapsed_ms": round(self.elapsed_seconds * 1000),
            "limits": {
                "max_iterations": self._max_iterations,
                "max_tool_calls": self._max_tool_calls,
                "max_same_signature": self.limits.max_same_signature,
                "max_no_progress_rounds": self.limits.max_no_progress_rounds,
                "max_seconds": self._max_seconds,
                "max_calls_per_tool": self._max_calls_per_tool + self._guard_extension,
                "max_search_calls": self._max_search_calls + self._guard_extension,
            },
            "stop_reason": self.stop_reason,
        }

    def _stop(self, reason: str) -> str:
        if not self.stop_reason:
            self.stop_reason = reason
        return self.stop_reason
