"""基于深度代码分析结果重新生成精准 README.md，并 force push 更新已有 MR。

使用实际代码分析（Controller/Service/MOA 接口/最近提交）来描述项目功能，
而非简单的名称推断。
"""
import json
import os
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request

REPOS_ROOT = "/home/momobot/repos"
GITLAB_URL = "https://git.wemomo.com"
GITLAB_TOKEN = os.getenv("GITLAB_TOKEN", "")
BRANCH_NAME = "docs/add-readme"
COMMIT_MSG = "docs: add project README.md"


def _git_run(repo_path, args):
    result = subprocess.run(
        ["git"] + args, cwd=repo_path,
        capture_output=True, text=True, timeout=60,
    )
    return result.returncode == 0, (result.stdout + result.stderr).strip()


def _infer_description_from_code(repo_id, proj_type, analysis, recent_commits, basic_meta):
    """根据实际代码分析结果推断项目功能描述。"""
    controllers = analysis.get("controllers", [])
    services = analysis.get("services", [])
    moa_interfaces = analysis.get("moa_interfaces", [])
    config_summary = analysis.get("config_summary", "")

    # Collect meaningful keywords from code
    all_names = []
    for c in controllers:
        all_names.append(c.get("name", ""))
        for ep in c.get("endpoints", []):
            all_names.append(ep.get("path", ""))
            all_names.append(ep.get("method", ""))
    for s in services:
        all_names.append(s.get("name", ""))
        if s.get("comment"):
            all_names.append(s["comment"])
        all_names.extend(s.get("methods", []))
    for m in moa_interfaces:
        all_names.append(m.get("name", ""))
        all_names.extend(m.get("methods", []))

    # Also check commit messages for domain keywords
    commit_text = " ".join(recent_commits)
    all_text = " ".join(all_names) + " " + commit_text

    # Node/frontend specific
    if proj_type == "node":
        pages = analysis.get("pages", [])
        routes = analysis.get("routes", [])
        apis = analysis.get("apis", [])
        desc = analysis.get("description", "")
        if desc:
            return desc
        all_text += " ".join(pages + routes + apis)

    # Domain detection from actual code content
    domains = _detect_domains(all_text, controllers, services, moa_interfaces)

    # Build description
    project_name = repo_id.split("/")[-1]

    if proj_type in ("java-maven", "java-gradle"):
        if controllers:
            ctrl_names = [c["name"].replace("Controller", "") for c in controllers[:5]]
            ctrl_str = "、".join(ctrl_names[:3])
            if moa_interfaces:
                return f"提供 {ctrl_str} 等 REST API 接口，同时暴露 MOA RPC 服务供内部调用。{domains}"
            return f"对客户端暴露 REST API，核心模块包括 {ctrl_str}。{domains}"
        elif moa_interfaces:
            moa_names = [m["name"].replace("ServiceImpl", "").replace("Service", "") for m in moa_interfaces[:3]]
            moa_str = "、".join(moa_names)
            return f"内部 MOA RPC 微服务，提供 {moa_str} 等能力。{domains}"
        elif services:
            svc_names = [s["name"].replace("Service", "").replace("Impl", "") for s in services[:4] if s["name"] != "IActivityService"]
            svc_str = "、".join(svc_names[:3]) if svc_names else project_name
            return f"微服务，核心能力包括 {svc_str}。{domains}"
        else:
            return f"{domains}" if domains else f"Java 服务。"
    elif proj_type == "php":
        php_controllers = analysis.get("controllers", [])
        if php_controllers:
            ctrl_names = [c["name"].replace("Controller", "").replace("_Controller", "") for c in php_controllers[:4]]
            ctrl_str = "、".join(ctrl_names[:3])
            return f"PHP 服务，包含 {ctrl_str} 等接口。{domains}"
        scripts = analysis.get("scripts", [])
        if scripts:
            return f"PHP 服务，包含后台任务和定时脚本。{domains}"
        return f"PHP 服务。{domains}"
    elif proj_type == "node":
        pages = analysis.get("pages", [])
        routes = analysis.get("routes", [])
        if pages:
            return f"前端应用，包含 {len(pages)} 个页面/视图。{domains}"
        if routes:
            return f"前端应用。{domains}"
        return f"前端/Node.js 项目。{domains}"

    return f"{domains}" if domains else f"SoulChill 产品线服务。"


def _detect_domains(text, controllers, services, moa_interfaces):
    """从代码内容中检测业务领域。"""
    text_lower = text.lower()
    detected = []

    domain_signals = {
        "房间/直播间管理": ["room", "live", "stream", "anchor", "主播", "房间", "直播"],
        "礼物/送礼": ["gift", "送礼", "礼物", "打赏"],
        "支付/钱包": ["pay", "wallet", "recharge", "充值", "支付", "钱包", "cashier", "收银"],
        "用户体系": ["user", "profile", "account", "register", "login", "用户"],
        "IM/消息": ["im", "message", "chat", "消息", "聊天", "通知"],
        "游戏/互动": ["game", "lottery", "jackpot", "pk", "抽奖", "游戏", "对战"],
        "活动/运营": ["activity", "campaign", "rank", "排行", "活动", "奖励"],
        "商业化/营收": ["revenue", "income", "salary", "分成", "营收", "结算"],
        "管理后台": ["admin", "manage", "dashboard", "后台", "管理"],
        "推送/通知": ["push", "notification", "推送"],
        "反垃圾/审核": ["spam", "antispam", "audit", "review", "审核"],
        "国际化": ["i18n", "locale", "translation", "翻译", "多语言"],
        "家族/公会": ["family", "guild", "家族", "公会"],
        "积分/等级": ["credit", "level", "score", "积分", "等级", "经验"],
        "装扮/道具": ["accessory", "badge", "avatar", "装扮", "道具", "徽章"],
        "签到/任务": ["signin", "task", "checkin", "签到", "任务"],
        "商品/道具管理": ["product", "item", "shop", "商品", "商城", "道具"],
        "关系链": ["relation", "follow", "friend", "关注", "好友", "关系"],
        "Feed/动态": ["feed", "moment", "动态", "信息流"],
        "版本/配置": ["version", "config", "配置", "版本"],
    }

    for domain, keywords in domain_signals.items():
        score = sum(1 for kw in keywords if kw in text_lower)
        if score >= 2:
            detected.append((domain, score))

    # Sort by relevance
    detected.sort(key=lambda x: -x[1])
    if detected:
        top_domains = [d[0] for d in detected[:3]]
        return "主要涉及" + "、".join(top_domains) + "业务。"
    return ""


def generate_readme(repo_id, proj_type, basic_meta, deep_analysis, topo_info, mr_info):
    """Generate accurate README based on deep code analysis."""
    name = repo_id.split("/")[-1]
    analysis = deep_analysis.get("analysis", {})
    recent_commits = deep_analysis.get("recent_commits", [])
    existing_readme = basic_meta.get("existing_readme", "")

    # Tech stack
    lang = "Java"
    framework = "Spring Boot (momoboot)"
    build_tool = "Maven"

    if proj_type == "php":
        lang = "PHP"
        framework = "MPF (Momo PHP Framework)"
        build_tool = "Composer"
    elif proj_type == "node":
        lang = "TypeScript/JavaScript"
        pkg = basic_meta.get("package_json", {})
        deps = pkg.get("dependencies", [])
        if "react" in deps or "next" in deps or "@umijs/max" in deps:
            framework = "React (Umi)"
        elif "vue" in deps or "@vue/cli-service" in [d for d in deps]:
            framework = "Vue"
        elif "express" in deps:
            framework = "Express"
        else:
            framework = "Node.js"
        build_tool = "npm/pnpm"
    elif proj_type == "java-gradle":
        build_tool = "Gradle"

    # Middleware detection (from basic metadata)
    middlewares = set()
    if proj_type in ("java-maven", "java-gradle"):
        pom_info = basic_meta.get("pom_info", {})
        for dep in pom_info.get("key_deps", []):
            if "redis" in dep:
                middlewares.add("Redis")
            if "kafka" in dep:
                middlewares.add("Kafka")
            if "mysql" in dep or "mybatis" in dep:
                middlewares.add("MySQL")
            if "mongo" in dep:
                middlewares.add("MongoDB")
            if "moa" in dep:
                middlewares.add("MOA (RPC)")
        config = basic_meta.get("app_config_snippet", "")
        if "redis" in config.lower():
            middlewares.add("Redis")
        if "kafka" in config.lower():
            middlewares.add("Kafka")
        if "datasource" in config.lower() or "mysql" in config.lower():
            middlewares.add("MySQL")
    elif proj_type == "php":
        middlewares.update(["Redis", "MySQL", "MOA (RPC)"])

    # Generate description from actual code analysis
    description = _infer_description_from_code(repo_id, proj_type, analysis, recent_commits, basic_meta)

    # Topology layer
    layer = topo_info.get("layerName", "")
    layer_map = {
        "web-interface": "Web 接口层",
        "microservice": "微服务层",
        "admin-web": "管理后台",
        "admin-rpc": "管理后台 RPC 服务",
        "frontend": "前端应用",
        "common": "公共基础库",
        "payment": "支付层",
        "tool": "工具/平台",
    }
    layer_desc = layer_map.get(layer, "")

    # Build README
    lines = [f"# {name}", ""]
    lines.append(description)
    lines.append("")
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

    # Core modules section - based on actual code
    lines.append("## 核心模块")
    lines.append("")

    if proj_type in ("java-maven", "java-gradle"):
        controllers = analysis.get("controllers", [])
        services = analysis.get("services", [])
        moa_interfaces = analysis.get("moa_interfaces", [])

        if controllers:
            lines.append("### API 接口")
            lines.append("")
            for ctrl in controllers[:6]:
                comment = f" — {ctrl['comment']}" if ctrl.get("comment") else ""
                base = ctrl.get("base_path", "")
                base_str = f" (`{base}`)" if base else ""
                lines.append(f"- **{ctrl['name']}**{base_str}{comment}")
                for ep in ctrl.get("endpoints", [])[:4]:
                    lines.append(f"  - `{ep.get('path', '')}` → {ep.get('method', '')}")
            lines.append("")

        if moa_interfaces:
            lines.append("### MOA RPC 接口")
            lines.append("")
            for moa in moa_interfaces[:5]:
                uri = moa.get("service_uri", "")
                lines.append(f"- **{moa['name']}** (`{uri}`)")
                for m in moa.get("methods", [])[:5]:
                    lines.append(f"  - `{m}()`")
            lines.append("")

        if services and not controllers and not moa_interfaces:
            lines.append("### 服务层")
            lines.append("")
            for svc in services[:6]:
                comment = f" — {svc['comment'][:60]}" if svc.get("comment") else ""
                lines.append(f"- **{svc['name']}**{comment}")
                if svc.get("methods"):
                    methods_str = ", ".join(f"`{m}`" for m in svc["methods"][:5])
                    lines.append(f"  - 方法: {methods_str}")
            lines.append("")

    elif proj_type == "php":
        php_ctrls = analysis.get("controllers", [])
        models = analysis.get("models", [])
        scripts = analysis.get("scripts", [])

        if php_ctrls:
            lines.append("### 控制器")
            lines.append("")
            for ctrl in php_ctrls[:8]:
                methods_str = ", ".join(f"`{m}`" for m in ctrl.get("methods", [])[:5])
                lines.append(f"- **{ctrl['name']}**: {methods_str}")
            lines.append("")

        if scripts:
            lines.append("### 后台任务")
            lines.append("")
            for s in scripts[:8]:
                lines.append(f"- `{s}`")
            lines.append("")

    elif proj_type == "node":
        pages = analysis.get("pages", [])
        routes = analysis.get("routes", [])
        apis = analysis.get("apis", [])

        if routes:
            lines.append("### 路由")
            lines.append("")
            for r in routes[:10]:
                lines.append(f"- `{r}`")
            lines.append("")

        if pages and len(pages) <= 15:
            lines.append("### 页面")
            lines.append("")
            for p in pages[:10]:
                lines.append(f"- `{p}`")
            lines.append("")

    # Multi-module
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

    # Recent development focus (from commits)
    if recent_commits:
        lines.append("## 近期开发动态")
        lines.append("")
        for c in recent_commits[:5]:
            # Remove hash prefix
            msg = re.sub(r'^[a-f0-9]+ ', '', c)
            lines.append(f"- {msg}")
        lines.append("")

    # Preserve existing README valuable content
    if existing_readme:
        preserved = _extract_valuable_content(existing_readme, name)
        if preserved:
            lines.append("---")
            lines.append("")
            lines.append(preserved)
            lines.append("")

    return "\n".join(lines)


def _extract_valuable_content(readme_content, project_name):
    """Extract content worth preserving from existing README."""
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
    if len(result) < 30:
        return ""
    return result


def process_repo(repo_id, proj_type, basic_meta, deep_analysis, topo_info, mr_info):
    """Update README and force push to existing branch."""
    repo_path = os.path.join(REPOS_ROOT, repo_id)
    if not os.path.isdir(repo_path):
        return {"repo_id": repo_id, "status": "error", "message": "not found"}

    # Generate improved README
    readme_content = generate_readme(repo_id, proj_type, basic_meta, deep_analysis, topo_info, mr_info)

    # Git operations
    _git_run(repo_path, ["checkout", "master"])
    _git_run(repo_path, ["pull", "origin", "master"])

    # Switch to existing branch or create new
    ok, _ = _git_run(repo_path, ["checkout", BRANCH_NAME])
    if not ok:
        _git_run(repo_path, ["checkout", "-b", BRANCH_NAME])

    # Write README
    readme_path = os.path.join(repo_path, "README.md")
    with open(readme_path, "w", encoding="utf-8") as f:
        f.write(readme_content)

    # Amend existing commit or create new
    _git_run(repo_path, ["add", "README.md"])
    ok, msg = _git_run(repo_path, ["commit", "--amend", "--no-edit", "--allow-empty"])
    if not ok:
        ok, msg = _git_run(repo_path, ["commit", "-m", COMMIT_MSG])
        if not ok:
            _git_run(repo_path, ["checkout", "master"])
            return {"repo_id": repo_id, "status": "skipped", "message": "no changes"}

    # Force push
    ok, msg = _git_run(repo_path, ["push", "--force", "origin", BRANCH_NAME])
    _git_run(repo_path, ["checkout", "master"])

    if not ok:
        return {"repo_id": repo_id, "status": "error", "message": f"push failed: {msg}"}

    # Return correct MR URL
    gitlab_path = mr_info.get("gitlab_path", repo_id)
    mr_iid = mr_info.get("mr_iid", "")
    mr_url = f"{GITLAB_URL}/{gitlab_path}/-/merge_requests/{mr_iid}" if mr_iid else ""

    return {"repo_id": repo_id, "status": "success", "mr_url": mr_url}


def main():
    if len(sys.argv) < 4:
        print("Usage: python3 regenerate_readmes.py <basic_meta.json> <deep_analysis.json> <mr_results_fixed.json> [topology.json]", file=sys.stderr)
        sys.exit(1)

    with open(sys.argv[1]) as f:
        basic_metas = {r["repo_id"]: r for r in json.load(f)}
    with open(sys.argv[2]) as f:
        deep_analyses = {r["repo_id"]: r for r in json.load(f)}
    with open(sys.argv[3]) as f:
        mr_results = {r["repo_id"]: r for r in json.load(f)}

    topology = {}
    if len(sys.argv) > 4:
        with open(sys.argv[4]) as f:
            topo_data = json.load(f)
            topology = {n["repoId"]: n for n in topo_data.get("nodes", [])}

    if not GITLAB_TOKEN:
        print("ERROR: GITLAB_TOKEN required", file=sys.stderr)
        sys.exit(1)

    results = []
    repo_ids = list(basic_metas.keys())
    total = len(repo_ids)

    for i, repo_id in enumerate(repo_ids, 1):
        basic = basic_metas[repo_id]
        deep = deep_analyses.get(repo_id, {})
        mr_info = mr_results.get(repo_id, {})
        topo_info = topology.get(repo_id, {})
        proj_type = basic.get("type", "unknown")

        # Skip repos that errored in original run (no MR to update)
        if mr_info.get("status") == "error":
            results.append({"repo_id": repo_id, "status": "skipped", "message": "no MR (permission denied)"})
            print(f"[{i}/{total}] Skipping {repo_id} (no MR)", file=sys.stderr)
            continue

        print(f"[{i}/{total}] Updating {repo_id}...", file=sys.stderr)
        try:
            result = process_repo(repo_id, proj_type, basic, deep, topo_info, mr_info)
        except Exception as e:
            result = {"repo_id": repo_id, "status": "error", "message": str(e)}

        results.append(result)
        print(f"  → {result['status']}: {result.get('mr_url', result.get('message', ''))}", file=sys.stderr)

        if i % 5 == 0:
            time.sleep(1)

    json.dump(results, sys.stdout, ensure_ascii=False, indent=2)

    success = sum(1 for r in results if r["status"] == "success")
    skipped = sum(1 for r in results if r["status"] == "skipped")
    errors = sum(1 for r in results if r["status"] == "error")
    print(f"\n\nSummary: {success} updated, {skipped} skipped, {errors} errors", file=sys.stderr)


if __name__ == "__main__":
    main()
