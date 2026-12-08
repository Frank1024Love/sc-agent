"""批量为 71 个仓库生成 README.md 并创建 GitLab MR。

在服务器端运行:
  python3 batch_readme_and_mr.py /tmp/repos_metadata.json /tmp/topology.json

输出: /tmp/mr_results.json (每个仓库的 MR 链接或错误信息)
"""
import json
import os
import subprocess
import sys
import time
import urllib.parse
import urllib.request

REPOS_ROOT = "/home/momobot/repos"
GITLAB_URL = "https://git.wemomo.com"
GITLAB_TOKEN = os.getenv("GITLAB_TOKEN", "")
BRANCH_NAME = "docs/add-readme"
MR_TITLE = "docs: 添加/更新项目 README"
COMMIT_MSG = "docs: add project README.md"

TOPOLOGY = {}


def _gitlab_api(method, path, data=None):
    """Call GitLab API."""
    url = f"{GITLAB_URL}/api/v4{path}"
    headers = {"PRIVATE-TOKEN": GITLAB_TOKEN, "Content-Type": "application/json"}
    body = json.dumps(data).encode() if data else None
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as e:
        err_body = e.read().decode() if e.fp else ""
        return {"error": f"HTTP {e.code}", "detail": err_body}
    except Exception as e:
        return {"error": str(e)}


def _get_project_id(repo_id):
    """Get GitLab project ID from repo_id like 'soulchill/room-web'."""
    encoded = urllib.parse.quote(repo_id, safe="")
    result = _gitlab_api("GET", f"/projects/{encoded}")
    if "id" in result:
        return result["id"]
    encoded_full = urllib.parse.quote(f"live/soulchill/{repo_id.split('/')[-1]}", safe="")
    result2 = _gitlab_api("GET", f"/projects/{encoded_full}")
    return result2.get("id")


def _git_run(repo_path, args):
    """Run git command in repo."""
    result = subprocess.run(
        ["git"] + args, cwd=repo_path,
        capture_output=True, text=True, timeout=60,
    )
    return result.returncode == 0, (result.stdout + result.stderr).strip()


def generate_readme(repo_meta, topo_info):
    """Generate README.md content based on metadata and topology."""
    name = repo_meta["name"]
    repo_id = repo_meta["repo_id"]
    proj_type = repo_meta.get("type", "unknown")
    existing = repo_meta.get("existing_readme", "")

    # Determine tech stack
    lang = "Java"
    framework = "Spring Boot (momoboot)"
    build_tool = "Maven"

    if proj_type == "php":
        lang = "PHP"
        framework = "MPF (Momo PHP Framework)"
        build_tool = "Composer"
    elif proj_type == "node":
        lang = "TypeScript/JavaScript"
        pkg = repo_meta.get("package_json", {})
        deps = pkg.get("dependencies", [])
        if "react" in deps or "next" in deps:
            framework = "React"
        elif "vue" in deps:
            framework = "Vue"
        elif "express" in deps or "fastify" in deps:
            framework = "Express/Fastify"
        else:
            framework = "Node.js"
        build_tool = "npm/pnpm"
    elif proj_type == "java-gradle":
        build_tool = "Gradle"

    # Determine middleware from dependencies
    middlewares = set()
    if proj_type == "java-maven":
        pom_info = repo_meta.get("pom_info", {})
        key_deps = pom_info.get("key_deps", [])
        for dep in key_deps:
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
        config = repo_meta.get("app_config_snippet", "")
        if "redis" in config.lower():
            middlewares.add("Redis")
        if "kafka" in config.lower():
            middlewares.add("Kafka")
        if "mysql" in config.lower() or "datasource" in config.lower():
            middlewares.add("MySQL")
    elif proj_type == "php":
        middlewares.update(["Redis", "MySQL", "MOA (RPC)"])

    # Determine description from multiple sources
    description = ""
    pom_desc = repo_meta.get("pom_info", {}).get("description", "")
    if pom_desc and pom_desc != name:
        description = pom_desc

    if not description and proj_type == "node":
        pkg_desc = repo_meta.get("package_json", {}).get("description", "")
        if pkg_desc:
            description = pkg_desc

    # Use topology info
    topo_desc = topo_info.get("description", "")
    layer = topo_info.get("layerName", "")
    if topo_desc and topo_desc != name and not description:
        description = topo_desc

    # Generate project description based on name patterns and structure
    if not description:
        description = _infer_description(name, layer, proj_type, repo_meta)

    # Layer mapping for architecture position
    layer_desc = {
        "web-interface": "Web 接口层（对外暴露 REST API）",
        "microservice": "微服务层（内部业务逻辑）",
        "admin-web": "管理后台（运营管理系统）",
        "admin-rpc": "管理后台 RPC 服务（管理系统后端）",
        "frontend": "前端应用（Web UI）",
        "common": "公共基础库（被多个服务依赖）",
        "payment": "支付相关服务",
        "tool": "工具/平台服务",
    }.get(layer, "")

    # Build README content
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
    lines.append("")
    lines.append("## 项目简介")
    lines.append("")
    arch_line = f"本项目属于 SoulChill 产品线{layer_desc}。" if layer_desc else "本项目属于 SoulChill 产品线。"
    lines.append(arch_line)

    # Add module info for multi-module projects
    modules = repo_meta.get("modules", [])
    if modules:
        lines.append("")
        lines.append("### 模块结构")
        lines.append("")
        for mod in modules:
            mod_info = repo_meta.get("module_info", {}).get(mod, {})
            mod_desc = mod_info.get("description", "")
            if mod_desc:
                lines.append(f"- `{mod}` — {mod_desc}")
            else:
                lines.append(f"- `{mod}`")

    # Add java packages info
    packages = repo_meta.get("java_packages", [])
    if packages and len(packages) <= 8:
        lines.append("")
        lines.append("### 核心包路径")
        lines.append("")
        for pkg in packages[:5]:
            lines.append(f"- `{pkg}`")

    # Merge existing README content if present
    if existing:
        preserved = _extract_valuable_content(existing, name)
        if preserved:
            lines.append("")
            lines.append("---")
            lines.append("")
            lines.append(preserved)

    lines.append("")
    return "\n".join(lines)


def _infer_description(name, layer, proj_type, meta):
    """Infer project description from naming conventions."""
    name_lower = name.lower().replace("-", " ").replace("_", " ")

    patterns = {
        "room": "房间/直播间相关",
        "user": "用户相关",
        "activity": "活动相关",
        "gift": "礼物相关",
        "payment": "支付相关",
        "wallet": "钱包相关",
        "im": "即时通讯相关",
        "push": "消息推送",
        "admin": "管理后台",
        "game": "游戏相关",
        "commerce": "商业化/电商",
        "coupon": "优惠券",
        "badge": "徽章/成就",
        "feed": "信息流/动态",
        "session": "会话管理",
        "relation": "用户关系",
        "device": "设备管理",
        "salary": "薪酬/收益结算",
        "antispam": "反垃圾/内容审核",
        "version": "版本控制/客户端版本管理",
        "i18n": "国际化/多语言",
        "pk": "PK 对战",
        "credits": "积分",
        "hotbag": "热门/背包",
        "guild": "公会",
        "family": "家族",
        "moment": "动态/朋友圈",
        "numerical": "数值配置",
        "cashier": "收银台",
        "revenue": "营收/分成",
        "accessory": "装扮/配饰",
        "signin": "签到",
        "bind": "账号绑定",
        "profile": "用户资料",
        "product": "商品/道具",
    }

    matched = []
    for key, desc in patterns.items():
        if key in name_lower:
            matched.append(desc)

    if matched:
        biz = "、".join(matched[:2])
        if "service" in name_lower or "engine" in name_lower:
            return f"SoulChill {biz}微服务，提供核心业务逻辑和 RPC 接口。"
        elif "web" in name_lower:
            return f"SoulChill {biz} Web 接口服务，对客户端暴露 REST API。"
        elif "admin" in name_lower and "fe" in name_lower:
            return f"SoulChill {biz}管理后台前端应用。"
        elif "admin" in name_lower:
            return f"SoulChill {biz}管理后台服务。"
        else:
            return f"SoulChill {biz}服务。"

    if layer == "common":
        return "SoulChill 公共基础库，提供通用工具类、配置和基础抽象。"
    if layer == "tool":
        return f"SoulChill 内部工具/平台。"
    if "forge" in name_lower:
        return "SoulChill 活动引擎平台，支持活动快速配置和发布。"

    return f"SoulChill 产品线 {name} 服务。"


def _extract_valuable_content(readme_content, project_name):
    """Extract valuable content from existing README that should be preserved."""
    lines = readme_content.strip().split("\n")
    preserved_lines = []
    skip_header = True

    for line in lines:
        if skip_header:
            stripped = line.strip()
            if stripped.startswith("# ") and project_name.lower() in stripped.lower():
                continue
            if not stripped:
                continue
            skip_header = False

        preserved_lines.append(line)

    result = "\n".join(preserved_lines).strip()
    if len(result) < 20:
        return ""
    return result


def process_repo(repo_meta, topo_info):
    """Process a single repo: generate README, create branch, commit, push, create MR."""
    repo_id = repo_meta["repo_id"]
    repo_path = os.path.join(REPOS_ROOT, repo_id)

    if not os.path.isdir(repo_path):
        return {"repo_id": repo_id, "status": "error", "message": "repo not found"}

    # Generate README content
    readme_content = generate_readme(repo_meta, topo_info)

    # Git operations
    # 1. Ensure we're on master and up to date
    _git_run(repo_path, ["checkout", "master"])
    _git_run(repo_path, ["pull", "origin", "master"])

    # 2. Delete old branch if exists
    _git_run(repo_path, ["branch", "-D", BRANCH_NAME])
    _git_run(repo_path, ["push", "origin", "--delete", BRANCH_NAME])

    # 3. Create new branch
    ok, msg = _git_run(repo_path, ["checkout", "-b", BRANCH_NAME])
    if not ok:
        return {"repo_id": repo_id, "status": "error", "message": f"branch create failed: {msg}"}

    # 4. Write README
    readme_path = os.path.join(repo_path, "README.md")
    with open(readme_path, "w", encoding="utf-8") as f:
        f.write(readme_content)

    # 5. Commit
    _git_run(repo_path, ["add", "README.md"])
    ok, msg = _git_run(repo_path, ["commit", "-m", COMMIT_MSG])
    if not ok:
        # No changes (README identical)
        _git_run(repo_path, ["checkout", "master"])
        return {"repo_id": repo_id, "status": "skipped", "message": "no changes"}

    # 6. Push
    ok, msg = _git_run(repo_path, ["push", "-u", "origin", BRANCH_NAME])
    if not ok:
        _git_run(repo_path, ["checkout", "master"])
        return {"repo_id": repo_id, "status": "error", "message": f"push failed: {msg}"}

    # 7. Create MR via GitLab API
    project_id = _get_project_id(repo_id)
    if not project_id:
        _git_run(repo_path, ["checkout", "master"])
        return {"repo_id": repo_id, "status": "error", "message": "gitlab project not found"}

    mr_result = _gitlab_api("POST", f"/projects/{project_id}/merge_requests", {
        "source_branch": BRANCH_NAME,
        "target_branch": "master",
        "title": MR_TITLE,
        "description": "自动生成项目 README.md 文档（精简版：项目名/简介/技术栈）。\n\n仅涉及 README.md 文件，无代码变更。",
        "remove_source_branch": True,
    })

    # Switch back to master
    _git_run(repo_path, ["checkout", "master"])

    if "iid" in mr_result:
        mr_url = f"{GITLAB_URL}/{repo_id}/-/merge_requests/{mr_result['iid']}"
        return {"repo_id": repo_id, "status": "success", "mr_url": mr_url, "mr_iid": mr_result["iid"]}
    elif "error" in mr_result:
        detail = mr_result.get("detail", "")
        if "already exists" in detail.lower() or "already been taken" in detail.lower():
            return {"repo_id": repo_id, "status": "success", "mr_url": f"{GITLAB_URL}/{repo_id}/-/merge_requests", "message": "MR already exists"}
        return {"repo_id": repo_id, "status": "error", "message": f"MR creation failed: {mr_result}"}
    else:
        return {"repo_id": repo_id, "status": "error", "message": f"unexpected response: {mr_result}"}


def main():
    if len(sys.argv) < 2:
        print("Usage: python3 batch_readme_and_mr.py <metadata.json> [topology.json]", file=sys.stderr)
        sys.exit(1)

    with open(sys.argv[1]) as f:
        repos_meta = json.load(f)

    global TOPOLOGY
    if len(sys.argv) > 2:
        with open(sys.argv[2]) as f:
            topo_data = json.load(f)
            TOPOLOGY = {n["repoId"]: n for n in topo_data.get("nodes", [])}

    if not GITLAB_TOKEN:
        print("ERROR: GITLAB_TOKEN environment variable is required", file=sys.stderr)
        sys.exit(1)

    results = []
    total = len(repos_meta)
    for i, repo_meta in enumerate(repos_meta, 1):
        repo_id = repo_meta["repo_id"]
        if "error" in repo_meta:
            results.append({"repo_id": repo_id, "status": "error", "message": repo_meta["error"]})
            continue

        topo_info = TOPOLOGY.get(repo_id, {})
        print(f"[{i}/{total}] Processing {repo_id}...", file=sys.stderr)

        try:
            result = process_repo(repo_meta, topo_info)
        except Exception as e:
            result = {"repo_id": repo_id, "status": "error", "message": str(e)}

        results.append(result)
        print(f"  → {result['status']}: {result.get('mr_url', result.get('message', ''))}", file=sys.stderr)

        # Brief pause between repos to avoid rate limiting
        if i % 5 == 0:
            time.sleep(1)

    # Output results
    json.dump(results, sys.stdout, ensure_ascii=False, indent=2)

    # Summary
    success = sum(1 for r in results if r["status"] == "success")
    skipped = sum(1 for r in results if r["status"] == "skipped")
    errors = sum(1 for r in results if r["status"] == "error")
    print(f"\n\nSummary: {success} MRs created, {skipped} skipped, {errors} errors", file=sys.stderr)


if __name__ == "__main__":
    main()
