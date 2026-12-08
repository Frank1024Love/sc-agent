"""Deterministic rich-result blocks derived from trusted tool outputs."""

from __future__ import annotations

import ast
import hashlib
import json
import re
from typing import Any, Literal
from urllib.parse import urlencode


EntityType = Literal["requirement", "bug", "product_doc", "version", "task"]

MAX_ENTITY_ITEMS = 20
MAX_TABLE_ROWS = 50
MAX_GANTT_PEOPLE = 24
MAX_GANTT_TASKS = 80
MAX_DIAGRAM_NODES = 12
MAX_DIAGRAM_EDGES = 20

_ENTITY_LIST_TOOLS = {
    "list_my_requirements": "requirement",
    "list_my_bugs": "bug",
}
_ENTITY_DETAIL_TOOLS = {
    "get_requirement": "requirement",
    "get_bug": "bug",
    "get_version": "version",
}
_PAGE_FILE_RE = re.compile(
    r"(?P<path>(?:src/)?app/(?:[A-Za-z0-9_.()-]+/)*page\.(?:tsx|jsx|ts|js))"
)


def _bounded_text(value: Any, limit: int = 240) -> str:
    if value is None:
        return ""
    text = str(value).strip()
    return text[:limit]


def _stable_id(tool_name: str, kind: str, value: str) -> str:
    digest = hashlib.sha256(f"{tool_name}:{kind}:{value}".encode()).hexdigest()[:12]
    return f"{kind}:{digest}"


def _parse_tool_result(result: Any) -> Any:
    if isinstance(result, (dict, list)):
        parsed = result
    elif not isinstance(result, str):
        return None
    else:
        text = result.strip()
        if not text or len(text) > 2_000_000:
            return None
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            try:
                parsed = ast.literal_eval(text)
                parsed = parsed if isinstance(parsed, (dict, list)) else None
            except (SyntaxError, ValueError):
                return None
    if isinstance(parsed, dict) and isinstance(parsed.get("content"), list):
        text_parts = [
            item.get("text", "")
            for item in parsed["content"]
            if isinstance(item, dict) and item.get("type") == "text"
        ]
        if text_parts:
            return _parse_tool_result("\n".join(text_parts))
    if isinstance(parsed, list) and parsed and all(
        isinstance(item, dict) and item.get("type") == "text" and isinstance(item.get("text"), str)
        for item in parsed
    ):
        return _parse_tool_result("\n".join(item["text"] for item in parsed))
    return parsed


def _items(value: Any, *keys: str) -> list[dict[str, Any]]:
    if isinstance(value, list):
        return [item for item in value if isinstance(item, dict)]
    if not isinstance(value, dict):
        return []
    for key in keys:
        nested = value.get(key)
        if isinstance(nested, list):
            return [item for item in nested if isinstance(item, dict)]
    return []


def _member_name(item: dict[str, Any], *keys: str) -> str:
    for key in keys:
        member = item.get(key)
        if isinstance(member, dict):
            name = _bounded_text(member.get("name"), 80)
            if name:
                return name
    return ""


def _date_value(value: Any) -> str:
    text = _bounded_text(value, 40)
    return text[:10] if len(text) >= 10 else text


def _requirement_schedule(requirement: dict[str, Any]) -> tuple[str, str, int]:
    starts: list[str] = []
    ends: list[str] = []
    tasks = _items(requirement.get("tasks"))
    for task in tasks:
        start = _date_value(task.get("plannedStart"))
        end = _date_value(task.get("plannedEnd") or task.get("plannedStart"))
        if start:
            starts.append(start)
        if end:
            ends.append(end)
    fallback_start = _date_value(requirement.get("plannedStart"))
    fallback_end = _date_value(requirement.get("plannedEnd"))
    if fallback_start:
        starts.append(fallback_start)
    if fallback_end:
        ends.append(fallback_end)
    return (
        min(starts) if starts else "",
        max(ends) if ends else "",
        len(tasks),
    )


def _compact_version_result(parsed: Any) -> dict[str, Any] | None:
    if not isinstance(parsed, dict):
        return None
    version_id = _bounded_text(parsed.get("id"), 128)
    version_name = _bounded_text(parsed.get("name"), 180)
    if not version_id or not version_name:
        return None

    requirements = []
    schedule_starts: list[str] = []
    schedule_ends: list[str] = []
    scheduled_tasks = 0
    total_tasks = 0
    for requirement in _items(parsed, "requirements")[:MAX_TABLE_ROWS]:
        start, end, task_count = _requirement_schedule(requirement)
        if start:
            schedule_starts.append(start)
        if end:
            schedule_ends.append(end)
        tasks = []
        for task in _items(requirement.get("tasks"))[:MAX_GANTT_TASKS]:
            task_start = _date_value(task.get("plannedStart"))
            task_end = _date_value(task.get("plannedEnd") or task.get("plannedStart"))
            if task_start:
                scheduled_tasks += 1
            tasks.append({
                "id": _bounded_text(task.get("id"), 128),
                "title": _bounded_text(task.get("title"), 160),
                "status": _bounded_text(task.get("status"), 40),
                "assignee": _member_name(task, "assignee"),
                "team": _bounded_text(
                    task.get("customTeam", {}).get("name")
                    if isinstance(task.get("customTeam"), dict)
                    else "",
                    80,
                ),
                "plannedStart": task_start or None,
                "plannedEnd": task_end or None,
                "estimatedDays": task.get("estimatedDays"),
            })
        total_tasks += task_count
        requirements.append({
            "id": _bounded_text(requirement.get("id"), 128),
            "seq": requirement.get("seq"),
            "title": _bounded_text(requirement.get("title"), 180),
            "priority": _bounded_text(requirement.get("priority"), 20),
            "status": _bounded_text(requirement.get("status"), 60),
            "owner": _member_name(requirement, "assignee", "productOwner"),
            "plannedStart": start or None,
            "plannedEnd": end or None,
            "taskCount": task_count,
            "tasks": tasks,
        })

    milestones = [
        {
            "name": _bounded_text(item.get("name") or item.get("title"), 120),
            "targetDate": _date_value(item.get("targetDate")),
        }
        for item in _items(parsed, "milestones")[:20]
    ]
    bugs = _items(parsed, "bugs")
    return {
        "version": {
            "id": version_id,
            "name": version_name,
            "status": _bounded_text(parsed.get("status"), 60),
            "lead": _member_name(parsed, "lead"),
            "startDate": _date_value(parsed.get("startDate")) or None,
            "endDate": _date_value(parsed.get("endDate")) or None,
            "phases": parsed.get("phases"),
            "milestones": milestones,
        },
        "schedule": {
            "plannedStart": min(schedule_starts) if schedule_starts else None,
            "plannedEnd": max(schedule_ends) if schedule_ends else None,
            "taskCount": total_tasks,
            "scheduledTaskCount": scheduled_tasks,
            "source": "requirements.tasks",
        },
        "requirementCount": len(requirements),
        "requirements": requirements,
        "bugCount": len(bugs),
    }


def format_tool_result_for_model(tool_name: str, result: Any) -> str:
    """Keep exact version membership and schedule facts within model context."""
    raw = result if isinstance(result, str) else str(result)
    if tool_name != "get_version":
        return raw
    compact = _compact_version_result(_parse_tool_result(result))
    if compact is None:
        return raw
    return json.dumps(compact, ensure_ascii=False, indent=2, default=str)


def _entity_href(entity_type: EntityType, entity_id: str) -> str:
    if entity_type == "requirement":
        return f"/board?req={entity_id}"
    if entity_type == "bug":
        return f"/bugs?detail={entity_id}"
    if entity_type == "product_doc":
        return f"/product-docs/{entity_id}"
    if entity_type == "version":
        return f"/versions/{entity_id}"
    return ""


def _entity_item(item: dict[str, Any], entity_type: EntityType) -> dict[str, Any] | None:
    entity_id = _bounded_text(item.get("id"), 128)
    title = _bounded_text(item.get("title") or item.get("name"), 180)
    if not entity_id or not title:
        return None
    seq = item.get("seq")
    prefix = "BUG" if entity_type == "bug" else "REQ"
    code = f"{prefix}-{int(seq):03d}" if isinstance(seq, int) else ""
    assignee = item.get("assignee") if isinstance(item.get("assignee"), dict) else {}
    version = item.get("version") if isinstance(item.get("version"), dict) else {}
    subtitle = " · ".join(filter(None, (
        code,
        _bounded_text(assignee.get("name"), 60),
        _bounded_text(version.get("name"), 80),
    )))
    return {
        "id": entity_id,
        "entity_type": entity_type,
        "title": title,
        "subtitle": subtitle,
        "status": _bounded_text(item.get("status"), 60),
        "priority": _bounded_text(item.get("priority"), 20),
        "href": _entity_href(entity_type, entity_id),
        "selectable": entity_type in {"requirement", "bug", "product_doc", "version"},
    }


def _entity_blocks(tool_name: str, parsed: Any) -> list[dict[str, Any]]:
    entity_type = _ENTITY_LIST_TOOLS.get(tool_name) or _ENTITY_DETAIL_TOOLS.get(tool_name)
    if not entity_type:
        return []
    raw_items = (
        _items(parsed, "items")
        if tool_name in _ENTITY_LIST_TOOLS
        else [parsed] if isinstance(parsed, dict) else []
    )
    entities = [
        entity
        for item in raw_items[:MAX_ENTITY_ITEMS]
        if (entity := _entity_item(item, entity_type)) is not None
    ]
    if not entities:
        return []
    labels = {"requirement": "需求", "bug": "Bug", "version": "版本"}
    label = labels.get(entity_type, "项目")
    return [{
        "version": 1,
        "id": _stable_id(tool_name, "entities", ",".join(item["id"] for item in entities)),
        "type": "entity_list",
        "title": f"{label}{'列表' if len(entities) > 1 else '详情'}",
        "source": "teamlens",
        "data": {"items": entities},
    }]


def _document_entry(item: dict[str, Any]) -> dict[str, Any] | None:
    doc_id = _bounded_text(item.get("id"), 128)
    title = _bounded_text(item.get("title"), 180)
    if not doc_id or not title:
        return None
    return {
        "id": doc_id,
        "entity_type": "product_doc",
        "title": title,
        "summary": _bounded_text(item.get("summary"), 320),
        "category": _bounded_text(item.get("category"), 40),
        "updated_at": _bounded_text(item.get("updatedAt") or item.get("lastSyncedAt"), 60),
        "href": _entity_href("product_doc", doc_id),
        "source_url": _bounded_text(item.get("dingtalkUrl"), 1000),
        "source": "dingtalk" if item.get("dingtalkUrl") else "teamlens",
        "selectable": True,
    }


def _document_blocks(
    tool_name: str,
    tool_args: dict[str, Any],
    parsed: Any,
) -> list[dict[str, Any]]:
    if tool_name not in {"search_product_docs", "get_product_doc"}:
        return []
    if tool_name == "search_product_docs" and not str(
        tool_args.get("search") or tool_args.get("query") or ""
    ).strip():
        return []
    raw_docs = _items(parsed, "docs") if tool_name == "search_product_docs" else [parsed]
    documents = []
    for item in raw_docs[:MAX_ENTITY_ITEMS]:
        if not isinstance(item, dict):
            continue
        if (entry := _document_entry(item)) is not None:
            documents.append(entry)
    if not documents:
        return []
    return [{
        "version": 1,
        "id": _stable_id(tool_name, "documents", ",".join(item["id"] for item in documents)),
        "type": "document",
        "title": "相关文档",
        "source": "teamlens",
        "data": {"documents": documents},
    }]


_DOC_TITLE_EXT_RE = re.compile(r"\.(adoc|md|markdown|docx?|pdf|txt)$", re.IGNORECASE)


def _title_cited_in(title: str, answer: str) -> bool:
    """A document counts as cited when its title (or extension-less stem)
    appears verbatim in the final answer. Short titles are rejected to avoid
    accidental substring matches."""
    title = title.strip()
    if len(title) >= 4 and title in answer:
        return True
    stem = _DOC_TITLE_EXT_RE.sub("", title).strip()
    return len(stem) >= 4 and stem in answer


def _iter_recovered_doc_dicts(content: str) -> list[dict[str, Any]]:
    """Extract doc dicts from evidence content that may be truncated JSON.

    Evidence previews are hard-capped (12k chars), so the outer JSON object is
    often incomplete. Scan for decodable inner objects instead of failing.
    """
    docs: list[dict[str, Any]] = []
    decoder = json.JSONDecoder()
    index = 0
    while True:
        start = content.find("{", index)
        if start < 0:
            break
        try:
            obj, end = decoder.raw_decode(content[start:])
        except json.JSONDecodeError:
            index = start + 1
            continue
        index = start + max(end, 1)
        if not isinstance(obj, dict):
            continue
        if obj.get("id") and obj.get("title"):
            docs.append(obj)
        else:
            docs.extend(item for item in _items(obj, "docs") if item.get("id") and item.get("title"))
    return docs


def build_cited_document_blocks(
    answer_text: str,
    evidence_contents: list[str],
) -> list[dict[str, Any]]:
    """Build the single end-of-answer document card from cited evidence only.

    Per-search "相关文档" cards showed every raw keyword hit, which users read
    as the answer's references. This replaces them: only documents whose title
    the model actually cited in the final answer are published, deduplicated
    across all search rounds.
    """
    if not answer_text or not evidence_contents:
        return []
    seen: dict[str, dict[str, Any]] = {}
    for content in evidence_contents:
        text = (content or "").strip()
        if not text:
            continue
        raw_docs: list[dict[str, Any]] = []
        parsed = _parse_tool_result(text)
        if parsed is not None:
            raw_docs = [item for item in _items(parsed, "docs") if isinstance(item, dict)]
            if not raw_docs and isinstance(parsed, dict) and parsed.get("id") and parsed.get("title"):
                raw_docs = [parsed]
        if not raw_docs:
            raw_docs = _iter_recovered_doc_dicts(text)
        for item in raw_docs:
            entry = _document_entry(item)
            if entry is None or entry["id"] in seen:
                continue
            if _title_cited_in(entry["title"], answer_text):
                seen[entry["id"]] = entry
    documents = list(seen.values())[:MAX_ENTITY_ITEMS]
    if not documents:
        return []
    return [{
        "version": 1,
        "id": _stable_id("cited_documents", "documents", ",".join(item["id"] for item in documents)),
        "type": "document",
        "title": "引用文档",
        "source": "teamlens",
        "data": {"documents": documents},
    }]


def _schedule_page_blocks(tool_name: str, tool_args: dict[str, Any], parsed: Any) -> list[dict[str, Any]]:
    if tool_name not in {"get_gantt", "get_schedule"}:
        return []
    version_names: set[str] = set()
    if tool_name == "get_gantt":
        for person in _items(parsed)[:MAX_GANTT_PEOPLE]:
            for task in _items(person.get("tasks")):
                version = task.get("version") if isinstance(task.get("version"), dict) else {}
                version_name = _bounded_text(version.get("name"), 80)
                if version_name:
                    version_names.add(version_name)
    else:
        for requirement in _items(parsed)[:MAX_TABLE_ROWS]:
            version = requirement.get("version") if isinstance(requirement.get("version"), dict) else {}
            version_name = _bounded_text(version.get("name"), 80)
            if version_name:
                version_names.add(version_name)
    query_params: dict[str, str] = {"embed": "true"}
    if tool_args.get("versionId"):
        query_params["version"] = _bounded_text(tool_args["versionId"], 128)
    if tool_args.get("month"):
        query_params["month"] = _bounded_text(tool_args["month"], 10)
    href = "/schedule?" + urlencode(query_params)
    version_label = "、".join(sorted(version_names)[:2])
    return [{
        "version": 1,
        "id": _stable_id(tool_name, "page", href),
        "type": "page_preview",
        "title": f"TeamLens 排期页面 · {version_label}" if version_label else "TeamLens 排期页面",
        "source": "teamlens",
        "data": {"pages": [{
            "title": "排期管理",
            "href": href,
            "previewable": True,
            "device": "desktop",
        }]},
    }]


def _version_overview_blocks(tool_name: str, parsed: Any) -> list[dict[str, Any]]:
    if tool_name != "get_version" or not isinstance(parsed, dict):
        return []
    requirements = _items(parsed, "requirements")[:MAX_TABLE_ROWS]
    version_id = _bounded_text(parsed.get("id"), 128)
    version_name = _bounded_text(parsed.get("name"), 180)
    if not requirements or not version_id:
        return []

    schedule_blocks = _schedule_page_blocks(
        "get_schedule",
        {"versionId": version_id},
        requirements,
    )
    for block in schedule_blocks:
        block["title"] = f"TeamLens 排期页面 · {version_name}" if version_name else "TeamLens 排期页面"

    rows = []
    entities = []
    for requirement in requirements:
        entity = _entity_item(requirement, "requirement")
        if entity is not None:
            entities.append(entity)
        start, end, task_count = _requirement_schedule(requirement)
        seq = requirement.get("seq")
        code = f"REQ-{int(seq):03d}" if isinstance(seq, int) else "-"
        date_range = f"{start} ～ {end}" if start and end else start or end or "未排期"
        rows.append({
            "需求": f"{code} { _bounded_text(requirement.get('title'), 180) }".strip(),
            "优先级": _bounded_text(requirement.get("priority"), 20) or "-",
            "状态": _bounded_text(requirement.get("status"), 60) or "-",
            "负责人": _member_name(requirement, "assignee", "productOwner") or "-",
            "任务数": task_count,
            "排期": date_range,
        })

    blocks = list(schedule_blocks)
    if rows:
        blocks.append({
            "version": 1,
            "id": _stable_id(tool_name, "version-table", version_id),
            "type": "table",
            "title": f"{version_name} 需求与排期" if version_name else "版本需求与排期",
            "source": "teamlens",
            "data": {"rows": rows},
        })
    if entities:
        blocks.append({
            "version": 1,
            "id": _stable_id(tool_name, "version-requirements", version_id),
            "type": "entity_list",
            "title": f"版本需求（{len(entities)}）",
            "source": "teamlens",
            "data": {"items": entities},
        })
    return blocks


def _bug_stats_blocks(tool_name: str, parsed: Any) -> list[dict[str, Any]]:
    if tool_name not in {"bug_stats", "bug_density_report"} or not isinstance(parsed, dict):
        return []
    status_distribution = parsed.get("statusDistribution")
    priority_distribution = parsed.get("priorityDistribution")
    blocks = []
    for distribution, title, id_suffix in (
        (status_distribution, "Bug 状态分布", "status-chart"),
        (priority_distribution, "Bug 优先级分布", "priority-chart"),
    ):
        if not isinstance(distribution, dict):
            continue
        series = [
            {"label": _bounded_text(label, 60), "value": value}
            for label, value in distribution.items()
            if isinstance(value, (int, float)) and value >= 0
        ][:8]
        if series:
            blocks.append({
                "version": 1,
                "id": _stable_id(tool_name, id_suffix, json.dumps(series, sort_keys=True)),
                "type": "chart",
                "title": title,
                "source": "teamlens",
                "data": {"kind": "bar", "series": series},
            })

    rows = []
    for item in _items(parsed.get("byProject"))[:MAX_TABLE_ROWS]:
        rows.append({
            "项目": _bounded_text(item.get("name"), 100),
            "Bug总数": item.get("total", 0),
            "待处理": item.get("open", 0),
        })
    if not rows:
        for item in _items(parsed.get("byAssignee"))[:MAX_TABLE_ROWS]:
            rows.append({
                "负责人": _bounded_text(item.get("name"), 100),
                "Bug总数": item.get("total", 0),
                "待处理": item.get("open", 0),
                "已解决": item.get("resolved", 0),
            })
    if rows:
        blocks.append({
            "version": 1,
            "id": _stable_id(tool_name, "table", json.dumps(rows, sort_keys=True, ensure_ascii=False)),
            "type": "table",
            "title": "Bug 统计",
            "source": "teamlens",
            "data": {"rows": rows},
        })
    return blocks


def _page_blocks(tool_name: str, tool_args: dict[str, Any], result: Any) -> list[dict[str, Any]]:
    if tool_name == "inspect_frontend_page":
        parsed = _parse_tool_result(result)
        if not isinstance(parsed, dict) or parsed.get("ok") is not True:
            return []
        title = _bounded_text(parsed.get("title"), 180)
        repo = _bounded_text(parsed.get("repo"), 500)
        source_path = _bounded_text(parsed.get("source_path"), 500)
        framework = _bounded_text(parsed.get("framework"), 40)
        device = _bounded_text(parsed.get("device"), 20)
        pages = []
        for item in _items(parsed, "environments")[:2]:
            href = _bounded_text(item.get("url"), 1000)
            environment = _bounded_text(item.get("environment"), 40)
            if not href.startswith("https://"):
                continue
            pages.append({
                "title": title or repo.split("/")[-1],
                "href": href,
                "source_path": source_path,
                "previewable": item.get("available") is not False,
                "available": item.get("available"),
                "environment": environment,
                "repo": repo,
                "framework": framework,
                "device": device,
            })
        if not pages:
            return []
        return [{
            "version": 1,
            "id": _stable_id(tool_name, "pages", ",".join(page["href"] for page in pages)),
            "type": "page_preview",
            "title": "前端页面预览",
            "source": "code",
            "data": {"pages": pages},
        }]

    if tool_name in {"get_gantt", "get_schedule"} or not isinstance(result, str):
        return []
    repo = _bounded_text(
        tool_args.get("repo_name")
        or tool_args.get("repoName")
        or tool_args.get("repo")
        or tool_args.get("project_path")
        or tool_args.get("projectPath"),
        500,
    ).lower()
    if "teamlens" not in repo:
        return []
    pages = []
    seen = set()
    for match in _PAGE_FILE_RE.finditer(result):
        source_path = match.group("path")
        route_path = re.sub(r"^(?:src/)?app/", "", source_path)
        route_path = re.sub(r"/page\.(?:tsx|jsx|ts|js)$", "", route_path)
        if not route_path or any(part.startswith(("[", "(")) for part in route_path.split("/")):
            continue
        href = "/" + route_path
        if href in seen:
            continue
        seen.add(href)
        pages.append({
            "title": route_path.replace("-", " ").replace("/", " / "),
            "href": href,
            "source_path": source_path,
            "previewable": True,
            "device": "desktop",
        })
        if len(pages) >= 4:
            break
    if not pages:
        return []
    return [{
        "version": 1,
        "id": _stable_id(tool_name, "pages", ",".join(page["href"] for page in pages)),
        "type": "page_preview",
        "title": "相关前端页面",
        "source": "code",
        "data": {"pages": pages},
    }]


def _diagram_blocks(tool_name: str, parsed: Any) -> list[dict[str, Any]]:
    if tool_name != "render_diagram" or not isinstance(parsed, dict) or parsed.get("ok") is not True:
        return []
    kind = _bounded_text(parsed.get("kind"), 24)
    title = _bounded_text(parsed.get("title"), 180)
    if kind not in {"architecture", "flow", "sequence", "process"} or not title:
        return []

    nodes = []
    node_ids: set[str] = set()
    for item in _items(parsed, "nodes")[:MAX_DIAGRAM_NODES]:
        node_id = _bounded_text(item.get("id"), 64)
        label = _bounded_text(item.get("label"), 100)
        if not node_id or not label or node_id in node_ids:
            continue
        node_ids.add(node_id)
        nodes.append({
            "id": node_id,
            "label": label,
            "subtitle": _bounded_text(item.get("subtitle"), 160),
            "group": _bounded_text(item.get("group"), 60),
            "emphasis": item.get("emphasis") is True,
        })
    if len(nodes) < 2:
        return []

    edges = []
    for item in _items(parsed, "edges")[:MAX_DIAGRAM_EDGES]:
        source = _bounded_text(item.get("from"), 64)
        target = _bounded_text(item.get("to"), 64)
        if source not in node_ids or target not in node_ids or source == target:
            continue
        edges.append({
            "from": source,
            "to": target,
            "label": _bounded_text(item.get("label"), 80),
            "style": "dashed" if item.get("style") == "dashed" else "solid",
        })
    identity = json.dumps(
        {"kind": kind, "nodes": nodes, "edges": edges},
        sort_keys=True,
        ensure_ascii=False,
    )
    return [{
        "version": 1,
        "id": _stable_id(tool_name, "diagram", identity),
        "type": "diagram",
        "title": title,
        "source": "analysis",
        "data": {"kind": kind, "nodes": nodes, "edges": edges},
    }]


def build_rich_result_blocks(
    tool_name: str,
    tool_args: dict[str, Any] | None,
    result: Any,
) -> list[dict[str, Any]]:
    """Return bounded, renderer-safe blocks for one successful tool result."""
    args = tool_args if isinstance(tool_args, dict) else {}
    parsed = _parse_tool_result(result)
    blocks = [
        *_version_overview_blocks(tool_name, parsed),
        *_entity_blocks(tool_name, parsed),
        *_document_blocks(tool_name, args, parsed),
        *_schedule_page_blocks(tool_name, args, parsed),
        *_bug_stats_blocks(tool_name, parsed),
        *_page_blocks(tool_name, args, result),
        *_diagram_blocks(tool_name, parsed),
    ]
    return blocks[:8]


def format_selected_context(selected_context: list[dict[str, str]] | None) -> str:
    """Build a prompt scope from validated stable references, never card content."""
    if not selected_context:
        return ""
    lines = [
        "用户显式选择了以下 TeamLens 对象。本轮分析范围仅限这些对象；",
        "必须按实体 ID 重新调用只读工具获取最新详情，不能根据卡片标题猜测内容：",
        "其中 product_doc 必须调用 get_product_doc 读取正文后再分析。",
    ]
    for item in selected_context[:20]:
        lines.append(f"- {item['entity_type']}: {item['entity_id']}")
    return "\n".join(lines)
