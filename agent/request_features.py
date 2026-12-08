"""Deterministic request signals that must survive model routing failures."""

from __future__ import annotations

import ast
import json
import re
from datetime import datetime
from typing import Any, Iterable, Mapping, Optional
from agent.internal_mcp import internal_tools_for_request


_PAGE_SUBJECT_RE = re.compile(
    r"(?:前端|\bH5\b|网页|页面|界面|活动页|落地页|页面入口)",
    re.IGNORECASE,
)
_STRONG_PAGE_SUBJECT_RE = re.compile(
    r"(?:前端.{0,12}(?:页面|界面|活动页|落地页|页面入口)|\bH5\b|网页|界面|活动页|落地页)",
    re.IGNORECASE,
)
_PAGE_ACTION_RE = re.compile(
    r"(?:预览|看看|看下|看一下|效果|长什么样|展示|打开|访问|入口|玩法|模块|内容|功能|有哪些)",
    re.IGNORECASE,
)
_FRESH_ENTITY_RE = re.compile(r"(?:周年|活动|需求|版本)", re.IGNORECASE)
_FRESH_ACTION_RE = re.compile(
    r"(?:最新|今年|当前|现在|上线|发布|完成|状态|玩法|包括|有哪些|页面|预览)",
    re.IGNORECASE,
)
_REPO_YEAR_RE = re.compile(r"(?<!\d)((?:19|20)\d{2})(?!\d)")
_EXPLICIT_YEAR_RE = re.compile(r"(?<!\d)((?:19|20)\d{2})(?!\d)")
_ANNIVERSARY_NUMBER_RE = re.compile(r"(?<!\d)(\d{1,2})\s*周年")


def requires_frontend_page_preview(message: str) -> bool:
    """Return whether a page preview is part of the requested answer."""
    text = message or ""
    return bool(
        _STRONG_PAGE_SUBJECT_RE.search(text)
        or (_PAGE_SUBJECT_RE.search(text) and _PAGE_ACTION_RE.search(text))
    )


def is_freshness_sensitive_request(message: str) -> bool:
    """Detect recurring product queries where an older match is misleading."""
    text = message or ""
    return bool(_FRESH_ENTITY_RE.search(text) and _FRESH_ACTION_RE.search(text))


def teamlens_search_query(message: str) -> str:
    """Extract a concise TeamLens query instead of sending a full sentence."""
    text = (message or "").strip()
    issue = re.search(r"\b(?:REQ|BUG|TL)[-_]?\d+\b", text, re.IGNORECASE)
    if issue:
        return issue.group(0).upper()
    anniversary = _ANNIVERSARY_NUMBER_RE.search(text)
    if anniversary:
        return f"{anniversary.group(1)}周年庆"
    if "周年" in text:
        return "周年庆"
    version = re.search(r"(?:SoulChill\s*)?\d+\.\d+(?:\.\d+)?", text, re.IGNORECASE)
    if version:
        return version.group(0).strip()
    for clause in re.split(r"[，。！？,!?\n]", text):
        if "活动" not in clause:
            continue
        subject = clause.split("活动", 1)[0].strip().rstrip("的")
        subject = re.sub(r"^(?:请|帮我|麻烦|想问|查询|查下|看下|看看)+", "", subject)
        subject = subject.strip()
        if subject not in {"", "这个", "该", "当前", "最新", "今年"} and len(subject) <= 20:
            return subject + "活动"
    return ""


def required_request_tools(message: str) -> tuple[str, ...]:
    """Return tools that must stay visible for this request shape."""
    tools: list[str] = []
    if is_freshness_sensitive_request(message):
        tools.extend((
            "search", "get_requirement", "search_product_docs", "get_product_doc",
        ))
    if requires_frontend_page_preview(message):
        tools.extend(("inspect_frontend_page", "list_repos", "repo_pull"))
    tools.extend(internal_tools_for_request(message))
    return tuple(dict.fromkeys(tools))


def prioritize_required_tools(
    tool_names: Iterable[str],
    message: str,
) -> tuple[str, ...]:
    """Move deterministic requirements ahead of a bounded model catalog."""
    unique = tuple(dict.fromkeys(name for name in tool_names if name))
    required = required_request_tools(message)
    return tuple(name for name in required if name in unique) + tuple(
        name for name in unique if name not in required
    )


def _parse_payload(value: Any) -> Any:
    if isinstance(value, (dict, list)):
        parsed = value
    else:
        text = str(value or "").strip()
        if not text:
            return None
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            try:
                parsed = ast.literal_eval(text)
            except (SyntaxError, ValueError):
                return None
    if isinstance(parsed, dict) and isinstance(parsed.get("content"), list):
        parts = [
            str(item.get("text", ""))
            for item in parsed["content"]
            if isinstance(item, dict) and item.get("type") == "text"
        ]
        return _parse_payload("\n".join(parts)) if parts else parsed
    if isinstance(parsed, list) and parsed and all(
        isinstance(item, dict)
        and item.get("type") == "text"
        and isinstance(item.get("text"), str)
        for item in parsed
    ):
        return _parse_payload("\n".join(item["text"] for item in parsed))
    return parsed


def _requirement_items(value: Any) -> list[Mapping[str, Any]]:
    parsed = _parse_payload(value)
    if isinstance(parsed, list):
        items = parsed
    elif isinstance(parsed, dict):
        items = next(
            (
                parsed[key]
                for key in ("items", "results", "requirements")
                if isinstance(parsed.get(key), list)
            ),
            [],
        )
    else:
        items = []
    return [
        item for item in items
        if isinstance(item, Mapping)
        and (
            str(item.get("type", "")).lower() == "requirement"
            or "requirement" in str(item.get("url", "")).lower()
            or str(item.get("title", "")).upper().startswith("REQ-")
        )
    ]


def _freshness_rank(item: Mapping[str, Any], position: int) -> tuple[int, int, str, int]:
    title = str(item.get("title", ""))
    years = [int(value) for value in _EXPLICIT_YEAR_RE.findall(title)]
    anniversary = _ANNIVERSARY_NUMBER_RE.search(title)
    ordinal = int(anniversary.group(1)) if anniversary else 0
    updated_at = str(item.get("updatedAt") or item.get("updated_at") or "")
    return max(years, default=0), ordinal, updated_at, -position


def latest_requirement_reference(value: Any) -> Optional[dict[str, str]]:
    """Choose the newest matching requirement from a TeamLens search result."""
    items = _requirement_items(value)
    if not items:
        return None
    _, item = max(
        enumerate(items),
        key=lambda entry: _freshness_rank(entry[1], entry[0]),
    )
    requirement_id = str(item.get("id") or "").strip()
    if not requirement_id:
        return None
    return {
        "id": requirement_id,
        "title": str(item.get("title") or "").strip(),
        "status": str(item.get("status") or item.get("subtitle") or "").strip(),
    }


def page_repo_matches_current_target(
    message: str,
    repo_name: str,
    authoritative_context: str,
    *,
    current_year: Optional[int] = None,
) -> bool:
    """Reject an implicit old anniversary repo when TeamLens found a newer one."""
    repo_match = _REPO_YEAR_RE.search(repo_name or "")
    if not repo_match:
        return True

    repo_year = int(repo_match.group(1))
    explicit_years = {int(value) for value in _EXPLICIT_YEAR_RE.findall(message or "")}
    if explicit_years:
        return repo_year in explicit_years

    # An explicit sixth-anniversary request intentionally targets the 2025 page.
    requested_anniversary = _ANNIVERSARY_NUMBER_RE.search(message or "")
    if requested_anniversary:
        return int(requested_anniversary.group(1)) == 6 or repo_year >= (
            current_year or datetime.now().year
        )

    authoritative_years = {
        int(value) for value in _EXPLICIT_YEAR_RE.findall(authoritative_context or "")
    }
    if authoritative_years and max(authoritative_years) > repo_year:
        return False

    if "周年" not in (message or ""):
        return True

    latest_anniversary = max(
        (int(value) for value in _ANNIVERSARY_NUMBER_RE.findall(authoritative_context or "")),
        default=0,
    )
    if latest_anniversary <= 6:
        return True
    return repo_year >= (current_year or datetime.now().year)
