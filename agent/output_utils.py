"""工具输出格式化与智能截断工具集。

所有工具共用的输出优化逻辑：
- 智能截断：保留结构化信息，删除低价值内容
- 格式化：将原始文本转为结构化 Markdown
"""

import os
import re


def smart_truncate(content: str, max_chars: int = 3000, keep_structure: bool = True) -> str:
    """智能截断：保留结构（标题、签名、关键行），删除低价值内容。"""
    if len(content) <= max_chars:
        return content

    if not keep_structure:
        return content[:max_chars] + "\n... (截断)"

    lines = content.split("\n")

    LOW_VALUE_PATTERNS = [
        r'^\s*$',
        r'^\s*//\s*$',
        r'^\s*\*\s*$',
        r'^\s*/\*\*?\s*$',
        r'^\s*\*/\s*$',
        r'^\s*import\s+',
        r'^\s*package\s+',
        r'^\s*require\s*\(',
        r'^\s*use\s+',
        r'^\s*#\s*include',
    ]

    HIGH_VALUE_PATTERNS = [
        r'^\s*(public|private|protected)\s+(static\s+)?(class|interface|function|def )',
        r'^\s*##',
        r'^\s*\d+\.\s+\*\*',
        r'^\s*(return|throw|raise)\s+',
        r'(ERROR|WARN|Exception|error|fatal)',
        r'^\s*@\w+',
    ]

    scored_lines = []
    for line in lines:
        is_low = any(re.match(p, line) for p in LOW_VALUE_PATTERNS)
        is_high = any(re.search(p, line) for p in HIGH_VALUE_PATTERNS)
        if is_high:
            score = 2
        elif is_low:
            score = 0
        else:
            score = 1
        scored_lines.append((line, score))

    result_lines = []
    char_count = 0
    low_value_skipped = 0

    for line, score in scored_lines:
        line_len = len(line) + 1
        if char_count + line_len > max_chars:
            if score < 2:
                low_value_skipped += 1
                continue
            if char_count + line_len > max_chars + 200:
                break
        result_lines.append(line)
        char_count += line_len

    result = "\n".join(result_lines)
    if low_value_skipped > 0 or len(content) > len(result) + 50:
        result += f"\n... (省略 {low_value_skipped} 行低价值内容)"
    return result


def format_grep_results(raw_output: str, repo_name: str, keyword: str) -> str:
    """将 grep 原始输出格式化为结构化 Markdown。"""
    if not raw_output or raw_output.startswith("未在"):
        return raw_output

    lines = raw_output.strip().split("\n")
    by_file: dict[str, list] = {}
    for line in lines:
        match = re.match(r'^\.?/?(.*?):(\d+):(.*)', line)
        if match:
            fpath, lineno, content = match.group(1), match.group(2), match.group(3).strip()
            by_file.setdefault(fpath, []).append((int(lineno), content))
        else:
            by_file.setdefault("_other", []).append((0, line))

    total_matches = sum(len(v) for v in by_file.values())
    result = f"## 搜索: '{keyword}' in {repo_name} ({total_matches} 匹配, {len(by_file)} 文件)\n\n"

    file_order = _rank_files(by_file)

    max_files = int(os.getenv("CODE_SEARCH_MAX_FILES", "0"))
    max_matches_per_file = int(os.getenv("CODE_SEARCH_MAX_MATCHES_PER_FILE", "0"))
    visible_files = file_order if max_files <= 0 else file_order[:max_files]

    for i, fpath in enumerate(visible_files, 1):
        matches = by_file[fpath]
        short_name = fpath.split("/")[-1]
        layer = _detect_layer(fpath)
        layer_str = f" [{layer}]" if layer else ""
        result += f"**{i}. {short_name}**{layer_str} — `{fpath}`\n"
        visible_matches = matches if max_matches_per_file <= 0 else matches[:max_matches_per_file]
        for lineno, content in visible_matches:
            result += f"   L{lineno}: `{content}`\n"
        if max_matches_per_file > 0 and len(matches) > max_matches_per_file:
            result += f"   ... (+{len(matches) - max_matches_per_file} more matches)\n"
        result += "\n"

    if max_files > 0 and len(by_file) > max_files:
        result += f"... (+{len(by_file) - max_files} 个文件未显示)\n"

    return result


def format_cg_output(raw_output: str, repo_name: str, operation: str, keyword: str) -> str:
    """将 codegraph CLI 原始输出格式化为结构化 Markdown。"""
    if not raw_output or raw_output in ("无结果", "codegraph 命令超时"):
        return raw_output

    cleaned = re.sub(r'\x1b\[[0-9;]*m', '', raw_output)

    from agent.tools_composite import _parse_cg_symbols
    symbols = _parse_cg_symbols(cleaned)

    if not symbols:
        return cleaned

    op_label = {
        "query": "符号搜索",
        "callers": "调用者",
        "callees": "被调用",
        "impact": "影响面",
        "context": "上下文",
    }.get(operation, operation)

    result = f"## {op_label}: '{keyword}' in {repo_name} ({len(symbols)} 结果)\n\n"

    max_symbols = int(os.getenv("CG_FORMAT_MAX_SYMBOLS", "0"))
    visible_symbols = symbols if max_symbols <= 0 else symbols[:max_symbols]
    for i, s in enumerate(visible_symbols, 1):
        kind_str = f" ({s['kind']})" if s.get('kind') else ""
        layer = _detect_layer(s['file'])
        layer_str = f" [{layer}]" if layer else ""
        result += f"{i}. **{s['name']}**{kind_str}{layer_str} — `{s['file']}:{s['line']}`\n"

    if max_symbols > 0 and len(symbols) > max_symbols:
        result += f"\n... (+{len(symbols) - max_symbols} 个符号未显示)\n"

    return result


def _detect_layer(file_path: str) -> str:
    """Detect code layer from file path."""
    fp = file_path.lower()
    if "controller" in fp or "api/" in fp:
        return "Controller"
    if "service" in fp:
        return "Service"
    if "dao" in fp or "mapper" in fp or "repository" in fp:
        return "DAO"
    if "model" in fp or "entity" in fp or "dto" in fp or "vo/" in fp:
        return "Model"
    if "config" in fp:
        return "Config"
    if "util" in fp or "helper" in fp:
        return "Util"
    if "test" in fp:
        return "Test"
    return ""


def _rank_files(by_file: dict[str, list]) -> list[str]:
    """Rank files by relevance: Controller > Service > DAO > others."""
    layer_priority = {
        "Controller": 0, "Service": 1, "DAO": 2, "Model": 3,
        "Config": 4, "Util": 5, "Test": 6, "": 7,
    }

    def sort_key(fpath: str) -> tuple:
        layer = _detect_layer(fpath)
        return (layer_priority.get(layer, 7), -len(by_file[fpath]), fpath)

    return sorted(
        [f for f in by_file if f != "_other"],
        key=sort_key,
    )
