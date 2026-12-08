"""Renderer-safe diagram tool for TeamLens rich results."""

from __future__ import annotations

import json
import re
from typing import Any

from langchain_core.tools import tool


def _coerce_json_list(value: Any, field: str) -> tuple[list, str | None]:
    """接受 JSON 字符串或原生 list；返回 (列表, 错误信息)。

    schema 使用字符串参数：MOAI 网关把工具 schema 转成 Gemini 原生格式时，
    任何 type:array 参数都会 400（items: missing field），流式与非流式一致，
    因此不能在工具签名中暴露数组/对象数组。
    """
    if isinstance(value, list):
        return value, None
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return [], f"{field} 必须是合法 JSON 数组字符串"
        if isinstance(parsed, list):
            return parsed, None
        return [], f"{field} 必须是 JSON 数组"
    return [], f"{field} 必须是 JSON 数组字符串"


_ALLOWED_KINDS = {"architecture", "flow", "sequence", "process"}
_ID_RE = re.compile(r"^[A-Za-z0-9:_-]{1,64}$")
_MAX_NODES = 9
_MAX_EDGES = 20
_MERMAID_FENCE_RE = re.compile(
    r"```mermaid[^\n]*\n(?P<body>[\s\S]*?)```",
    re.IGNORECASE,
)
_MERMAID_HEADER_RE = re.compile(
    r"^(?:graph|flowchart)\s+(?:TD|TB|LR|RL|BT)\s*$",
    re.IGNORECASE,
)
_MERMAID_NODE_PATTERNS = (
    (re.compile(r"(?P<id>[A-Za-z][A-Za-z0-9:_-]{0,63})\s*\[\[(?P<label>.*?)\]\]"), False),
    (re.compile(r"(?P<id>[A-Za-z][A-Za-z0-9:_-]{0,63})\s*\(\((?P<label>.*?)\)\)"), False),
    (re.compile(r"(?P<id>[A-Za-z][A-Za-z0-9:_-]{0,63})\s*\[(?P<label>.*?)\]"), False),
    (re.compile(r"(?P<id>[A-Za-z][A-Za-z0-9:_-]{0,63})\s*\{(?P<label>.*?)\}"), True),
    (re.compile(r"(?P<id>[A-Za-z][A-Za-z0-9:_-]{0,63})\s*\((?P<label>.*?)\)"), False),
)
_MERMAID_EDGE_PATTERNS = (
    re.compile(
        r"^(?P<from>[A-Za-z][A-Za-z0-9:_-]{0,63})\s*--\s*(?P<label>.+?)\s*-->\s*"
        r"(?P<to>[A-Za-z][A-Za-z0-9:_-]{0,63})$"
    ),
    re.compile(
        r"^(?P<from>[A-Za-z][A-Za-z0-9:_-]{0,63})\s*-->\|(?P<label>.+?)\|\s*"
        r"(?P<to>[A-Za-z][A-Za-z0-9:_-]{0,63})$"
    ),
    re.compile(
        r"^(?P<from>[A-Za-z][A-Za-z0-9:_-]{0,63})\s*-->\s*"
        r"(?P<to>[A-Za-z][A-Za-z0-9:_-]{0,63})$"
    ),
)
_UNSAFE_MERMAID_RE = re.compile(
    r"%%\{|\b(?:click|href|linkStyle|classDef|style|subgraph)\b|"
    r"<\s*/?\s*(?!br\s*/?\s*>)[A-Za-z]|https?://|javascript\s*:|url\s*\(",
    re.IGNORECASE,
)


def _text(value: Any, limit: int) -> str:
    return str(value or "").strip()[:limit]


def _mermaid_title(content: str, fence_start: int) -> str:
    for raw_line in reversed(content[:fence_start].splitlines()[-6:]):
        line = re.sub(r"^[#>*\s-]+", "", raw_line).strip()
        line = re.sub(r"(?:如下|如图)?[：:]$", "", line).strip()
        if line:
            return _text(line, 80)
    return "流程图"


def _mermaid_node(label: str, node_id: str, emphasis: bool) -> dict[str, Any]:
    parts = [
        re.sub(r"^[\"']|[\"']$", "", part).strip()
        for part in re.split(r"<br\s*/?>", label, flags=re.IGNORECASE)
    ]
    parts = [part for part in parts if part]
    node: dict[str, Any] = {
        "id": node_id,
        "label": _text(parts[0] if parts else node_id, 100),
    }
    if len(parts) > 1:
        node["subtitle"] = _text(" · ".join(parts[1:]), 160)
    if emphasis:
        node["emphasis"] = True
    return node


def recover_mermaid_diagram(content: str) -> tuple[str, dict[str, Any], str] | None:
    """Convert a small flowchart fence into the existing safe diagram tool result.

    This is a last-line compatibility guard for models that ignore the prompt and
    write Mermaid directly. Unsupported or active Mermaid syntax is left untouched.
    """
    match = _MERMAID_FENCE_RE.search(content or "")
    if not match:
        return None
    body = match.group("body").strip()
    if len(body) > 12_000 or _UNSAFE_MERMAID_RE.search(body):
        return None
    lines = [line.strip() for line in body.splitlines() if line.strip()]
    if not lines or len(lines) > 100 or not _MERMAID_HEADER_RE.fullmatch(lines[0]):
        return None

    nodes: dict[str, dict[str, Any]] = {}
    edges: list[dict[str, Any]] = []
    for raw_line in lines[1:]:
        if raw_line.startswith("%%"):
            continue
        normalized = raw_line
        for node_pattern, emphasis in _MERMAID_NODE_PATTERNS:
            def replace_node(node_match: re.Match[str]) -> str:
                node_id = node_match.group("id")
                nodes[node_id] = _mermaid_node(
                    node_match.group("label"), node_id, emphasis,
                )
                return node_id

            normalized = node_pattern.sub(replace_node, normalized)

        edge_match = None
        for edge_pattern in _MERMAID_EDGE_PATTERNS:
            edge_match = edge_pattern.fullmatch(normalized)
            if edge_match:
                break
        if edge_match:
            edge = {
                "from": edge_match.group("from"),
                "to": edge_match.group("to"),
            }
            label = edge_match.groupdict().get("label")
            if label:
                edge["label"] = _text(label, 80)
            edges.append(edge)
            continue
        if normalized not in nodes:
            return None

    referenced_ids = {edge[key] for edge in edges for key in ("from", "to")}
    if len(nodes) < 2 or len(nodes) > _MAX_NODES or not edges:
        return None
    if not referenced_ids.issubset(nodes):
        return None

    tool_args = {
        "kind": "flow",
        "title": _mermaid_title(content, match.start()),
        "nodes": json.dumps(list(nodes.values()), ensure_ascii=False),
        "edges": json.dumps(edges[:_MAX_EDGES], ensure_ascii=False),
    }
    tool_result = render_diagram.invoke(tool_args)
    try:
        if json.loads(tool_result).get("ok") is not True:
            return None
    except (json.JSONDecodeError, AttributeError):
        return None
    cleaned = (content[:match.start()] + content[match.end():]).strip()
    return cleaned, tool_args, tool_result


def strip_mermaid_diagrams(content: str) -> str:
    return _MERMAID_FENCE_RE.sub("", content or "").strip()


@tool
def render_diagram(
    kind: str,
    title: str,
    nodes: str,
    edges: str,
) -> str:
    """生成 TeamLens 可视化图形富结果，不生成图片或任意 HTML。

    仅当图形能明显提升代码调用链、技术方案、系统流程或架构关系的可读性时调用。
    用户明确要求画图时至少需要 2 个有效节点；architecture 至少需要 3 个稳定组件和
    2 个层级/边界；sequence 至少需要 3 个参与方和 2 次调用/返回；flow 至少需要 2 个
    条件分支或 4 个连续步骤/状态；process 至少需要 3 个角色、阶段或交接点。达到阈值且
    证据完整时应调用。简单事实、单函数、短列表、2 个简单步骤和单项结论不要调用。
    页面查询优先调用 inspect_frontend_page，不要用架构图替代页面预览。节点按阅读顺序
    传入，建议 4-9 个节点，最多 9 个；连线最多 20 条。architecture 必须表示稳定的系统
    分层/边界，不能把代码类和工具方法平铺成“架构”；sequence 表示随时间的调用；
    flow 表示判断与分支；process 表示跨角色步骤。

    Args:
        kind: 图形类型，只能是 architecture、flow、sequence、process。
        title: 图形标题。
        nodes: 节点数组的 JSON 字符串。每项包含 id、label，可选 subtitle、group、
            emphasis(布尔)。示例: [{"id":"a","label":"服务A"},{"id":"b","label":"服务B"}]
        edges: 连线数组的 JSON 字符串。每项包含 from、to，可选 label、style
            (只能是 solid 或 dashed)。示例: [{"from":"a","to":"b","label":"调用"}]
    """
    normalized_kind = _text(kind, 24).lower()
    if normalized_kind not in _ALLOWED_KINDS:
        return json.dumps({"ok": False, "error": "unsupported diagram kind"})
    normalized_title = _text(title, 180)
    if not normalized_title:
        return json.dumps({"ok": False, "error": "diagram title is required"})
    nodes, nodes_error = _coerce_json_list(nodes, "nodes")
    if nodes_error:
        return json.dumps({"ok": False, "error": nodes_error})
    edges, edges_error = _coerce_json_list(edges, "edges")
    if edges_error:
        return json.dumps({"ok": False, "error": edges_error})

    safe_nodes: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for raw in nodes[:_MAX_NODES]:
        if not isinstance(raw, dict):
            continue
        node_id = _text(raw.get("id"), 64)
        label = _text(raw.get("label"), 100)
        if not _ID_RE.fullmatch(node_id) or not label or node_id in seen_ids:
            continue
        seen_ids.add(node_id)
        node: dict[str, Any] = {"id": node_id, "label": label}
        subtitle = _text(raw.get("subtitle"), 160)
        group = _text(raw.get("group"), 60)
        if subtitle:
            node["subtitle"] = subtitle
        if group:
            node["group"] = group
        if raw.get("emphasis") is True:
            node["emphasis"] = True
        safe_nodes.append(node)

    if len(safe_nodes) < 2:
        return json.dumps({"ok": False, "error": "diagram requires at least two valid nodes"})

    safe_edges: list[dict[str, Any]] = []
    for raw in edges[:_MAX_EDGES]:
        if not isinstance(raw, dict):
            continue
        source = _text(raw.get("from"), 64)
        target = _text(raw.get("to"), 64)
        if source not in seen_ids or target not in seen_ids or source == target:
            continue
        edge: dict[str, Any] = {"from": source, "to": target}
        label = _text(raw.get("label"), 80)
        if label:
            edge["label"] = label
        if raw.get("style") == "dashed":
            edge["style"] = "dashed"
        safe_edges.append(edge)

    return json.dumps({
        "ok": True,
        "kind": normalized_kind,
        "title": normalized_title,
        "nodes": safe_nodes,
        "edges": safe_edges,
    }, ensure_ascii=False)


render_diagram.metadata = {"side_effect": "none"}

VISUALIZATION_TOOLS = [render_diagram]
