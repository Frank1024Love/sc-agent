"""深度分析仓库代码，提取实际功能描述（而非仅通过名称推断）。

读取核心源码文件（Controller/Service 类、入口文件、配置等），
提取注解、方法签名、类注释、接口路径，输出对项目功能的准确理解。
"""
import json
import os
import re
import subprocess
import sys

REPOS_ROOT = "/home/momobot/repos"


def _safe_read(path, max_bytes=10000):
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            return f.read(max_bytes)
    except Exception:
        return ""


def _find_files(root, patterns, max_files=20, exclude_dirs=None):
    """Find files matching patterns, limited count."""
    if exclude_dirs is None:
        exclude_dirs = {".git", "node_modules", "vendor", "target", "build", "dist", "__pycache__", ".idea", "test", "tests"}
    found = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in exclude_dirs]
        for fn in filenames:
            for pat in patterns:
                if re.search(pat, fn):
                    found.append(os.path.join(dirpath, fn))
                    break
            if len(found) >= max_files:
                return found
    return found


def _extract_java_class_info(content):
    """Extract class annotations, name, comment, and method signatures from Java source."""
    info = {"annotations": [], "class_name": "", "class_comment": "", "methods": [], "endpoints": []}

    # Class-level Javadoc
    class_doc = re.search(r'/\*\*(.*?)\*/\s*(?:@|public)', content, re.DOTALL)
    if class_doc:
        doc = class_doc.group(1).strip()
        doc = re.sub(r'\s*\*\s*', ' ', doc).strip()
        doc = re.sub(r'@\w+.*', '', doc).strip()
        if len(doc) > 5:
            info["class_comment"] = doc[:200]

    # Class annotations
    class_annos = re.findall(r'@(\w+(?:\([^)]*\))?)\s*(?=(?:@|public\s+(?:class|interface|abstract)))', content)
    info["annotations"] = class_annos[:10]

    # Class name
    class_match = re.search(r'public\s+(?:abstract\s+)?(?:class|interface)\s+(\w+)', content)
    if class_match:
        info["class_name"] = class_match.group(1)

    # RequestMapping at class level
    req_map = re.search(r'@RequestMapping\s*\(\s*"([^"]+)"', content)
    if req_map:
        info["base_path"] = req_map.group(1)

    # Method-level: extract public methods with their annotations
    method_pattern = re.compile(
        r'(@(?:Get|Post|Put|Delete|Patch)Mapping\s*\(\s*"?([^")]*)"?\s*\)|'
        r'@RequestMapping\s*\([^)]*value\s*=\s*"([^"]*)"[^)]*\))\s*'
        r'(?:@\w+\s*(?:\([^)]*\))?\s*)*'
        r'public\s+\S+\s+(\w+)\s*\(',
        re.MULTILINE
    )
    for m in method_pattern.finditer(content):
        path = m.group(2) or m.group(3) or ""
        method_name = m.group(4)
        info["endpoints"].append({"path": path, "method": method_name})

    # All public methods (brief)
    pub_methods = re.findall(r'public\s+\S+\s+(\w+)\s*\(', content)
    info["methods"] = [m for m in pub_methods if m not in ("main", "toString", "hashCode", "equals")][:15]

    return info


def _extract_php_class_info(content):
    """Extract PHP class info: methods, annotations, routes."""
    info = {"class_name": "", "methods": [], "routes": []}

    class_match = re.search(r'class\s+(\w+)', content)
    if class_match:
        info["class_name"] = class_match.group(1)

    # Public methods
    methods = re.findall(r'(?:public\s+)?function\s+(\w+)\s*\(', content)
    info["methods"] = [m for m in methods if not m.startswith("__")][:20]

    # Route annotations or comments
    routes = re.findall(r'@(?:route|api|url)\s*[(\s]+["\']?([^"\')\s]+)', content, re.IGNORECASE)
    info["routes"] = routes[:10]

    return info


def _extract_vue_info(content):
    """Extract Vue component name and key features."""
    info = {"name": "", "components_used": [], "apis_called": []}

    name_match = re.search(r"name:\s*['\"]([^'\"]+)", content)
    if name_match:
        info["name"] = name_match.group(1)

    # API calls
    apis = re.findall(r'(?:axios|fetch|request|api)\s*[\.(]\s*[\'"]([^"\']+)', content)
    info["apis_called"] = list(set(apis))[:10]

    return info


def analyze_java_project(repo_path, repo_id):
    """Deep analysis for Java projects."""
    analysis = {"controllers": [], "services": [], "config_summary": "", "moa_interfaces": []}

    # Find all Controller files
    controllers = _find_files(repo_path, [r'Controller\.java$'], max_files=15)
    for ctrl_path in controllers[:8]:
        content = _safe_read(ctrl_path, 8000)
        info = _extract_java_class_info(content)
        if info["class_name"]:
            analysis["controllers"].append({
                "name": info["class_name"],
                "comment": info["class_comment"],
                "base_path": info.get("base_path", ""),
                "endpoints": info["endpoints"][:8],
                "annotations": info["annotations"][:5],
            })

    # Find Service/ServiceImpl files
    services = _find_files(repo_path, [r'Service(?:Impl)?\.java$'], max_files=15,
                           exclude_dirs={".git", "node_modules", "vendor", "target", "build", "dist", "test", "tests"})
    for svc_path in services[:8]:
        content = _safe_read(svc_path, 5000)
        info = _extract_java_class_info(content)
        if info["class_name"]:
            analysis["services"].append({
                "name": info["class_name"],
                "comment": info["class_comment"],
                "methods": info["methods"][:10],
            })

    # MOA Provider interfaces
    moa_files = _find_files(repo_path, [r'\.java$'], max_files=50)
    for fpath in moa_files:
        content = _safe_read(fpath, 3000)
        if "@MoaProvider" in content or "serviceUri" in content:
            uri_match = re.search(r'serviceUri\s*=\s*"([^"]+)"', content)
            class_match = re.search(r'(?:interface|class)\s+(\w+)', content)
            if uri_match and class_match:
                methods = re.findall(r'(?:public\s+)?\S+\s+(\w+)\s*\(', content)
                analysis["moa_interfaces"].append({
                    "name": class_match.group(1),
                    "service_uri": uri_match.group(1),
                    "methods": [m for m in methods if m not in ("main", "toString")][:10],
                })

    # Application config key points
    for cfg_name in ["application.yml", "application.yaml", "application.properties", "bootstrap.yml"]:
        for root_dir in [repo_path] + [os.path.join(repo_path, d) for d in os.listdir(repo_path) if os.path.isdir(os.path.join(repo_path, d, "src"))]:
            cfg_path = os.path.join(root_dir, "src", "main", "resources", cfg_name)
            if os.path.isfile(cfg_path):
                cfg_content = _safe_read(cfg_path, 3000)
                # Extract app name, server port, key config
                app_name = re.search(r'(?:application|spring\.application)\.name\s*[:=]\s*(.+)', cfg_content)
                port = re.search(r'server\.port\s*[:=]\s*(\d+)', cfg_content)
                analysis["config_summary"] = f"app={app_name.group(1).strip() if app_name else 'N/A'}, port={port.group(1) if port else 'N/A'}"
                break

    return analysis


def analyze_php_project(repo_path, repo_id):
    """Deep analysis for PHP projects."""
    analysis = {"controllers": [], "models": [], "scripts": []}

    # Find controller files
    controllers = _find_files(repo_path, [r'Controller\.php$', r'_Controller\.php$'], max_files=15)
    for ctrl_path in controllers[:10]:
        content = _safe_read(ctrl_path, 5000)
        info = _extract_php_class_info(content)
        if info["class_name"]:
            analysis["controllers"].append({
                "name": info["class_name"],
                "methods": info["methods"][:10],
            })

    # Find important model/service files
    models = _find_files(repo_path, [r'(?:Model|Service|Manager|Handler)\.php$'], max_files=10)
    for m_path in models[:8]:
        content = _safe_read(m_path, 3000)
        info = _extract_php_class_info(content)
        if info["class_name"]:
            analysis["models"].append({
                "name": info["class_name"],
                "methods": info["methods"][:8],
            })

    # Script/task files
    scripts = _find_files(repo_path, [r'\.php$'], max_files=10,
                          exclude_dirs={".git", "vendor", "tests", "config", "view"})
    task_dir = os.path.join(repo_path, "app", "task")
    if os.path.isdir(task_dir):
        for fn in os.listdir(task_dir)[:10]:
            if fn.endswith(".php"):
                analysis["scripts"].append(fn.replace(".php", ""))

    return analysis


def analyze_node_project(repo_path, repo_id):
    """Deep analysis for Node/frontend projects."""
    analysis = {"pages": [], "components": [], "apis": [], "routes": []}

    # Find route definitions
    route_files = _find_files(repo_path, [r'route[rs]?\.(js|ts)$', r'router\.(js|ts)$'], max_files=5)
    for rf in route_files[:3]:
        content = _safe_read(rf, 5000)
        paths = re.findall(r'(?:path|route)\s*:\s*[\'"]([^"\']+)', content)
        analysis["routes"].extend(paths[:20])

    # Find pages/views
    page_files = _find_files(repo_path, [r'\.(vue|tsx|jsx)$'], max_files=30)
    for pf in page_files:
        rel = os.path.relpath(pf, repo_path)
        if "page" in rel.lower() or "view" in rel.lower():
            analysis["pages"].append(rel)

    # API calls in src
    api_files = _find_files(repo_path, [r'api\.(js|ts)$', r'request\.(js|ts)$', r'service\.(js|ts)$'], max_files=5)
    for af in api_files[:3]:
        content = _safe_read(af, 5000)
        endpoints = re.findall(r'[\'"](?:GET|POST|PUT|DELETE)?\s*/?([a-z][a-z0-9/_-]+)[\'"]', content, re.IGNORECASE)
        analysis["apis"].extend(endpoints[:15])

    # package.json scripts for understanding
    pkg_path = os.path.join(repo_path, "package.json")
    if os.path.isfile(pkg_path):
        try:
            pkg = json.loads(_safe_read(pkg_path))
            analysis["scripts"] = list((pkg.get("scripts") or {}).keys())[:10]
            analysis["description"] = pkg.get("description", "")
        except Exception:
            pass

    return analysis


def get_recent_commits(repo_path, days=30):
    """Get recent commit messages to understand active development."""
    result = subprocess.run(
        ["git", "log", f"--since={days} days ago", "--oneline", "--no-merges", "-20"],
        cwd=repo_path, capture_output=True, text=True, timeout=10,
    )
    if result.returncode == 0:
        return result.stdout.strip().split("\n")[:20]
    return []


def main():
    with open(sys.argv[1]) as f:
        repos_meta = json.load(f)

    results = []
    total = len(repos_meta)

    for i, meta in enumerate(repos_meta, 1):
        repo_id = meta["repo_id"]
        repo_path = os.path.join(REPOS_ROOT, repo_id)
        proj_type = meta.get("type", "unknown")

        print(f"[{i}/{total}] Deep analyzing {repo_id}...", file=sys.stderr)

        if not os.path.isdir(repo_path):
            results.append({"repo_id": repo_id, "error": "not_found"})
            continue

        entry = {"repo_id": repo_id, "type": proj_type}

        # Recent commits for context
        entry["recent_commits"] = get_recent_commits(repo_path)

        # Type-specific deep analysis
        if proj_type in ("java-maven", "java-gradle"):
            entry["analysis"] = analyze_java_project(repo_path, repo_id)
        elif proj_type == "php":
            entry["analysis"] = analyze_php_project(repo_path, repo_id)
        elif proj_type == "node":
            entry["analysis"] = analyze_node_project(repo_path, repo_id)
        else:
            entry["analysis"] = {}

        results.append(entry)

    json.dump(results, sys.stdout, ensure_ascii=False, indent=2)
    print(f"\nDone: analyzed {total} repos", file=sys.stderr)


if __name__ == "__main__":
    main()
