from typing import Annotated, Optional
from typing_extensions import TypedDict
from langgraph.graph.message import add_messages


class WorkingMemory(TypedDict, total=False):
    """Agent 工作记忆 — 存储分析过程中的结构化发现，减少 context 污染。"""
    task_type: str
    target_repos: list[str]
    findings: list[dict]
    hypotheses: list[str]
    confirmed: list[str]
    tools_called: list[dict]
    plan: list[str]


def _merge_working_memory(
    existing: Optional[dict],
    new: Optional[dict],
) -> dict:
    """Merge new working memory fields into existing, appending lists."""
    if not existing:
        return new or {}
    if not new:
        return existing
    merged = dict(existing)
    for key, val in new.items():
        if isinstance(val, list) and isinstance(merged.get(key), list):
            seen = {str(item) for item in merged[key]}
            for item in val:
                if str(item) not in seen:
                    merged[key].append(item)
                    seen.add(str(item))
        else:
            merged[key] = val
    return merged


class AgentState(TypedDict):
    messages: Annotated[list, add_messages]
    working_memory: Annotated[Optional[dict], _merge_working_memory]
    tool_call_count: int
