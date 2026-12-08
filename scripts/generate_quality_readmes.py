"""最终版 README 生成器 - 基于业务上下文生成高质量文档。

核心原则：从代码注释/Javadoc/接口路径/提交记录中提取「业务语义」，
描述服务到底做什么具体业务，而非列出代码文件名。
"""
import json
import os
import re
import subprocess
import sys
import time

REPOS_ROOT = "/home/momobot/repos"
BRANCH_NAME = "docs/add-readme"
COMMIT_MSG = "docs: add project README.md"


def _git_run(repo_path, args):
    result = subprocess.run(
        ["git"] + args, cwd=repo_path,
        capture_output=True, text=True, timeout=60,
    )
    return result.returncode == 0, (result.stdout + result.stderr).strip()


def _clean_javadoc_text(text):
    """清理 Javadoc 中的标签和参数描述。"""
    text = re.sub(r'\{@\w+\s+([^}]*)\}', r'\1', text)
    text = re.sub(r'@param\s+\w+\s+.*', '', text)
    text = re.sub(r'@return\s+.*', '', text)
    text = re.sub(r'@throws?\s+\w+\s+.*', '', text)
    text = re.sub(r'@\w+.*', '', text)
    text = re.sub(r'</?(?:p|code|pre|b|i|ul|li|br)\s*/?>',  ' ', text)
    text = re.sub(r'\s+', ' ', text).strip()
    # Remove trailing parameter-like fragments (e.g. "房间ID列表", "用户ID", "语言")
    text = re.sub(r'\s+[\w\u4e00-\u9fff]{1,4}(?:ID|Id|id|列表|类型|名称|编号|标识)\s*$', '', text)
    # Remove leading numbering like "5. GET /xxx —"
    text = re.sub(r'^\d+\.\s*(?:GET|POST|PUT|DELETE)\s+\S+\s*[—-]\s*', '', text)
    # Remove "(PHP: xxx)" references
    text = re.sub(r'\s*\(PHP:\s*\w+\)\s*', '', text)
    return text.strip()


def _is_utility_capability(text):
    """判断是否为工具/代理/基础能力（不应作为核心业务描述）。"""
    utility_markers = ["代理接口", "wrapper", "helper", "util", "工具类", "基类",
                       "Abstract", "BaseService", "proxy", "消费方代理"]
    text_lower = text.lower()
    return any(m.lower() in text_lower for m in utility_markers)


def _summarize_capabilities(context, commits, proj_type):
    """从代码上下文中提炼核心业务能力列表。"""
    capabilities = []
    utility_caps = []

    if proj_type in ("java-maven", "java-gradle"):
        # From MOA service methods with docs (highest quality - actual RPC interface docs)
        for moa in context.get("moa_services", []):
            for method in moa.get("methods", []):
                doc = method.get("doc", "")
                if doc and len(doc) > 10:
                    cleaned = _clean_javadoc_text(doc)
                    sent = re.split(r'[。.；;]', cleaned)[0].strip()
                    if len(sent) > 8:
                        if _is_utility_capability(sent):
                            utility_caps.append(sent[:100])
                        else:
                            capabilities.append(sent[:100])

        # From Javadocs on classes/interfaces
        for jd in context.get("javadocs", []):
            doc = jd.get("doc", "")
            if len(doc) > 10:
                cleaned = _clean_javadoc_text(doc)
                sent = re.split(r'[。.；;]', cleaned)[0].strip()
                if len(sent) > 8:
                    if _is_utility_capability(sent):
                        utility_caps.append(sent[:100])
                    else:
                        capabilities.append(sent[:100])

        # From API routes with Chinese comments (good business context)
        for ctrl in context.get("controllers", []):
            for route in ctrl.get("routes", []):
                comment = route.get("comment", "")
                if comment and len(comment) > 4 and re.search(r'[\u4e00-\u9fff]', comment):
                    capabilities.append(comment[:80])

        # From Chinese comments (lower priority)
        if len(capabilities) < 4:
            for comment in context.get("business_comments", [])[:15]:
                if (len(comment) > 6
                    and not any(kw in comment for kw in ["TODO", "FIXME", "import", "param", "return", "Override", "Deprecated"])
                    and re.search(r'[\u4e00-\u9fff]', comment)):
                    capabilities.append(comment[:80])

    elif proj_type == "php":
        for ctrl in context.get("controllers", []):
            for comment in ctrl.get("comments", []):
                if len(comment) > 6 and re.search(r'[\u4e00-\u9fff]', comment):
                    capabilities.append(comment[:80])
        for comment in context.get("business_comments", [])[:15]:
            if len(comment) > 6 and re.search(r'[\u4e00-\u9fff]', comment):
                capabilities.append(comment[:80])

    elif proj_type == "node":
        for route in context.get("routes", []):
            title = route.get("title", "")
            if title:
                capabilities.append(f"{title} ({route['path']})")

    # Supplement from commits if capabilities are thin
    if len(capabilities) < 3:
        for commit in commits[:15]:
            msg = re.sub(r'^(feat|fix|chore|refactor|perf|style|docs|test)[\s:：（(]*[^)）]*[)）]?\s*', '', commit).strip()
            if len(msg) > 6 and msg.lower() not in ("fix", "update", "merge", "init"):
                capabilities.append(msg[:80])

    # If still thin, add utility caps
    if len(capabilities) < 3:
        capabilities.extend(utility_caps)

    # Deduplicate and prioritize Chinese descriptions
    seen = set()
    chinese_caps = []
    english_caps = []
    for cap in capabilities:
        # Truncate at natural boundary (max 80 chars, break at Chinese punctuation)
        if len(cap) > 80:
            m = re.search(r'[\u3002\uff0c\uff1b\uff1a]', cap[30:80])
            if m:
                cap = cap[:30 + m.start()]
            else:
                cap = cap[:80]

        normalized = cap.lower().strip()
        if normalized not in seen and len(cap) > 5:
            seen.add(normalized)
            if re.search(r'[\u4e00-\u9fff]', cap):
                chinese_caps.append(cap)
            else:
                english_caps.append(cap)

    return (chinese_caps + english_caps)[:12]


def _detect_service_type(context, proj_type, basic_meta):
    """判断服务类型：Web API / 微服务(RPC) / 管理后台 / 前端 / 基础库。"""
    if proj_type == "node":
        return "frontend"
    if proj_type in ("java-maven", "java-gradle"):
        controllers = context.get("controllers", [])
        moa_services = context.get("moa_services", [])
        if controllers and moa_services:
            return "web_and_rpc"
        if controllers:
            return "web_api"
        if moa_services:
            return "rpc_service"
        modules = basic_meta.get("modules", [])
        if modules:
            return "multi_module"
        return "service"
    if proj_type == "php":
        controllers = context.get("controllers", [])
        if controllers:
            return "php_api"
        return "php_service"
    return "unknown"


def _generate_description(repo_id, service_type, capabilities, context, basic_meta):
    """生成一段有业务意义的项目描述。"""
    name = repo_id.split("/")[-1]

    # If we have good capabilities, use top ones
    if capabilities:
        top_caps = capabilities[:3]
        cap_text = "；".join(top_caps)
        if service_type == "web_api":
            return f"SoulChill 客户端 Web API 服务，核心能力包括：{cap_text}。"
        elif service_type == "rpc_service":
            return f"SoulChill 内部 RPC 微服务，核心能力包括：{cap_text}。"
        elif service_type == "web_and_rpc":
            return f"SoulChill 服务（Web API + RPC），核心能力包括：{cap_text}。"
        elif service_type == "frontend":
            return f"SoulChill 前端应用，提供：{cap_text}。"
        elif service_type == "php_api":
            return f"SoulChill PHP API 服务，核心能力包括：{cap_text}。"
        elif service_type == "php_service":
            return f"SoulChill PHP 服务，核心能力包括：{cap_text}。"
        else:
            return f"SoulChill 服务，核心能力包括：{cap_text}。"

    # Fallback: use pom description or config
    pom_desc = basic_meta.get("pom_info", {}).get("description", "")
    if pom_desc and pom_desc != name:
        return pom_desc

    return f"SoulChill 产品线 {name} 服务。"


def generate_readme(repo_id, proj_type, basic_meta, biz_context, topo_info):
    """生成高质量 README。"""
    name = repo_id.split("/")[-1]
    context = biz_context.get("context", {})
    commits = biz_context.get("commits", [])
    existing_readme = basic_meta.get("existing_readme", "")

    # Tech stack
    lang, framework, build_tool = "Java", "Spring Boot (momoboot)", "Maven"
    if proj_type == "php":
        lang, framework, build_tool = "PHP", "MPF (Momo PHP Framework)", "Composer"
    elif proj_type == "node":
        lang, framework, build_tool = "TypeScript/JavaScript", "Node.js", "npm"
        pkg = basic_meta.get("package_json", {})
        deps = pkg.get("dependencies", [])
        if any(d in deps for d in ["react", "next", "@umijs/max"]):
            framework = "React (Umi)"
        elif "vue" in deps:
            framework = "Vue"
    elif proj_type == "java-gradle":
        build_tool = "Gradle"

    # Middleware
    middlewares = set()
    if proj_type in ("java-maven", "java-gradle"):
        for dep in basic_meta.get("pom_info", {}).get("key_deps", []):
            if "redis" in dep: middlewares.add("Redis")
            if "kafka" in dep: middlewares.add("Kafka")
            if "mysql" in dep or "mybatis" in dep: middlewares.add("MySQL")
            if "mongo" in dep: middlewares.add("MongoDB")
            if "moa" in dep: middlewares.add("MOA (RPC)")
    elif proj_type == "php":
        middlewares.update(["Redis", "MySQL", "MOA (RPC)"])

    # Business capabilities
    capabilities = _summarize_capabilities(context, commits, proj_type)
    service_type = _detect_service_type(context, proj_type, basic_meta)
    description = _generate_description(repo_id, service_type, capabilities, context, basic_meta)

    # Architecture layer
    layer = topo_info.get("layerName", "")
    layer_map = {
        "web-interface": "Web 接口层", "microservice": "微服务层",
        "admin-web": "管理后台", "admin-rpc": "管理后台 RPC",
        "frontend": "前端应用", "common": "公共基础库",
        "payment": "支付层", "tool": "工具/平台",
    }
    layer_desc = layer_map.get(layer, "")

    # Build README
    lines = [f"# {name}", "", description, ""]

    # Tech stack section
    lines.append("## 技术栈")
    lines.append("")
    lines.append(f"- 语言: {lang}")
    lines.append(f"- 框架: {framework}")
    lines.append(f"- 构建: {build_tool}")
    if middlewares:
        lines.append(f"- 中间件: {', '.join(sorted(middlewares))}")
    if layer_desc:
        lines.append(f"- 架构层级: {layer_desc}")
    lines.append("")

    # Business capabilities section
    if capabilities:
        lines.append("## 核心业务能力")
        lines.append("")
        for cap in capabilities[:10]:
            lines.append(f"- {cap}")
        lines.append("")

    # API endpoints (if web service)
    if service_type in ("web_api", "web_and_rpc", "php_api"):
        controllers = context.get("controllers", [])
        has_routes = any(ctrl.get("routes") for ctrl in controllers)
        if has_routes:
            lines.append("## 主要接口")
            lines.append("")
            for ctrl in controllers[:6]:
                if ctrl.get("routes"):
                    base = ctrl.get("base_path", "")
                    ctrl_name = ctrl.get("class_name", "")
                    ctrl_doc = ctrl.get("class_doc", "")
                    header = f"### {ctrl_name}" + (f" — {ctrl_doc}" if ctrl_doc else "")
                    lines.append(header)
                    if base:
                        lines.append(f"基础路径: `{base}`")
                    lines.append("")
                    for route in ctrl.get("routes", [])[:6]:
                        path = route.get("path", "")
                        method = route.get("method", "")
                        comment = route.get("comment", "")
                        if comment:
                            lines.append(f"- `{path}` — {comment}")
                        elif method:
                            lines.append(f"- `{path}` → `{method}()`")
                        else:
                            lines.append(f"- `{path}`")
                    lines.append("")

    # MOA RPC interfaces
    if service_type in ("rpc_service", "web_and_rpc"):
        moa_services = context.get("moa_services", [])
        if moa_services:
            lines.append("## RPC 接口 (MOA)")
            lines.append("")
            for moa in moa_services[:3]:
                lines.append(f"### {moa['class_name']}")
                lines.append(f"Service URI: `{moa['service_uri']}`")
                lines.append("")
                for method in moa.get("methods", [])[:8]:
                    m_name = method.get("name", "")
                    m_doc = method.get("doc", "")
                    ret = method.get("return_type", "")
                    if m_doc:
                        doc_brief = re.split(r'[。.；;]', m_doc)[0].strip()[:80]
                        lines.append(f"- `{m_name}()` — {doc_brief}")
                    else:
                        lines.append(f"- `{m_name}()` → {ret}")
                lines.append("")

    # Frontend pages/routes
    if service_type == "frontend":
        pages = context.get("pages", [])
        routes = context.get("routes", [])
        if routes:
            lines.append("## 功能模块")
            lines.append("")
            for route in routes[:15]:
                title = route.get("title", "")
                path = route.get("path", "")
                if title:
                    lines.append(f"- **{title}** (`{path}`)")
                else:
                    lines.append(f"- `{path}`")
            lines.append("")
        elif pages:
            lines.append("## 页面模块")
            lines.append("")
            for p in pages[:15]:
                lines.append(f"- {p}")
            lines.append("")

    # Multi-module structure
    modules = basic_meta.get("modules", [])
    if modules:
        lines.append("## 模块结构")
        lines.append("")
        for mod in modules:
            mod_info = basic_meta.get("module_info", {}).get(mod, {})
            mod_desc = mod_info.get("description", "")
            if mod_desc:
                lines.append(f"- `{mod}` — {mod_desc}")
            else:
                lines.append(f"- `{mod}`")
        lines.append("")

    # Recent development
    meaningful_commits = [c for c in commits if len(c) > 5 and c not in ("fix", "update", "merge")]
    if meaningful_commits:
        lines.append("## 近期开发")
        lines.append("")
        for c in meaningful_commits[:6]:
            lines.append(f"- {c}")
        lines.append("")

    # Preserve existing README
    if existing_readme:
        preserved = _extract_valuable_content(existing_readme, name)
        if preserved:
            lines.append("---")
            lines.append("")
            lines.append(preserved)
            lines.append("")

    return "\n".join(lines)


def _extract_valuable_content(readme_content, project_name):
    lines = readme_content.strip().split("\n")
    preserved = []
    skip = True
    for line in lines:
        stripped = line.strip()
        if skip:
            if stripped.startswith("# ") and project_name.lower() in stripped.lower():
                continue
            if not stripped:
                continue
            skip = False
        preserved.append(line)
    result = "\n".join(preserved).strip()
    return result if len(result) > 30 else ""


def process_repo(repo_id, proj_type, basic_meta, biz_context, topo_info):
    """Generate and push README."""
    repo_path = os.path.join(REPOS_ROOT, repo_id)
    if not os.path.isdir(repo_path):
        return {"repo_id": repo_id, "status": "error", "message": "not found"}

    readme_content = generate_readme(repo_id, proj_type, basic_meta, biz_context, topo_info)

    _git_run(repo_path, ["checkout", "master"])
    _git_run(repo_path, ["pull", "origin", "master"])
    ok, _ = _git_run(repo_path, ["checkout", BRANCH_NAME])
    if not ok:
        _git_run(repo_path, ["checkout", "-b", BRANCH_NAME])

    readme_path = os.path.join(repo_path, "README.md")
    with open(readme_path, "w", encoding="utf-8") as f:
        f.write(readme_content)

    _git_run(repo_path, ["add", "README.md"])
    ok, msg = _git_run(repo_path, ["commit", "--amend", "--no-edit", "--allow-empty"])
    if not ok:
        ok, msg = _git_run(repo_path, ["commit", "-m", COMMIT_MSG])
        if not ok:
            _git_run(repo_path, ["checkout", "master"])
            return {"repo_id": repo_id, "status": "skipped", "message": "no changes"}

    ok, msg = _git_run(repo_path, ["push", "--force", "origin", BRANCH_NAME])
    _git_run(repo_path, ["checkout", "master"])

    if not ok:
        return {"repo_id": repo_id, "status": "error", "message": f"push failed: {msg}"}
    return {"repo_id": repo_id, "status": "success"}


def main():
    with open(sys.argv[1]) as f:
        basic_metas = {r["repo_id"]: r for r in json.load(f)}
    with open(sys.argv[2]) as f:
        biz_contexts = {r["repo_id"]: r for r in json.load(f)}
    with open(sys.argv[3]) as f:
        mr_results = {r["repo_id"]: r for r in json.load(f)}

    topology = {}
    if len(sys.argv) > 4:
        with open(sys.argv[4]) as f:
            topo_data = json.load(f)
            topology = {n["repoId"]: n for n in topo_data.get("nodes", [])}

    results = []
    repo_ids = [rid for rid in basic_metas.keys() if mr_results.get(rid, {}).get("status") != "error"]
    total = len(repo_ids)

    for i, repo_id in enumerate(repo_ids, 1):
        basic = basic_metas[repo_id]
        biz = biz_contexts.get(repo_id, {})
        topo = topology.get(repo_id, {})
        proj_type = basic.get("type", "unknown")

        print(f"[{i}/{total}] {repo_id}...", file=sys.stderr)
        try:
            result = process_repo(repo_id, proj_type, basic, biz, topo)
        except Exception as e:
            result = {"repo_id": repo_id, "status": "error", "message": str(e)}
        results.append(result)
        print(f"  → {result['status']}", file=sys.stderr)
        if i % 5 == 0:
            time.sleep(1)

    json.dump(results, sys.stdout, ensure_ascii=False, indent=2)
    success = sum(1 for r in results if r["status"] == "success")
    print(f"\nDone: {success}/{total} success", file=sys.stderr)


if __name__ == "__main__":
    main()
