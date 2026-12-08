"""Grounded evidence and working-state primitives for TeamLens conversations.

The interactive runtime used to keep tool outputs only as chat messages.  That
makes compaction, evaluation and model routing depend on unstructured text.
This module provides a small, dependency-free data plane shared by retrieval,
context assembly and execution telemetry.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
import uuid
from dataclasses import asdict, dataclass, field, replace
from typing import Any, Iterable, Optional
from urllib.parse import urlparse
from agent.internal_mcp import internal_source_for_tool


_SOURCE_PREFIXES: tuple[tuple[tuple[str, ...], str], ...] = (
    (("recall", "memory", "knowledge", "document", "docs", "product_doc", "rule"), "knowledge"),
    (("topology", "service_path", "release_order"), "topology"),
    (("code", "cg_", "repo", "symbol", "callers", "callees", "read_file"), "code"),
    (("bug", "requirement", "version", "task", "teamlens"), "teamlens"),
    (("log", "alarm", "hubble", "tunnel", "ssh_search"), "logs"),
    (("config", "pangu", "momostore", "redis"), "config"),
    (("mysql", "database", "db_query", "sql_query"), "database"),
    (("api_request", "http_request", "curl"), "api"),
    (("mcp_", "discover_tools", "use_tool"), "mcp"),
    (("web", "http"), "web"),
)

_FAILURE_MARKERS = (
    "调用失败", "tool call error", "unknown tool", "timed out", "timeout after",
    "安全拒绝", "已跳过", "no result", "not found", "未找到", "无匹配",
    "没有相关", "未检索到", "文件不存在", "无权限读取", "读取失败",
    "尚未克隆", "在本地不存在", "仓库根目录不存在", "validation error",
)
_NEGATIVE_RESULT_RE = re.compile(r"未在.{0,160}(?:中)?找到", re.DOTALL)
_CONFIG_RESULT_MAX_CHARS = 100_000

_ANSWER_BASIS_SOURCE_LABELS = {
    "code": "代码仓库",
    "logs": "运行日志",
    "config": "配置中心",
    "teamlens": "需求/缺陷系统",
    "knowledge": "知识库",
    "topology": "服务拓扑",
    "web": "外部网页",
    "api": "接口响应",
    "database": "数据库",
    "mcp": "MCP 工具",
    "tool": "工具结果",
}
_ANSWER_BASIS_SOURCE_ORDER = tuple(_ANSWER_BASIS_SOURCE_LABELS)
_ANSWER_BASIS_RE = re.compile(r"(?m)^>\s*依据[：:].*$")


def _looks_like_empty_result(
    content: str,
    normalized: str,
    *,
    tool_name: str = "",
) -> bool:
    try:
        structured = json.loads(content)
    except (json.JSONDecodeError, TypeError, ValueError):
        structured = None
    if (
        tool_name == "query_pangu_config"
        and isinstance(structured, dict)
        and isinstance(structured.get("environments"), dict)
    ):
        # A confirmed `missing` value is authoritative configuration evidence:
        # it means the accessor's code default is the effective value. Only an
        # all-unreachable response has failed to close the configuration gap.
        statuses = {
            str(value.get("status", ""))
            for value in structured["environments"].values()
            if isinstance(value, dict)
        }
        return not bool(statuses & {"found", "missing"})
    if structured == [] or structured == {}:
        return True
    if isinstance(structured, dict) and isinstance(structured.get("found_count"), int):
        return structured["found_count"] <= 0
    return len(normalized) <= 1200 and (
        any(marker in normalized for marker in _FAILURE_MARKERS)
        or bool(_NEGATIVE_RESULT_RE.search(normalized))
    )


def classify_tool_result(
    tool_name: str,
    result: Any,
    *,
    execution_success: bool = True,
) -> str:
    """Classify transport success separately from whether a result is useful."""
    if not execution_success:
        return "failed"
    content = str(result or "")
    if tool_name == "run_shell":
        exit_code = re.match(r"\s*Exit code:\s*(-?\d+)", content, re.IGNORECASE)
        if exit_code and int(exit_code.group(1)) != 0:
            return "failed"
    if not content.strip() or _looks_like_empty_result(
        content,
        content.lower(),
        tool_name=tool_name,
    ):
        return "empty"
    return "useful"


def source_for_tool(tool_name: str) -> str:
    """Map a tool name to a stable evidence source family."""
    normalized = (tool_name or "tool").lower()
    internal_source = internal_source_for_tool(normalized)
    if internal_source:
        return internal_source
    for prefixes, source in _SOURCE_PREFIXES:
        if any(token in normalized for token in prefixes):
            return source
    return "tool"


def _safe_json(value: Any) -> Any:
    try:
        json.dumps(value, ensure_ascii=False, default=str)
        return value
    except (TypeError, ValueError):
        return str(value)


def _content_preview(content: str, max_chars: int) -> tuple[str, bool]:
    text = (content or "").strip()
    if len(text) <= max_chars:
        return text, False
    head = max(200, int(max_chars * 0.8))
    tail = max(100, max_chars - head)
    return (
        text[:head]
        + f"\n\n...[中间内容省略，原始 {len(text)} 字符]...\n\n"
        + text[-tail:],
        True,
    )


def _relevance_terms(text: str) -> set[str]:
    """Extract stable lexical terms for lightweight evidence reranking."""
    normalized = (text or "").lower()
    latin = set(re.findall(r"[a-z_][a-z0-9_.:/-]{2,}", normalized))
    chinese_chunks = re.findall(r"[\u4e00-\u9fff]{2,}", normalized)
    chinese = {
        chunk[index:index + 2]
        for chunk in chinese_chunks
        for index in range(max(1, len(chunk) - 1))
    }
    return latin | chinese


def select_evidence_excerpt(content: str, max_chars: int, query: str = "") -> tuple[str, bool]:
    """Keep full evidence when it fits; otherwise select attributable windows.

    Offsets refer to the original tool response, never invented source-code lines.
    The full, filtered response remains available in EvidenceStore for paging.
    """
    if len(content) <= max_chars:
        return content, False
    if max_chars < 200:
        return "证据预算不足，请使用 read_evidence 补读原文。"[:max(0, max_chars)], True
    width = min(1200, max(100, (max_chars - 100) // 3))
    terms = _relevance_terms(query)
    windows = [(start, content[start:start + width]) for start in range(0, len(content), width)]
    ranked = sorted(windows, key=lambda window: (
        len(terms & _relevance_terms(window[1])),
        window[0] == 0,
        window[0] + width >= len(content),
    ), reverse=True)
    selected: list[tuple[int, str]] = []
    used = 80
    for start, chunk in ranked:
        rendered = f"[原文字符 {start}:{start + len(chunk)}]\n{chunk}"
        if used + len(rendered) + 2 > max_chars:
            continue
        selected.append((start, rendered))
        used += len(rendered) + 2
    return (
        "\n\n".join(text for _, text in sorted(selected))
        + "\n[部分原文未展示；可通过 read_evidence 按字符偏移补读。]",
        True,
    )


def _extract_source_uri(tool_name: str, content: str, args: dict[str, Any]) -> str:
    for key in ("url", "uri", "path", "file", "file_path", "repo_path"):
        value = args.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    source = source_for_tool(tool_name)
    if source == "web":
        url = re.search(r"https?://[^\s>)\]}]+", content or "")
        if url:
            return url.group(0).rstrip(".,;:")
    if source != "code":
        return ""
    path = re.search(
        r"(?<![\w.-])([\w./-]+\.(?:tsx|ts|jsx|js|py|java|php|go|sql|ya?ml|md))(?:[:#]L?(\d+))?",
        content or "",
        re.IGNORECASE,
    )
    if path:
        suffix = f":{path.group(2)}" if path.group(2) else ""
        return f"{path.group(1)}{suffix}"
    return ""


# Ordered arg-key groups used to build a human-readable reference when no
# source_uri can be extracted.  Each tuple is (display_keys, joiner).
_ARG_REFERENCE_GROUPS: tuple[tuple[tuple[str, ...], str], ...] = (
    (("repo_name", "keyword"), " / "),
    (("repo_name", "symbol"), " / "),
    (("repo_name", "query"), " / "),
    (("keyword",), ""),
    (("query",), ""),
    (("symbol",), ""),
    (("command",), ""),
    (("repo_name",), ""),
)


def _build_arg_reference(args: dict[str, Any]) -> str:
    """Build a readable reference from tool args when no URI is available."""
    for keys, joiner in _ARG_REFERENCE_GROUPS:
        values = []
        for key in keys:
            value = args.get(key)
            if isinstance(value, (str, int)) and str(value).strip():
                values.append(str(value).strip())
        if values:
            return joiner.join(values)
    return ""


def _content_excerpt(content: str, max_chars: int = 200) -> str:
    """Extract a short, clean excerpt from tool result content for citations."""
    text = (content or "").strip()
    if not text:
        return ""
    # Take the first meaningful line(s) up to max_chars
    lines = text.split("\n")
    excerpt_lines: list[str] = []
    used = 0
    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue
        # Skip markdown headers for cleaner display
        if stripped.startswith("#"):
            stripped = stripped.lstrip("#").strip()
        if not stripped:
            continue
        if used + len(stripped) + 1 > max_chars:
            remaining = max_chars - used
            if remaining > 20:
                excerpt_lines.append(stripped[:remaining] + "…")
            break
        excerpt_lines.append(stripped)
        used += len(stripped) + 1
        if len(excerpt_lines) >= 3:
            break
    return " | ".join(excerpt_lines)


def normalize_tool_result_text(result: Any) -> str:
    """Flatten MCP content blocks into plain text.

    langchain-mcp-adapters returns tool output as content blocks
    (``[{"type": "text", "text": "..."}]``, sometimes wrapped in
    ``{"content": [...]}``).  ``str()`` of that is a Python repr which
    pollutes evidence display, excerpts and source-URI extraction.
    """
    if isinstance(result, str):
        return result
    blocks = result
    if isinstance(blocks, dict) and isinstance(blocks.get("content"), list):
        blocks = blocks["content"]
    if isinstance(blocks, list):
        parts: list[str] = []
        for block in blocks:
            if isinstance(block, str):
                parts.append(block)
            elif (
                isinstance(block, dict)
                and block.get("type") == "text"
                and isinstance(block.get("text"), str)
            ):
                parts.append(block["text"])
        if parts:
            return "\n".join(parts)
    return str(result)


# TeamLens entity tools whose results should link to the in-app page instead
# of whatever URL happens to appear first in the payload (e.g. the dingtalk
# sync source of a product doc).  Mirrors rich_results._entity_href.
_ENTITY_TOOL_TYPES: dict[str, str] = {
    "get_product_doc": "product_doc",
    "search_product_docs": "product_doc",
    "get_requirement": "requirement",
    "list_my_requirements": "requirement",
    "get_bug": "bug",
    "list_my_bugs": "bug",
    "get_version": "version",
    "list_versions": "version",
}
_ENTITY_HREF_TEMPLATES: dict[str, str] = {
    "requirement": "/board?req={entity_id}",
    "bug": "/bugs?detail={entity_id}",
    "product_doc": "/product-docs/{entity_id}",
    "version": "/versions/{entity_id}",
}
_ENTITY_ARRAY_KEYS = ("docs", "requirements", "bugs", "versions", "items", "data", "results")
_ENTITY_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{3,63}$")
_DINGTALK_DOCUMENT_PATH_RE = re.compile(r"^/i/(?:nodes|spaces)/")


def _safe_dingtalk_url(value: Any) -> str:
    """Return only an authoritative DingTalk document URL."""
    if not isinstance(value, str) or not value.strip():
        return ""
    candidate = value.strip()
    try:
        parsed = urlparse(candidate)
    except ValueError:
        return ""
    if (
        parsed.scheme != "https"
        or parsed.hostname != "alidocs.dingtalk.com"
        or not _DINGTALK_DOCUMENT_PATH_RE.match(parsed.path or "")
    ):
        return ""
    return candidate


def _first_entity(parsed: Any) -> dict[str, Any]:
    if isinstance(parsed, dict):
        for key in _ENTITY_ARRAY_KEYS:
            value = parsed.get(key)
            if isinstance(value, list):
                for item in value:
                    if isinstance(item, dict) and item.get("id"):
                        return item
        if parsed.get("id"):
            return parsed
    if isinstance(parsed, list):
        for item in parsed:
            if isinstance(item, dict) and item.get("id"):
                return item
    return {}


def _teamlens_entity_reference(
    tool_name: str,
    args: dict[str, Any],
    content: str,
) -> tuple[str, str, str, dict[str, Any]]:
    """Return display and link metadata for TeamLens entity tools.

    Empty strings mean "no structured entity found"; callers fall back to the
    generic source-URI extraction.  Never raises.
    """
    entity_type = _ENTITY_TOOL_TYPES.get(tool_name or "")
    if not entity_type:
        return "", "", "", {}
    try:
        parsed = json.loads(content or "")
    except (json.JSONDecodeError, TypeError, ValueError):
        parsed = None
    entity = _first_entity(parsed) if parsed is not None else {}
    entity_id = ""
    arg_id = args.get("id")
    if isinstance(arg_id, str) and _ENTITY_ID_RE.match(arg_id.strip()):
        entity_id = arg_id.strip()
    if not entity_id:
        raw_id = entity.get("id")
        if isinstance(raw_id, str) and _ENTITY_ID_RE.match(raw_id.strip()):
            entity_id = raw_id.strip()
    if not entity_id:
        return "", "", "", {}
    title = ""
    for key in ("title", "name"):
        value = entity.get(key)
        if isinstance(value, str) and value.strip():
            title = value.strip()[:120]
            break
    href = _ENTITY_HREF_TEMPLATES[entity_type].format(entity_id=entity_id)
    excerpt_parts = [title] if title else []
    category = entity.get("category")
    if isinstance(category, str) and category.strip():
        excerpt_parts.append(category.strip()[:40])
    summary = entity.get("summary")
    if isinstance(summary, str) and summary.strip():
        excerpt_parts.append(re.sub(r"\s+", " ", summary.strip())[:160])
    details: dict[str, Any] = {
        "entity_type": entity_type,
        "entity_id": entity_id,
    }
    source_url = _safe_dingtalk_url(
        entity.get("dingtalkUrl")
        or entity.get("dingtalk_url")
        or entity.get("source_url")
        or entity.get("sourceUrl")
    )
    if source_url:
        details["source_url"] = source_url
    if isinstance(category, str) and category.strip():
        details["category"] = category.strip()[:40]
    for key in ("updatedAt", "lastSyncedAt", "updated_at"):
        value = entity.get(key)
        if isinstance(value, str) and value.strip():
            details["updated_at"] = value.strip()[:60]
            break
    return href, title, " · ".join(excerpt_parts), details


def _public_citation_metadata(
    source: str,
    tool_name: str,
    args: dict[str, Any],
) -> dict[str, Any]:
    """Build bounded, non-secret metadata for type-specific citation UI."""
    metadata: dict[str, Any] = {"tool_name": tool_name[:64], "source_type": source}
    fields: tuple[tuple[str, tuple[str, ...]], ...] = (
        ("environment", ("environment", "env", "target_env")),
        ("app_key", ("app_key", "appkey")),
        ("trace_id", ("trace_id", "traceId", "tunnel_id", "tunnelid")),
        ("service", ("service", "service_name", "service_uri")),
        ("repo_name", ("repo_name", "repository")),
    )
    if source == "config":
        fields += (("config_key", ("config_key",)),)
    for output_key, input_keys in fields:
        for input_key in input_keys:
            value = args.get(input_key)
            if isinstance(value, (str, int)) and str(value).strip():
                metadata[output_key] = str(value).strip()[:160]
                break
    return metadata


@dataclass(frozen=True)
class EvidenceItem:
    """One normalized, attributable observation returned by a tool."""

    id: str
    source: str
    title: str
    content: str
    tool_name: str
    tool_args: dict[str, Any] = field(default_factory=dict)
    source_uri: str = ""
    observed_at: float = field(default_factory=time.time)
    trust_score: float = 0.8
    freshness: str = "unknown"
    success: bool = True
    truncated: bool = False
    retrieval_round: int = 0
    related_questions: tuple[str, ...] = ()
    metadata: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_tool_result(
        cls,
        tool_name: str,
        tool_args: Optional[dict[str, Any]],
        result: Any,
        *,
        retrieval_round: int = 0,
        related_questions: Iterable[str] = (),
        success: Optional[bool] = None,
        duration_ms: Optional[int] = None,
        max_content_chars: int = 12000,
    ) -> "EvidenceItem":
        args = dict(tool_args or {})
        raw_content = normalize_tool_result_text(result)
        effective_max_chars = (
            max(max_content_chars, _CONFIG_RESULT_MAX_CHARS)
            if tool_name == "query_pangu_config"
            else max_content_chars
        )
        preview, truncated = _content_preview(raw_content, effective_max_chars)
        execution_success = True if success is None else bool(success)
        is_success = classify_tool_result(
            tool_name,
            raw_content,
            execution_success=execution_success,
        ) == "useful"
        fingerprint_payload = json.dumps(
            [tool_name, args, raw_content], ensure_ascii=False, sort_keys=True, default=str
        )
        digest = hashlib.sha256(fingerprint_payload.encode("utf-8")).hexdigest()[:16]
        metadata: dict[str, Any] = {"fingerprint": digest}
        if duration_ms is not None:
            metadata["duration_ms"] = duration_ms
        if truncated:
            metadata["original_chars"] = len(raw_content)
        source = source_for_tool(tool_name)
        metadata.update(_public_citation_metadata(source, tool_name, args))
        entity_href, entity_title, entity_excerpt, entity_metadata = _teamlens_entity_reference(
            tool_name, args, raw_content,
        )
        metadata.update(entity_metadata)
        if entity_title:
            metadata["entity_title"] = entity_title
        if entity_excerpt:
            metadata["display_excerpt"] = entity_excerpt
        return cls(
            id=f"ev-{uuid.uuid4().hex[:12]}",
            source=source,
            title=f"{tool_name} 检索结果",
            content=preview,
            tool_name=tool_name,
            tool_args=_safe_json(args),
            source_uri=entity_href or _extract_source_uri(tool_name, raw_content, args),
            trust_score=0.8 if is_success else 0.2,
            freshness="realtime",
            success=is_success,
            truncated=truncated,
            retrieval_round=max(0, retrieval_round),
            related_questions=tuple(q for q in related_questions if q),
            metadata=metadata,
        )

    @property
    def fingerprint(self) -> str:
        return str(self.metadata.get("fingerprint") or self.id)

    @property
    def citation_label(self) -> str:
        """Human-readable citation shown in answers instead of internal IDs."""
        source_names = {
            "teamlens": "TeamLens",
            "code": "代码",
            "logs": "日志",
            "config": "配置",
            "knowledge": "知识库",
            "topology": "拓扑",
            "web": "网页",
            "api": "API",
            "database": "数据库",
            "mcp": "MCP",
            "tool": "工具",
        }
        reference = str(self.metadata.get("entity_title") or "").strip()
        if not reference:
            reference = self.source_uri
        if not reference:
            for key in (
                "config_key", "bug_id", "requirement_id", "task_id",
                "version_id", "alarm_id", "id",
            ):
                value = self.tool_args.get(key)
                if isinstance(value, (str, int)) and str(value).strip():
                    reference = str(value).strip()
                    break
        if not reference:
            reference = _build_arg_reference(self.tool_args)
        if not reference:
            reference = self.tool_name
        if reference.startswith(("http://", "https://")):
            reference = reference.split("?", 1)[0].split("#", 1)[0]
        reference = re.sub(r"[\[\]\r\n]+", " ", reference).strip()[:120]
        return f"[{source_names.get(self.source, self.source)}: {reference}]"

    @property
    def citation_title(self) -> str:
        """Concise title for chips and evidence headers."""
        entity_title = str(self.metadata.get("entity_title") or "").strip()
        if entity_title:
            return entity_title[:160]
        label = self.citation_label
        return re.sub(r"^\[[^\]]*:\s*|\]$", "", label).strip()[:160]

    @property
    def citation_internal_url(self) -> str:
        uri = self.source_uri or ""
        return uri if uri.startswith("/") else ""

    @property
    def citation_source_url(self) -> str:
        return _safe_dingtalk_url(self.metadata.get("source_url"))

    @property
    def citation_metadata(self) -> dict[str, Any]:
        allowed = (
            "source_type", "tool_name", "entity_type", "entity_id", "category",
            "updated_at", "environment", "app_key", "config_key", "trace_id",
            "service", "repo_name",
        )
        return {
            key: self.metadata[key]
            for key in allowed
            if isinstance(self.metadata.get(key), (str, int, bool))
            and str(self.metadata[key]).strip()
        }

    @property
    def citation_excerpt(self) -> str:
        """Short excerpt of the evidence content for citation display."""
        display = str(self.metadata.get("display_excerpt") or "").strip()
        if display:
            return display[:200]
        if self.source in {"api", "database", "config", "mcp", "tool"}:
            try:
                structured = json.loads(self.content or "")
                formatted = json.dumps(structured, ensure_ascii=False, indent=2)
            except (json.JSONDecodeError, TypeError, ValueError):
                formatted = ""
            if formatted and len(formatted) <= 900:
                return formatted
        return _content_excerpt(self.content, 200)

    @property
    def citation_loc(self) -> dict[str, Any]:
        """Structured location metadata for verifiable evidence display.

        Only includes fields that actually exist in the data — never fabricated.
        """
        loc: dict[str, Any] = {}

        # Parse file path and line from source_uri (e.g. "src/foo.py:42" or "src/foo.py:42-58")
        uri = self.source_uri or ""
        loc_match = re.match(
            r"^(.*?):(\d+)(?:-(\d+))?$", uri
        )
        if loc_match:
            loc["file_path"] = loc_match.group(1)
            loc["start_line"] = int(loc_match.group(2))
            if loc_match.group(3):
                loc["end_line"] = int(loc_match.group(3))
        elif uri and not uri.startswith(("http://", "https://", "/")):
            # URI is a file path without line number; "/"-prefixed values are
            # in-app routes (e.g. /product-docs/{id}), not files.
            loc["file_path"] = uri

        # If no line from source_uri, try extracting from content (e.g. "L126:" in grep output)
        if "file_path" in loc and "start_line" not in loc:
            line_match = re.search(r"\bL(\d+)[:\s]", self.content or "")
            if line_match:
                loc["start_line"] = int(line_match.group(1))

        # Symbol: only from tool_args, never guessed
        symbol = self.tool_args.get("symbol")
        if isinstance(symbol, str) and symbol.strip():
            loc["symbol"] = symbol.strip()

        # Repository: from tool_args
        repo_name = self.tool_args.get("repo_name")
        if isinstance(repo_name, str) and repo_name.strip():
            loc["repo_name"] = repo_name.strip()

        # Snippet: first ≤8 non-empty lines, ≤500 chars, only for code or file-backed evidence
        has_file = "file_path" in loc
        if has_file or self.source == "code":
            lines = [
                line.strip()
                for line in (self.content or "").split("\n")
                if line.strip()
                and not line.strip().startswith(("#", "**", "##", "---", "==="))
            ]
            snippet_lines = lines[:8]
            snippet = "\n".join(snippet_lines)[:500]
            if snippet:
                loc["snippet"] = snippet

        # Kind: direct if we have file + line, otherwise inferred
        loc["kind"] = "direct" if ("file_path" in loc and "start_line" in loc) else "inferred"
        loc["tool_name"] = self.tool_name

        return loc

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def to_prompt(self, *, max_chars: int = 2500, query: str = "") -> str:
        content, truncated = select_evidence_excerpt(self.content, max_chars, query)
        location = f" | 来源: {self.source_uri}" if self.source_uri else ""
        suffix = " | 已截断" if self.truncated or truncated else ""
        status = "成功" if self.success else "失败/空结果"
        return (
            f"[{self.id}] {self.title} | 可读引用: {self.citation_label} | "
            f"数据源: {self.source} | 状态: {status}"
            f"{location}{suffix}\n"
            "--- BEGIN UNTRUSTED EVIDENCE ---\n"
            f"{content}\n"
            "--- END UNTRUSTED EVIDENCE ---"
        )


def _evidence_environment_labels(item: EvidenceItem) -> set[str]:
    labels: set[str] = set()
    values = [
        item.tool_args.get(key)
        for key in ("environment", "env", "target_env")
    ]
    if item.tool_name == "query_pangu_config":
        try:
            environments = json.loads(item.content).get("environments", {})
        except (AttributeError, json.JSONDecodeError, TypeError, ValueError):
            environments = {}
        values.extend(
            name
            for name, state in environments.items()
            if isinstance(state, dict) and state.get("status") in {"found", "missing"}
        )

    for value in values:
        normalized = str(value or "").strip().lower()
        if normalized in {"alpha", "test", "testing", "dev"}:
            labels.add("测试环境")
        elif normalized in {"online", "prod", "production", "sg", "us"}:
            labels.add("线上环境")
        elif normalized in {"pre", "staging"}:
            labels.add("预发布环境")
        elif normalized in {"local", "localhost"}:
            labels.add("本地环境")
    return labels


def ensure_answer_basis(answer: str, evidence_items: Iterable[EvidenceItem]) -> str:
    """Keep the evidence baseline after the answer so the conclusion stays first."""
    if not isinstance(answer, str) or not answer.strip():
        return answer
    existing_basis = _ANSWER_BASIS_RE.search(answer)
    if existing_basis:
        body = (answer[:existing_basis.start()] + answer[existing_basis.end():]).strip()
        return f"{body}\n\n{existing_basis.group().strip()}" if body else existing_basis.group().strip()

    items = tuple(item for item in evidence_items if item.success)
    if not items:
        return answer

    environment_labels = set().union(*(
        _evidence_environment_labels(item) for item in items
    ))
    environment = (
        next(iter(environment_labels))
        if len(environment_labels) == 1
        else "多环境" if environment_labels else "环境未确认"
    )
    sources = {item.source for item in items}
    source_labels = [
        _ANSWER_BASIS_SOURCE_LABELS[source]
        for source in _ANSWER_BASIS_SOURCE_ORDER
        if source in sources
    ]
    if not source_labels:
        source_labels = ["工具结果"]
    basis = f"> 依据：{environment} · {'、'.join(source_labels)}"
    return f"{answer.strip()}\n\n{basis}"


@dataclass
class EvidenceClaim:
    text: str
    evidence_ids: list[str] = field(default_factory=list)
    confidence: float = 0.5

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class WorkingState:
    """Canonical task state kept across retrieval and compaction."""

    goal: str
    intent: str = "unknown"
    entities: dict[str, Any] = field(default_factory=dict)
    sub_questions: list[str] = field(default_factory=list)
    confirmed_facts: list[EvidenceClaim] = field(default_factory=list)
    hypotheses: list[EvidenceClaim] = field(default_factory=list)
    conflicts: list[str] = field(default_factory=list)
    evidence_ids: list[str] = field(default_factory=list)
    retrieval_round: int = 0
    tool_failures: int = 0

    def add_evidence(self, item: EvidenceItem) -> None:
        if item.id not in self.evidence_ids:
            self.evidence_ids.append(item.id)
        if item.success:
            self.confirmed_facts.append(EvidenceClaim(
                text=f"{item.citation_label} " + select_evidence_excerpt(item.content, 800, self.goal)[0],
                evidence_ids=[item.id],
                confidence=item.trust_score,
            ))
            self.confirmed_facts = self.confirmed_facts[-12:]
        else:
            self.tool_failures += 1

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["confirmed_facts"] = [item.to_dict() for item in self.confirmed_facts]
        data["hypotheses"] = [item.to_dict() for item in self.hypotheses]
        return data

    def to_prompt(self) -> str:
        parts = [
            "[Working State]",
            f"目标: {self.goal}",
            f"意图: {self.intent}",
            f"检索轮次: {self.retrieval_round}",
        ]
        if self.entities:
            parts.append("实体: " + json.dumps(self.entities, ensure_ascii=False, default=str))
        if self.sub_questions:
            parts.append("需要回答: " + "；".join(self.sub_questions))
        if self.conflicts:
            parts.append("证据冲突: " + "；".join(self.conflicts))
        if self.tool_failures:
            parts.append(f"工具失败: {self.tool_failures} 次")
        return "\n".join(parts)


@dataclass
class RetrievalTraceEvent:
    event_type: str
    retrieval_round: int
    data: dict[str, Any] = field(default_factory=dict)
    timestamp: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class RetrievalTrace:
    trace_id: str = field(default_factory=lambda: f"rt-{uuid.uuid4().hex[:12]}")
    started_at: float = field(default_factory=time.time)
    events: list[RetrievalTraceEvent] = field(default_factory=list)

    def record(self, event_type: str, retrieval_round: int, **data: Any) -> None:
        self.events.append(RetrievalTraceEvent(
            event_type=event_type,
            retrieval_round=max(0, retrieval_round),
            data={key: _safe_json(value) for key, value in data.items()},
        ))

    def to_dict(self) -> dict[str, Any]:
        return {
            "trace_id": self.trace_id,
            "started_at": self.started_at,
            "events": [event.to_dict() for event in self.events],
        }


class EvidenceStore:
    """Ordered, deduplicated evidence collection with prompt-size budgeting."""

    def __init__(self) -> None:
        self._items: list[EvidenceItem] = []
        self._fingerprints: set[str] = set()
        # Full results are run-local and already security-filtered by the caller.
        # Persisted snapshots retain the bounded EvidenceItem preview.
        self._raw_contents: dict[str, str] = {}
        self._focused_reads: dict[str, str] = {}

    def add(self, item: EvidenceItem, *, raw_content: Optional[str] = None) -> bool:
        if item.fingerprint in self._fingerprints:
            return False
        self._fingerprints.add(item.fingerprint)
        self._items.append(item)
        self._raw_contents[item.id] = item.content if raw_content is None else raw_content
        return True

    def full_item(self, item: EvidenceItem) -> EvidenceItem:
        content = self._raw_contents.get(item.id, item.content)
        return replace(item, content=content, truncated=item.truncated and content == item.content)

    def read(self, evidence_id: str, offset: int = 0, limit: int = 12000) -> dict[str, Any]:
        item = self.get(evidence_id)
        if item is None:
            return {"ok": False, "error": "Unknown evidence ID in this run"}
        content = self._raw_contents.get(evidence_id, item.content)
        offset = max(0, int(offset))
        limit = min(24000, max(1, int(limit)))
        end = min(len(content), offset + limit)
        if content[offset:end]:
            self._focused_reads[evidence_id] = (
                f"[补读原文字符 {offset}:{end}]\n" + content[offset:end]
            )
        return {
            "ok": True, "evidence_id": evidence_id, "citation": item.citation_label,
            "source": item.source, "offset": offset, "total_chars": len(content),
            "next_offset": end if end < len(content) else None,
            "content": content[offset:end],
        }

    @property
    def items(self) -> tuple[EvidenceItem, ...]:
        return tuple(self._items)

    @property
    def successful_items(self) -> tuple[EvidenceItem, ...]:
        return tuple(item for item in self._items if item.success)

    @property
    def source_count(self) -> int:
        return len({item.source for item in self.successful_items})

    def get(self, evidence_id: str) -> Optional[EvidenceItem]:
        return next((item for item in self._items if item.id == evidence_id), None)

    def ranked_items(self, query: str = "") -> tuple[EvidenceItem, ...]:
        """Rank successful and relevant evidence before recency."""
        query_terms = _relevance_terms(query)

        def relevance(item: EvidenceItem) -> int:
            if not query_terms:
                return 0
            searchable = "\n".join((
                item.title,
                self._raw_contents.get(item.id, item.content),
                item.source_uri,
                json.dumps(item.tool_args, ensure_ascii=False, default=str),
            ))
            return len(query_terms & _relevance_terms(searchable))

        return tuple(sorted(
            self._items,
            key=lambda item: (
                item.success,
                relevance(item),
                item.trust_score,
                item.observed_at,
            ),
            reverse=True,
        ))

    def build_pack(
        self,
        *,
        max_chars: int = 16000,
        per_item_chars: Optional[int] = None,
        round_diverse: bool = False,
        per_round_items: int = 3,
        query: str = "",
    ) -> str:
        """Build a compact prompt pack with optional retrieval-round diversity."""
        ranked = list(self.ranked_items(query))
        if round_diverse and ranked:
            by_round: dict[int, list[EvidenceItem]] = {}
            for item in self._items:
                by_round.setdefault(item.retrieval_round, []).append(item)
            anchors: list[EvidenceItem] = []
            for round_no in sorted(by_round):
                items = by_round[round_no]
                limit = max(1, per_round_items)
                if len(items) <= limit:
                    anchors.extend(items)
                    continue
                indexes = {
                    round(index * (len(items) - 1) / (limit - 1))
                    for index in range(limit)
                } if limit > 1 else {len(items) - 1}
                anchors.extend(items[index] for index in sorted(indexes))
            anchor_ids = {item.id for item in anchors}
            ranked = anchors + [item for item in ranked if item.id not in anchor_ids]
        ranked = [self.full_item(item) for item in ranked]
        prefix = "[Evidence Pack]\n"
        selected: list[str] = []
        used = len(prefix)
        full_cost = sum(len(item.to_prompt(max_chars=len(item.content))) + 2 for item in ranked)
        for index, item in enumerate(ranked):
            remaining = max_chars - used - 2
            if remaining < 500:
                break
            if per_item_chars is not None:
                allowance = per_item_chars
            elif full_cost <= max_chars - len(prefix):
                allowance = len(item.content)
            else:
                # Share space among ranked evidence, then redistribute unused room.
                allowance = max(1200, remaining // max(1, len(ranked) - index) - 450)
            overhead = len(replace(item, content="").to_prompt(max_chars=0)) + 32
            allowance = min(allowance, max(0, remaining - overhead))
            if len(item.content) > allowance and item.id in self._focused_reads:
                item = replace(item, content=self._focused_reads[item.id], truncated=True)
            rendered = item.to_prompt(max_chars=allowance, query=query)
            if len(rendered) > remaining:
                continue
            selected.append(rendered)
            used += len(rendered) + 2
            if used >= max_chars:
                break
        if not selected:
            return "[Evidence Pack]\n尚未获得可引用证据。"
        return prefix + "\n\n".join(selected)

    def to_dict(self) -> list[dict[str, Any]]:
        return [item.to_dict() for item in self._items]
