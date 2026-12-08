"""复合代码查询工具 — 高信息密度工具，一次调用完成多步分析。

将 codegraph 搜索、调用链追踪、源码精读等操作合并为单次调用，
同时自动拉取 Memforge 团队经验（Bug 模式、编码规范、架构决策），
大幅减少 Agent 的工具调用次数和 context 消耗。
"""

import os
import re
import subprocess
from concurrent.futures import ThreadPoolExecutor
from typing import Optional

import httpx
from langchain_core.tools import tool

from agent.tools_codegraph import (
    _find_repo_path, _resolve_and_check, _run_cg, _bridge_call, REPOS_ROOT,
)
from agent.tools_code import _get_branch, _get_repo_path, _run_git

_executor = ThreadPoolExecutor(max_workers=4)

# ---------------------------------------------------------------------------
# Memforge internal recall (for enriching code analysis with team knowledge)
# ---------------------------------------------------------------------------

_MEMFORGE_GATEWAY_URL = os.getenv("MEMFORGE_GATEWAY_URL", "http://127.0.0.1:3000")
_MEMFORGE_TOKEN = os.getenv("MEMFORGE_TOKEN", "")


def _recall_memory(query: str, repo_name: str = "", limit: int = 3) -> str:
    """Recall relevant team memories from Memforge (bug patterns, norms, decisions).

    Returns formatted markdown text or empty string if unavailable.
    """
    if not _MEMFORGE_TOKEN:
        return ""

    payload = {
        "query": query,
        "product_line": "soulchill",
        "limit": limit,
        "scope_filter": ["bug_pattern", "architecture", "coding_standard", "lesson_learned"],
        "format": "prompt",
    }

    try:
        resp = httpx.post(
            f"{_MEMFORGE_GATEWAY_URL}/api/memory/recall",
            json=payload,
            headers={
                "Authorization": f"Bearer {_MEMFORGE_TOKEN}",
                "Content-Type": "application/json",
            },
            timeout=5,
        )
        if resp.status_code != 200:
            return ""
        data = resp.json()
        if not data.get("success"):
            return ""
        results = data.get("results", [])
        if not results:
            return ""

        lines = []
        for r in results[:limit]:
            title = r.get("title", "")
            content = r.get("content", "")
            scope = r.get("scope", "")
            scope_tag = f" [{scope}]" if scope else ""
            lines.append(f"- **{title}**{scope_tag}\n  {content}")
        return "\n".join(lines)
    except Exception:
        return ""


def _store_discovery(title: str, content: str, scope: str = "architecture",
                     tags: list | None = None) -> None:
    """Store a discovery to Memforge (fire-and-forget, best-effort)."""
    if not _MEMFORGE_TOKEN:
        return
    payload = {
        "title": title,
        "content": content,
        "scope": scope,
        "source": "auto_analysis",
        "product_line": "soulchill",
        "tags": tags or [],
        "visibility": "product_line",
    }
    try:
        httpx.post(
            f"{_MEMFORGE_GATEWAY_URL}/api/memory/store",
            json=payload,
            headers={
                "Authorization": f"Bearer {_MEMFORGE_TOKEN}",
                "Content-Type": "application/json",
            },
            timeout=3,
        )
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _strip_ansi(text: str) -> str:
    return re.sub(r'\x1b\[[0-9;]*m', '', text)


def _parse_cg_symbols(cg_output: str) -> list[dict]:
    """Parse codegraph output into structured symbol list.

    Handles common codegraph output formats:
      symbol_name — file/path.java:123 (kind)
      symbol_name  file/path.java:123
    """
    symbols = []
    seen = set()
    for line in cg_output.split("\n"):
        line = _strip_ansi(line).strip()
        if not line or line.startswith("#") or line.startswith("="):
            continue

        match = re.match(
            r'[•\-*]?\s*(\S+)\s+[—\-–]+\s+(\S+?):(\d+)(?:\s+\((\w+)\))?',
            line,
        )
        if not match:
            match = re.match(r'[•\-*]?\s*(\S+)\s+(\S+?):(\d+)', line)
        if match:
            name = match.group(1)
            if name in seen:
                continue
            seen.add(name)
            symbols.append({
                "name": name,
                "file": match.group(2),
                "line": int(match.group(3)),
                "kind": match.group(4) if match.lastindex >= 4 else "",
            })
    return symbols


def _read_function_body(repo_path: str, file_path: str, anchor_line: int,
                        max_lines: int = 60) -> str:
    """Read a function body around anchor_line, using brace/indent matching."""
    full = os.path.join(repo_path, file_path.lstrip("./"))
    if not os.path.isfile(full):
        return ""
    try:
        with open(full, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
    except Exception:
        return ""

    total = len(lines)
    if anchor_line < 1 or anchor_line > total:
        return ""

    start = max(0, anchor_line - 5)
    for i in range(anchor_line - 1, max(anchor_line - 20, -1), -1):
        stripped = lines[i].strip() if i < total else ""
        if re.match(r'^\s*(public|private|protected|static|function|def |class |interface )', stripped):
            start = i
            break

    end = min(total, start + max_lines)
    brace_depth = 0
    found_open = False
    for i in range(start, min(total, start + max_lines)):
        brace_depth += lines[i].count("{") - lines[i].count("}")
        if "{" in lines[i]:
            found_open = True
        if found_open and brace_depth <= 0:
            end = i + 1
            break

    selected = lines[start:end]
    result = ""
    for i, line in enumerate(selected, start=start + 1):
        result += f"{i:4d} | {line}"
    return result


def _extract_file_outline(repo_path: str, file_path: str) -> str:
    """Extract class/function signatures from a file (lightweight outline)."""
    full = os.path.join(repo_path, file_path.lstrip("./"))
    if not os.path.isfile(full):
        return f"文件不存在: {file_path}"
    try:
        with open(full, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
    except Exception as e:
        return f"读取失败: {e}"

    outline_lines = []
    sig_patterns = [
        r'^\s*(public|private|protected)\s+',
        r'^\s*(class|interface|abstract class|enum)\s+',
        r'^\s*(function|def |async def )\s*',
        r'^\s*(@\w+)',
    ]
    for i, line in enumerate(lines, 1):
        stripped = line.strip()
        if any(re.match(p, stripped) for p in sig_patterns):
            outline_lines.append(f"{i:4d} | {line.rstrip()}")
            if len(outline_lines) >= 50:
                outline_lines.append("      ... (outline truncated)")
                break

    if not outline_lines:
        return f"文件 {file_path} ({len(lines)} 行) — 未识别到类/方法签名"

    return f"文件 {file_path} ({len(lines)} 行) — 结构概要:\n" + "\n".join(outline_lines)


def _get_repo_git_state(repo_path: str) -> tuple[str, str]:
    """Return current branch and short commit for analysis provenance."""
    ok_branch, branch = _run_git(repo_path, ["rev-parse", "--abbrev-ref", "HEAD"], timeout=5)
    ok_commit, commit = _run_git(repo_path, ["rev-parse", "--short", "HEAD"], timeout=5)
    return (branch.strip() if ok_branch else "unknown", commit.strip() if ok_commit else "unknown")


def _validate_analysis_env(repo_name: str, repo_path: str, env: str) -> tuple[str, str]:
    """Validate requested analysis env against the checked-out branch."""
    normalized = (env or "").strip().lower()
    branch, commit = _get_repo_git_state(repo_path)
    if not normalized:
        return "", f"## 分支信息\n- repo: {repo_name}\n- branch: {branch}\n- commit: {commit}\n\n---\n\n"

    if normalized not in ("online", "test"):
        return (
            f"env 参数仅支持 'online' 或 'test'，当前传入: {env}",
            "",
        )

    expected_branches = _get_branch(repo_name, normalized)
    if branch not in expected_branches:
        expected_label = " 或 ".join(f"`{b}`" for b in expected_branches)
        return (
            f"分支校验失败: {repo_name} 当前在 `{branch}` (commit: {commit})，"
            f"但 env={normalized} 期望分支 {expected_label}。\n"
            f"请先调用 repo_pull(repo_name='{repo_name}', env='{normalized}') 切换分支后再分析。",
            "",
        )

    return "", (
        f"## 分支校验\n"
        f"- repo: {repo_name}\n"
        f"- env: {normalized}\n"
        f"- branch: {branch}\n"
        f"- commit: {commit}\n\n"
        f"---\n\n"
    )


# ---------------------------------------------------------------------------
# Composite tools
# ---------------------------------------------------------------------------

@tool
def deep_code_analyze(repo_name: str, task: str, depth: int = 2, env: str = "") -> str:
    """深度代码分析 — 一次调用完成符号搜索 + 调用链追踪 + 源码精读 + 团队经验。

    内部自动执行：codegraph context → callers/callees → 精读关键代码段。
    同时并行拉取 Memforge 中与该分析相关的团队记忆（Bug 模式、编码规范、架构决策）。
    返回结构化分析结果，避免手动逐步调用 cg_search/cg_callers/cg_callees/code_read。

    Args:
        repo_name: 仓库名（如 'room-web', 'fproject-api', 'user-web'）
        task: 分析目标描述（如 'share room flow', 'user login', 'gift sending'）
        depth: 调用链追踪深度（1=仅直接调用，2=两层，默认 2）
        env: 分析环境，可选 'online' 或 'test'。传入后会校验当前分支是否匹配
             online=master，test=配置的测试分支，避免跨分支索引污染。
    """
    path, err = _resolve_and_check(repo_name)
    if err:
        return err

    env_err, branch_header = _validate_analysis_env(repo_name, path, env)
    if env_err:
        return env_err

    sections = []

    # Parallel: Codegraph (code structure) + Memforge (team knowledge)
    memory_query = f"{task} {repo_name}"
    max_nodes = int(os.getenv("DEEP_CODE_MAX_NODES", "30"))
    cg_future = _executor.submit(
        _bridge_call,
        "codegraph_context",
        {"task": task, "includeCode": True, "maxNodes": max_nodes},
        path,
        15,
    )
    mf_future = _executor.submit(_recall_memory, memory_query, repo_name, 3)

    bridge_result = cg_future.result(timeout=20)
    memory_result = mf_future.result(timeout=10)

    if bridge_result and bridge_result != "无结果":
        if memory_result:
            bridge_result += "\n\n---\n## 相关团队经验\n\n" + memory_result

        return branch_header + bridge_result

    # Fallback to CLI
    # Step 1: codegraph context
    ctx_output = _run_cg(["context", task, "--path", path], timeout=60)
    symbols = _parse_cg_symbols(ctx_output)

    if not symbols:
        fallback = _run_cg(["query", task.split()[0] if task.split() else task, "--path", path])
        symbols = _parse_cg_symbols(fallback)
        if not symbols:
            return (
                f"## 未找到相关符号\n\n"
                f"在 {repo_name} 中未找到与 '{task}' 相关的符号。\n"
                f"codegraph 原始输出:\n```\n{ctx_output}\n```\n\n"
                f"建议: 尝试更具体的关键词，或用 code_search 做全文 grep。"
            )

    sections.append(branch_header + f"## 代码分析: '{task}' in {repo_name}\n")
    sections.append(f"### 相关符号 ({len(symbols)} 个)\n")
    for i, s in enumerate(symbols[:10], 1):
        kind_str = f" ({s['kind']})" if s.get('kind') else ""
        sections.append(f"{i}. **{s['name']}**{kind_str} — `{s['file']}:{s['line']}`")
    sections.append("")

    # Step 2: callers + callees for top symbols (parallel)
    top_symbols = symbols[:min(3, len(symbols))]

    def _get_call_chain(sym: dict) -> dict:
        raw_callers = _run_cg(["callers", sym["name"], "--path", path], timeout=20)
        raw_callees = _run_cg(["callees", sym["name"], "--path", path], timeout=20)
        callers = _parse_cg_symbols(raw_callers) if "无结果" not in raw_callers else []
        callees = _parse_cg_symbols(raw_callees) if "无结果" not in raw_callees else []

        return {
            "name": sym["name"],
            "callers": callers,
            "callees": callees,
        }

    call_chains = {}
    futures = {_executor.submit(_get_call_chain, s): s["name"] for s in top_symbols}
    for future in futures:
        name = futures[future]
        try:
            call_chains[name] = future.result(timeout=30)
        except Exception:
            call_chains[name] = {"name": name, "callers": [], "callees": []}

    sections.append("### 调用链\n")
    for sym in top_symbols:
        chain = call_chains.get(sym["name"], {})
        callers = chain.get("callers", [])
        callees = chain.get("callees", [])
        sections.append(f"**{sym['name']}**:")
        if callers:
            caller_names = ", ".join(f"`{c['name']}`" for c in callers[:5])
            sections.append(f"  ← 被调用: {caller_names}")
        else:
            sections.append("  ← 被调用: (无/入口方法)")
        if callees:
            callee_names = ", ".join(f"`{c['name']}`" for c in callees[:5])
            sections.append(f"  → 调用了: {callee_names}")
        else:
            sections.append("  → 调用了: (无/叶子方法)")
        sections.append("")

    # Step 3: read key function bodies (parallel)
    sections.append("### 核心代码\n")

    def _read_sym(sym: dict) -> tuple[str, str]:
        body = _read_function_body(path, sym["file"], sym["line"])
        return sym["name"], body

    read_futures = [_executor.submit(_read_sym, s) for s in top_symbols]
    for future in read_futures:
        try:
            name, body = future.result(timeout=15)
            if body:
                sections.append(f"#### {name}\n```\n{body}```\n")
        except Exception:
            pass

    result = "\n".join(sections)

    if memory_result:
        result += "\n\n---\n## 相关团队经验\n\n" + memory_result

    return result


@tool
def cross_repo_trace(
    start_repo: str,
    start_symbol: str,
    direction: str = "downstream",
) -> str:
    """跨仓库调用链追踪 — 自动识别 MOA/RPC/HTTP 跨服务调用并跳转到下游仓库继续追踪。

    从起始符号出发，分析其代码中的外部服务调用模式（MOA serviceUri、HTTP URL、
    @MoaConsumer 注解等），自动在下游仓库中继续追踪，返回完整的跨服务调用链。

    Args:
        start_repo: 起始仓库名（如 'room-web'）
        start_symbol: 起始符号名（如 'shareRoom', 'sendGift'）
        direction: 追踪方向 — 'downstream'(默认，看它调了谁) 或 'upstream'(看谁调了它)
    """
    path, err = _resolve_and_check(start_repo)
    if err:
        return err

    sections = [f"## 跨仓库追踪: {start_symbol} @ {start_repo} ({direction})\n"]

    cmd = "callees" if direction == "downstream" else "callers"
    raw = _run_cg([cmd, start_symbol, "--path", path], timeout=30)
    local_symbols = _parse_cg_symbols(raw)

    search_output = ""
    try:
        result = subprocess.run(
            ["grep", "-rn", "--include=*.java", "--include=*.php",
             start_symbol, "."],
            cwd=path, capture_output=True, text=True, timeout=10,
        )
        search_output = result.stdout
    except Exception:
        pass

    sections.append(f"### Layer 1: {start_repo}\n")
    if local_symbols:
        for s in local_symbols[:8]:
            sections.append(f"- `{s['name']}` — {s['file']}:{s['line']}")
    elif raw and "无结果" not in raw:
        sections.append(f"```\n{raw}\n```")
    sections.append("")

    # Detect cross-service calls
    moa_patterns = [
        r'serviceUri\s*[=:]\s*["\']([^"\']+)["\']',
        r'@MoaConsumer\s*\(\s*serviceUri\s*=\s*"([^"]+)"',
        r'Moa_Service_(\w+)',
        r'proxy\s*\(\s*["\']([^"\']+service[^"\']*)["\']',
    ]
    http_patterns = [
        r'(https?://[a-zA-Z0-9._-]+(?:/[a-zA-Z0-9._/-]*)?)',
    ]

    external_services = []
    for line in search_output.split("\n"):
        for pattern in moa_patterns:
            for m in re.finditer(pattern, line):
                svc = m.group(1)
                external_services.append({"type": "MOA", "uri": svc, "source_line": line.strip()})
        for pattern in http_patterns:
            for m in re.finditer(pattern, line):
                url = m.group(1)
                if "wemomo.com" in url or "momo.com" in url:
                    external_services.append({"type": "HTTP", "uri": url, "source_line": line.strip()})

    if external_services:
        sections.append("### 检测到跨服务调用\n")
        seen_uris = set()
        for svc in external_services:
            if svc["uri"] in seen_uris:
                continue
            seen_uris.add(svc["uri"])
            sections.append(f"- **{svc['type']}**: `{svc['uri']}`")
            sections.append(f"  来源: `{svc['source_line']}`")
        sections.append("")

        # Try to trace into downstream repos
        for svc in external_services[:3]:
            uri = svc["uri"]
            repo_hint = ""
            if svc["type"] == "MOA":
                parts = uri.replace("/service/", "").replace("service/", "").split("/")
                if parts:
                    repo_hint = parts[0]
            elif svc["type"] == "HTTP":
                host_match = re.search(r'//([^/]+)', uri)
                if host_match:
                    repo_hint = host_match.group(1).split(".")[0]

            if not repo_hint:
                continue

            downstream_path = _find_repo_path(repo_hint)
            if not downstream_path:
                for candidate in ["room-web", "user-web", "fproject-api",
                                  "sc-admin-moa", "commerce", "activity-forge"]:
                    if repo_hint.lower() in candidate.lower():
                        downstream_path = _find_repo_path(candidate)
                        if downstream_path:
                            repo_hint = candidate
                            break

            if downstream_path and os.path.isdir(os.path.join(downstream_path, ".codegraph")):
                method_hint = uri.split("/")[-1] if "/" in uri else uri
                ds_raw = _run_cg(["query", method_hint, "--path", downstream_path], timeout=20)
                ds_symbols = _parse_cg_symbols(ds_raw)
                if ds_symbols:
                    sections.append(f"### Layer 2: {repo_hint} (下游)\n")
                    for s in ds_symbols[:5]:
                        sections.append(f"- `{s['name']}` — {s['file']}:{s['line']}")
                    sections.append("")
    else:
        sections.append("### 跨服务调用\n未检测到 MOA/RPC/HTTP 跨服务调用模式。\n")

    # Auto-store: if we discovered 3+ cross-service calls, record for future reference
    if len(external_services) >= 3:
        seen = set()
        unique_svcs = []
        for s in external_services:
            if s["uri"] not in seen:
                seen.add(s["uri"])
                unique_svcs.append(s)
        if len(unique_svcs) >= 3:
            svc_list = ", ".join(f'{s["type"]}:{s["uri"]}' for s in unique_svcs[:5])
            _store_discovery(
                title=f"{start_symbol}@{start_repo} 跨服务调用链 ({len(unique_svcs)} 个下游)",
                content=(
                    f"符号 {start_symbol} 在 {start_repo} 中调用了 {len(unique_svcs)} 个外部服务:\n"
                    f"{svc_list}\n\n"
                    f"修改此符号时需关注下游兼容性和超时配置。"
                ),
                scope="architecture",
                tags=["cross_service", start_repo, "auto_discovered"],
            )

    return "\n".join(sections)


@tool
def smart_code_read(
    repo_name: str,
    file_path: str,
    focus: str = "",
) -> str:
    """智能代码读取 — 只返回相关代码段而非整个文件。

    提供 focus 参数（函数名/类名）时，只返回该符号的定义及上下文。
    不提供 focus 时，返回文件结构概要（类/方法签名列表）。

    比 code_read 更高效：平均返回 500-1500 字符的精准内容，而非 3000-8000 字符的全文件。

    Args:
        repo_name: 仓库名（如 'room-web', 'fproject-api'）
        file_path: 文件相对路径（如 'src/main/java/.../Service.java'）
        focus: 聚焦的函数名/类名（如 'doShare'），留空则返回文件结构概要
    """
    repo_path = _get_repo_path(repo_name)
    full_path = os.path.join(repo_path, file_path.lstrip("./"))

    if not os.path.isfile(full_path):
        return f"文件不存在: {repo_name}/{file_path}"

    if not focus:
        return _extract_file_outline(repo_path, file_path)

    try:
        with open(full_path, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
    except Exception as e:
        return f"读取失败: {e}"

    # Find the focus symbol
    anchor_line = 0
    focus_lower = focus.lower()
    candidates = []
    for i, line in enumerate(lines, 1):
        if focus in line:
            stripped = line.strip()
            is_def = bool(re.match(
                r'^\s*(public|private|protected|static|function|def |class |interface |abstract )',
                stripped,
            ))
            candidates.append((i, is_def, stripped))
        elif focus_lower in line.lower():
            candidates.append((i, False, line.strip()))

    if not candidates:
        return (
            f"在 {repo_name}/{file_path} 中未找到 '{focus}'。\n"
            f"文件共 {len(lines)} 行。\n\n"
            + _extract_file_outline(repo_path, file_path)
        )

    # Prefer definition lines over usage lines
    defs = [c for c in candidates if c[1]]
    best = defs[0] if defs else candidates[0]
    anchor_line = best[0]

    body = _read_function_body(repo_path, file_path, anchor_line)
    if not body:
        start = max(0, anchor_line - 5)
        end = min(len(lines), anchor_line + 30)
        body = ""
        for i in range(start, end):
            body += f"{i+1:4d} | {lines[i]}"

    header = f"文件: {repo_name}/{file_path} — 聚焦: {focus} (行 {anchor_line})\n"

    other_matches = [c for c in candidates if c[0] != anchor_line][:5]
    footer = ""
    if other_matches:
        footer = "\n其他匹配位置:\n"
        for line_no, is_def, content in other_matches:
            marker = " (定义)" if is_def else ""
            footer += f"  行 {line_no}{marker}: {content}\n"

    return header + "\n```\n" + body + "```\n" + footer


COMPOSITE_TOOLS = [deep_code_analyze, cross_repo_trace, smart_code_read]
