"""Deterministic config follow-ups discovered from code evidence."""

from __future__ import annotations

import json
import re
from typing import Any

from agent.retrieval import RetrievalSession


_CONFIG_KEY_RE = re.compile(r"\bSC_API\.[A-Za-z0-9_.-]+\b")
_APP_KEY_RE = re.compile(
    r"\bappKey\s*[:=]\s*[\"']?([A-Za-z0-9_.-]+)",
    re.IGNORECASE,
)
_APP_KEY_BY_REPO = {
    "fproject-api": "momo.live.fproject.api.fproject-api",
}


def _config_payload(item: Any) -> dict[str, Any]:
    if item.tool_name != "query_pangu_config":
        return {}
    try:
        payload = json.loads(item.content or "{}")
    except (json.JSONDecodeError, TypeError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _has_actual_environment_state(payload: dict[str, Any]) -> bool:
    environments = payload.get("environments")
    if not isinstance(environments, dict):
        return False
    return any(
        isinstance(value, dict) and value.get("status") in {"found", "missing"}
        for value in environments.values()
    )


def _repo_app_key(item: Any) -> str:
    args = item.tool_args if isinstance(item.tool_args, dict) else {}
    repo = str(args.get("repo_name") or args.get("repo") or "").strip()
    if repo in _APP_KEY_BY_REPO:
        return _APP_KEY_BY_REPO[repo]
    match = _APP_KEY_RE.search(item.content or "")
    return match.group(1) if match else ""


def _requested_config_keys(session: RetrievalSession) -> set[str]:
    """Prefer explicitly requested keys over unrelated constants in a file."""
    return set(_CONFIG_KEY_RE.findall(session.plan.goal or ""))


def discover_config_followups(
    session: RetrievalSession,
    *,
    max_queries: int = 6,
) -> tuple[dict[str, str], ...]:
    """Return exact, not-yet-queried Pangu calls derived from code evidence."""
    if max_queries <= 0:
        return ()

    resolved = {
        (
            str(item.tool_args.get("config_key", "")),
            str(item.tool_args.get("app_key", "")),
        )
        for item in (session.store.full_item(item) for item in session.store.items)
        if isinstance(item.tool_args, dict)
        and _has_actual_environment_state(_config_payload(item))
    }
    followups: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    requested_keys = _requested_config_keys(session)
    for item in session.store.successful_items:
        item = session.store.full_item(item)
        if item.source != "code":
            continue
        app_key = _repo_app_key(item)
        if not app_key:
            continue
        for config_key in _CONFIG_KEY_RE.findall(item.content or ""):
            if requested_keys and config_key not in requested_keys:
                continue
            identity = (config_key, app_key)
            if identity in resolved or identity in seen:
                continue
            seen.add(identity)
            followups.append({
                "config_key": config_key,
                "app_key": app_key,
                "environment": "all",
            })
            if len(followups) >= max_queries:
                return tuple(followups)
    return tuple(followups)


def discovered_config_dependencies(
    session: RetrievalSession,
) -> tuple[tuple[str, str], ...]:
    """Return exact config/app pairs referenced by successful code evidence."""
    dependencies: list[tuple[str, str]] = []
    requested_keys = _requested_config_keys(session)
    for item in session.store.successful_items:
        item = session.store.full_item(item)
        if item.source != "code":
            continue
        app_key = _repo_app_key(item)
        if not app_key:
            continue
        for config_key in _CONFIG_KEY_RE.findall(item.content or ""):
            if requested_keys and config_key not in requested_keys:
                continue
            identity = (config_key, app_key)
            if identity not in dependencies:
                dependencies.append(identity)
    return tuple(dependencies)


def unresolved_config_dependencies(
    session: RetrievalSession,
) -> tuple[tuple[str, str], ...]:
    """Return discovered configuration dependencies without a real value."""
    resolved: set[tuple[str, str]] = set()
    for item in session.store.successful_items:
        item = session.store.full_item(item)
        if item.tool_name != "query_pangu_config" or not isinstance(item.tool_args, dict):
            continue
        payload = _config_payload(item)
        if not _has_actual_environment_state(payload):
            continue
        resolved.add((
            str(item.tool_args.get("config_key", "")),
            str(item.tool_args.get("app_key", "")),
        ))
    return tuple(
        identity for identity in discovered_config_dependencies(session)
        if identity not in resolved
    )


def render_config_value_bindings(session: RetrievalSession) -> str:
    """Render authoritative values/absence so synthesis can execute code paths."""
    lines: list[str] = []
    for item in session.store.items:
        item = session.store.full_item(item)
        if not isinstance(item.tool_args, dict):
            continue
        payload = _config_payload(item)
        environments = payload.get("environments")
        if not isinstance(environments, dict):
            continue
        config_key = str(item.tool_args.get("config_key", ""))
        app_key = str(item.tool_args.get("app_key", ""))
        for environment, state in environments.items():
            if not isinstance(state, dict):
                continue
            status = str(state.get("status", ""))
            if status == "found":
                value = json.dumps(
                    state.get("value"), ensure_ascii=False, sort_keys=True, default=str,
                )
                lines.append(
                    f"- {config_key} | app={app_key} | env={environment} | "
                    f"实际配置值={value}；必须把此值代入代码后再判断分支/公式"
                )
            elif status == "missing":
                lines.append(
                    f"- {config_key} | app={app_key} | env={environment} | "
                    "配置服务确认未设置；必须使用代码中该 accessor 的默认值代入，"
                    "且需要同时引用默认值所在代码"
                )
            elif status == "unreachable":
                lines.append(
                    f"- {config_key} | app={app_key} | env={environment} | "
                    "配置服务不可达；不得对该环境给出配置相关确定性结论"
                )
    if not lines:
        return ""
    return "[配置值闭环]\n" + "\n".join(dict.fromkeys(lines))
