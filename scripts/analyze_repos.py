"""分析多个仓库的项目元信息，输出 JSON 供 README 生成使用。"""
import json
import os
import sys
import xml.etree.ElementTree as ET

REPOS_ROOT = "/home/momobot/repos"

REPOS = [
    "soulchill/room-web",
    "live/fproject-api",
    "soulchill/teamlens",
    "soulchill/user-web",
    "soulchill/game-pulse",
    "soulchill/activity",
    "soulchill/third-game-engine",
    "soulchill/fruit-wars",
    "soulchill/activity-yum",
    "lateral/behavior",
    "soulchill/soulchill-revenue-engine",
    "soulchill/soulchill-cashier-service",
    "soulchill/soulchill-activity-service",
    "soulchill/soulchill-accessory-engine",
    "du.hang/mf-enhance-retrieve",
    "live/live-sc-admin",
    "fe-fproject/rich-admin",
    "soulchill/third-game",
    "soulchill/sc-product",
    "soulchill/memforge",
    "soulchill/coupon",
    "soulchill/sc-bug-report",
    "fe-fproject/local-admin",
    "soulchill/mcp",
    "soulchill/user-service",
    "soulchill/live-sc-salary",
    "soulchill/common",
    "soulchill/sc-admin-moa",
    "fe-fproject/yaahlan-bug-report",
    "fe-fproject/sc-bug-report",
    "soulchill/activity-forge",
    "soulchill/version",
    "soulchill/i18n-service",
    "soulchill/game-vendor",
    "soulchill/rewards-distribute-service",
    "soulchill/soulchill-user-bind",
    "soulchill/payment",
    "soulchill/user-family-service",
    "soulchill/soulchill-feed",
    "trade/guild-admin",
    "soulchill/soulchill-user-profile",
    "soulchill/antispam-service",
    "soulchill/im-service",
    "soulchill/oversea-im-admin",
    "soulchill/gift-service",
    "soulchill/commerce",
    "soulchill/room-im-service",
    "soulchill/game-center",
    "live/live-sc-admin-fe",
    "soulchill/room-service",
    "soulchill/wallet-web",
    "soulchill/mas",
    "soulchill/session-service",
    "lateral/roles",
    "soulchill/sc-user",
    "soulchill/hotbag",
    "soulchill/credits",
    "soulchill/deployromote",
    "soulchill/sc-api-base",
    "soulchill/numerical",
    "chengxueming/momoboot-plugin",
    "soulchill/user-relation",
    "soulchill/activity-new-football",
    "soulchill/activity-greedy",
    "soulchill/aether",
    "soulchill/soulchill-user-device",
    "soulchill/sc-product-admin",
    "soulchill/user-signin-task",
    "soulchill/push-service",
    "soulchill/activity-roulette",
    "soulchill/sc-product-admin-fe",
]


def _safe_read(path, max_bytes=8000):
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            return f.read(max_bytes)
    except Exception:
        return ""


def _parse_pom_description(pom_content):
    """Extract artifactId, description, and key dependencies from pom.xml."""
    info = {}
    try:
        root = ET.fromstring(pom_content)
        ns = ""
        if root.tag.startswith("{"):
            ns = root.tag.split("}")[0] + "}"
        aid = root.find(f"{ns}artifactId")
        if aid is not None:
            info["artifactId"] = aid.text
        desc = root.find(f"{ns}description")
        if desc is not None and desc.text:
            info["description"] = desc.text
        deps = []
        deps_el = root.find(f"{ns}dependencies")
        if deps_el is not None:
            for dep in deps_el.findall(f"{ns}dependency"):
                gid = dep.find(f"{ns}groupId")
                aid2 = dep.find(f"{ns}artifactId")
                if gid is not None and aid2 is not None:
                    dep_str = f"{gid.text}:{aid2.text}"
                    if any(k in dep_str for k in ["spring", "momoboot", "redis", "kafka", "mysql", "mybatis", "moa", "dubbo", "mongo"]):
                        deps.append(dep_str)
            info["key_deps"] = deps[:15]
    except Exception:
        pass
    return info


def _get_top_dirs(repo_path, max_depth=2):
    """Get directory structure up to max_depth."""
    result = []
    for item in sorted(os.listdir(repo_path)):
        if item.startswith(".") or item in ("node_modules", "vendor", "target", "build", "dist", "__pycache__"):
            continue
        full = os.path.join(repo_path, item)
        if os.path.isdir(full):
            sub_items = []
            if max_depth > 1:
                try:
                    for sub in sorted(os.listdir(full))[:10]:
                        if not sub.startswith("."):
                            sub_items.append(sub)
                except Exception:
                    pass
            result.append({"name": item, "type": "dir", "children": sub_items})
        else:
            result.append({"name": item, "type": "file"})
    return result[:30]


def _get_java_packages(repo_path):
    """Find main Java package names."""
    src_main = os.path.join(repo_path, "src", "main", "java")
    if not os.path.isdir(src_main):
        for sub in os.listdir(repo_path):
            candidate = os.path.join(repo_path, sub, "src", "main", "java")
            if os.path.isdir(candidate):
                src_main = candidate
                break
    if not os.path.isdir(src_main):
        return []
    packages = []
    for root, dirs, files in os.walk(src_main):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        if files:
            rel = os.path.relpath(root, src_main).replace(os.sep, ".")
            packages.append(rel)
        if len(packages) >= 10:
            break
    return packages


def _get_php_structure(repo_path):
    """Get PHP project structure hints."""
    info = []
    app_dir = os.path.join(repo_path, "app")
    if os.path.isdir(app_dir):
        for sub in sorted(os.listdir(app_dir))[:15]:
            info.append(f"app/{sub}")
    controllers_dir = os.path.join(repo_path, "app", "controllers")
    if os.path.isdir(controllers_dir):
        controllers = [f for f in os.listdir(controllers_dir) if f.endswith(".php")][:10]
        info.append(f"controllers: {', '.join(controllers)}")
    return info


def analyze_repo(repo_id):
    repo_path = os.path.join(REPOS_ROOT, repo_id)
    if not os.path.isdir(repo_path):
        return {"repo_id": repo_id, "error": "not_found"}

    result = {"repo_id": repo_id, "name": repo_id.split("/")[-1]}

    # Existing README
    readme_path = os.path.join(repo_path, "README.md")
    if os.path.isfile(readme_path):
        result["existing_readme"] = _safe_read(readme_path, 4000)

    # Top-level structure
    result["structure"] = _get_top_dirs(repo_path)

    # Detect project type and extract metadata
    pom_path = os.path.join(repo_path, "pom.xml")
    if os.path.isfile(pom_path):
        result["type"] = "java-maven"
        result["pom_info"] = _parse_pom_description(_safe_read(pom_path))
        result["java_packages"] = _get_java_packages(repo_path)
        # Check for application.yml
        for yml_loc in ["src/main/resources/application.yml", "src/main/resources/application.properties"]:
            yml_path = os.path.join(repo_path, yml_loc)
            if os.path.isfile(yml_path):
                result["app_config_snippet"] = _safe_read(yml_path, 2000)
                break
        # Multi-module?
        modules = [d for d in os.listdir(repo_path) if os.path.isfile(os.path.join(repo_path, d, "pom.xml"))]
        if modules:
            result["modules"] = modules
            for mod in modules[:3]:
                mod_pom = os.path.join(repo_path, mod, "pom.xml")
                mod_info = _parse_pom_description(_safe_read(mod_pom))
                if mod_info:
                    result.setdefault("module_info", {})[mod] = mod_info
    elif os.path.isfile(os.path.join(repo_path, "build.gradle")) or os.path.isfile(os.path.join(repo_path, "build.gradle.kts")):
        result["type"] = "java-gradle"
        gradle_file = "build.gradle.kts" if os.path.isfile(os.path.join(repo_path, "build.gradle.kts")) else "build.gradle"
        result["gradle_snippet"] = _safe_read(os.path.join(repo_path, gradle_file), 3000)
        result["java_packages"] = _get_java_packages(repo_path)
    elif os.path.isfile(os.path.join(repo_path, "composer.json")):
        result["type"] = "php"
        try:
            result["composer"] = json.loads(_safe_read(os.path.join(repo_path, "composer.json")))
        except Exception:
            pass
        result["php_structure"] = _get_php_structure(repo_path)
    elif os.path.isfile(os.path.join(repo_path, "package.json")):
        result["type"] = "node"
        try:
            pkg = json.loads(_safe_read(os.path.join(repo_path, "package.json")))
            result["package_json"] = {
                "name": pkg.get("name"),
                "description": pkg.get("description"),
                "scripts": list((pkg.get("scripts") or {}).keys())[:10],
                "dependencies": list((pkg.get("dependencies") or {}).keys())[:20],
            }
        except Exception:
            pass
    else:
        result["type"] = "unknown"

    return result


def main():
    results = []
    for repo_id in REPOS:
        info = analyze_repo(repo_id)
        results.append(info)
        print(f"  analyzed: {repo_id}", file=sys.stderr)
    json.dump(results, sys.stdout, ensure_ascii=False, indent=2)


if __name__ == "__main__":
    main()
