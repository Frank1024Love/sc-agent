"""提取每个仓库的业务上下文（中文注释/Javadoc/枚举/方法体前几行/配置注释）。

目标：提取足够多的「业务语义信息」以便生成有意义的 README。
"""
import json
import os
import re
import subprocess
import sys

REPOS_ROOT = "/home/momobot/repos"


def _safe_read(path, max_bytes=15000):
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            return f.read(max_bytes)
    except Exception:
        return ""


def _find_files(root, patterns, max_files=30, exclude_dirs=None):
    if exclude_dirs is None:
        exclude_dirs = {".git", "node_modules", "vendor", "target", "build", "dist", "__pycache__", ".idea"}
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


def _extract_javadocs(content):
    """Extract all Javadoc comments with associated class/method names."""
    docs = []
    # Match Javadoc followed by class/method declaration
    pattern = re.compile(r'/\*\*(.*?)\*/\s*(?:@\w+[^\n]*\n\s*)*(?:public\s+)?(?:(?:abstract|static|final|default)\s+)*(?:class|interface|enum|\w+)\s+(\w+)', re.DOTALL)
    for m in pattern.finditer(content):
        doc_raw = m.group(1)
        name = m.group(2)
        # Clean doc
        doc = re.sub(r'\s*\*\s*', ' ', doc_raw).strip()
        doc = re.sub(r'@\w+\s+\S+', '', doc).strip()
        doc = re.sub(r'\s+', ' ', doc)
        if len(doc) > 5 and doc != name:
            docs.append({"name": name, "doc": doc[:300]})
    return docs


def _extract_chinese_comments(content, max_comments=20):
    """Extract lines with Chinese comments that reveal business intent."""
    comments = []
    for line in content.split("\n"):
        # Single-line comments with Chinese
        m = re.search(r'(?://|#)\s*(.{2,80})', line)
        if m:
            text = m.group(1).strip()
            if re.search(r'[\u4e00-\u9fff]', text) and len(text) > 4:
                comments.append(text)
        # Block comment Chinese lines
        m = re.search(r'\*\s+(.{2,80})', line)
        if m:
            text = m.group(1).strip()
            if re.search(r'[\u4e00-\u9fff]', text) and not text.startswith("@") and len(text) > 4:
                comments.append(text)
        if len(comments) >= max_comments:
            break
    return comments


def _extract_enums(content):
    """Extract enum definitions and their values (reveal business types)."""
    enums = []
    enum_pattern = re.compile(r'(?:public\s+)?enum\s+(\w+)\s*\{([^}]{5,500})\}', re.DOTALL)
    for m in enum_pattern.finditer(content):
        name = m.group(1)
        body = m.group(2).strip()
        values = re.findall(r'(\w+)\s*[,(]', body)[:15]
        if values:
            enums.append({"name": name, "values": values})
    return enums


def _extract_api_routes(content):
    """Extract REST API routes with their comments/descriptions."""
    routes = []
    lines = content.split("\n")
    for i, line in enumerate(lines):
        # Find mapping annotations
        m = re.search(r'@(?:Get|Post|Put|Delete|Patch|Request)Mapping\s*\(\s*(?:value\s*=\s*)?["\']?([^"\')\s,]+)', line)
        if m:
            path = m.group(1)
            # Look for comment above
            comment = ""
            for j in range(max(0, i-3), i):
                cm = re.search(r'(?://|/\*\*?\s*|\*\s*)(.{3,100})', lines[j])
                if cm:
                    text = cm.group(1).strip()
                    if re.search(r'[\u4e00-\u9fff]', text) or len(text) > 10:
                        comment = text
                        break
            # Find method name on next few lines
            method_name = ""
            for j in range(i, min(len(lines), i+4)):
                mm = re.search(r'(?:public|private)\s+\S+\s+(\w+)\s*\(', lines[j])
                if mm:
                    method_name = mm.group(1)
                    break
            routes.append({"path": path, "method": method_name, "comment": comment})
    return routes[:20]


def _extract_moa_services(content):
    """Extract MOA service definitions with method signatures and docs."""
    services = []
    # Find serviceUri
    uri_match = re.search(r'serviceUri\s*=\s*"([^"]+)"', content)
    if not uri_match:
        return []
    service_uri = uri_match.group(1)
    class_match = re.search(r'(?:interface|class)\s+(\w+)', content)
    class_name = class_match.group(1) if class_match else "Unknown"

    # Extract method signatures with docs
    methods = []
    javadocs = _extract_javadocs(content)
    method_pattern = re.compile(r'(?:public\s+)?(\S+)\s+(\w+)\s*\(([^)]*)\)', re.MULTILINE)
    for mm in method_pattern.finditer(content):
        ret_type = mm.group(1)
        m_name = mm.group(2)
        params = mm.group(3).strip()
        if m_name in ("main", "toString", "hashCode", "equals") or ret_type in ("class", "interface", "enum", "public"):
            continue
        doc = ""
        for jd in javadocs:
            if jd["name"] == m_name:
                doc = jd["doc"]
                break
        methods.append({"name": m_name, "return_type": ret_type, "params_brief": params[:100], "doc": doc})

    services.append({
        "class_name": class_name,
        "service_uri": service_uri,
        "methods": methods[:15]
    })
    return services


def _extract_controller_full(content):
    """Extract controller info with routes, method docs, and business logic hints."""
    info = {"class_name": "", "class_doc": "", "base_path": "", "routes": []}

    # Class name and doc
    class_doc = re.search(r'/\*\*(.*?)\*/\s*(?:@\w+[^\n]*\n\s*)*(?:public\s+)?class\s+(\w+)', content, re.DOTALL)
    if class_doc:
        doc = re.sub(r'\s*\*\s*', ' ', class_doc.group(1)).strip()
        doc = re.sub(r'@\w+.*', '', doc).strip()
        info["class_name"] = class_doc.group(2)
        info["class_doc"] = doc[:200]
    else:
        cm = re.search(r'(?:public\s+)?class\s+(\w+)', content)
        if cm:
            info["class_name"] = cm.group(1)

    # Base path
    bp = re.search(r'@RequestMapping\s*\(\s*(?:value\s*=\s*)?["\']([^"\']+)', content)
    if bp:
        info["base_path"] = bp.group(1)

    # Routes with docs
    info["routes"] = _extract_api_routes(content)
    return info


def analyze_java_deep(repo_path):
    """Deep business context extraction for Java project."""
    context = {
        "controllers": [],
        "moa_services": [],
        "business_comments": [],
        "enums": [],
        "javadocs": [],
    }

    # Controllers with full route info
    ctrl_files = _find_files(repo_path, [r'Controller\.java$'], max_files=15)
    for cf in ctrl_files[:10]:
        content = _safe_read(cf, 12000)
        info = _extract_controller_full(content)
        if info["class_name"]:
            context["controllers"].append(info)

    # MOA/RPC service interfaces
    all_java = _find_files(repo_path, [r'\.java$'], max_files=100)
    for jf in all_java:
        content = _safe_read(jf, 8000)
        if "@MoaProvider" in content or ("serviceUri" in content and "interface" in content):
            moa_svcs = _extract_moa_services(content)
            context["moa_services"].extend(moa_svcs)

    # Enums (reveal business types)
    for jf in all_java[:50]:
        content = _safe_read(jf, 5000)
        if "enum " in content:
            enums = _extract_enums(content)
            context["enums"].extend(enums)
    context["enums"] = context["enums"][:10]

    # Chinese comments from key files (services, controllers)
    svc_files = _find_files(repo_path, [r'Service(?:Impl)?\.java$', r'Controller\.java$', r'Handler\.java$'], max_files=20)
    all_comments = []
    for sf in svc_files[:12]:
        content = _safe_read(sf, 10000)
        comments = _extract_chinese_comments(content)
        all_comments.extend(comments)
    # Deduplicate and limit
    seen = set()
    unique_comments = []
    for c in all_comments:
        if c not in seen:
            seen.add(c)
            unique_comments.append(c)
    context["business_comments"] = unique_comments[:30]

    # Javadocs from interfaces/services
    interface_files = _find_files(repo_path, [r'(?:Service|Api|Interface|Facade)\.java$'], max_files=10)
    for inf in interface_files[:8]:
        content = _safe_read(inf, 10000)
        docs = _extract_javadocs(content)
        context["javadocs"].extend(docs)
    context["javadocs"] = context["javadocs"][:20]

    return context


def analyze_php_deep(repo_path):
    """Deep business context extraction for PHP project."""
    context = {"controllers": [], "business_comments": [], "routes": []}

    # Find controller files and extract methods with comments
    ctrl_files = _find_files(repo_path, [r'Controller\.php$', r'_Controller\.php$'], max_files=15)
    for cf in ctrl_files[:10]:
        content = _safe_read(cf, 10000)
        class_match = re.search(r'class\s+(\w+)', content)
        class_name = class_match.group(1) if class_match else ""
        methods = re.findall(r'(?:public\s+)?function\s+(\w+)\s*\(', content)
        comments = _extract_chinese_comments(content, 10)
        context["controllers"].append({
            "name": class_name,
            "methods": [m for m in methods if not m.startswith("__")][:15],
            "comments": comments,
        })

    # Chinese comments from models/services
    svc_files = _find_files(repo_path, [r'(?:Model|Service|Manager|Task)\.php$'], max_files=15)
    for sf in svc_files[:10]:
        content = _safe_read(sf, 8000)
        comments = _extract_chinese_comments(content, 10)
        context["business_comments"].extend(comments)
    context["business_comments"] = list(set(context["business_comments"]))[:25]

    return context


def analyze_node_deep(repo_path):
    """Deep business context extraction for Node/frontend project."""
    context = {"pages": [], "routes": [], "api_endpoints": [], "description": ""}

    pkg_path = os.path.join(repo_path, "package.json")
    if os.path.isfile(pkg_path):
        try:
            pkg = json.loads(_safe_read(pkg_path))
            context["description"] = pkg.get("description", "")
        except Exception:
            pass

    # Route config (often has Chinese labels/titles)
    route_files = _find_files(repo_path, [r'route[rs]?\.(js|ts|tsx)$', r'router\.(js|ts)$', r'menu\.(js|ts)$'], max_files=5)
    for rf in route_files[:3]:
        content = _safe_read(rf, 8000)
        # Extract route with title/label (Chinese)
        routes = re.findall(r'(?:path|route)\s*:\s*[\'"]([^"\']+)[\'"].*?(?:title|name|label|meta)\s*:\s*[\'"]([^"\']*)', content, re.DOTALL)
        for path, title in routes[:20]:
            context["routes"].append({"path": path, "title": title})
        if not routes:
            paths = re.findall(r'(?:path|route)\s*:\s*[\'"]([^"\']+)', content)
            for p in paths[:15]:
                context["routes"].append({"path": p, "title": ""})

    # Page directories
    for page_dir in ["src/pages", "src/views", "pages", "views"]:
        full_dir = os.path.join(repo_path, page_dir)
        if os.path.isdir(full_dir):
            for item in sorted(os.listdir(full_dir))[:20]:
                if not item.startswith("."):
                    context["pages"].append(item)
            break

    return context


def get_commits_detail(repo_path, days=30):
    """Get recent commits with more detail."""
    result = subprocess.run(
        ["git", "log", f"--since={days} days ago", "--format=%s", "--no-merges", "-30"],
        cwd=repo_path, capture_output=True, text=True, timeout=10,
    )
    if result.returncode == 0:
        msgs = result.stdout.strip().split("\n")
        return [m for m in msgs if m.strip()][:30]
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

        print(f"[{i}/{total}] Extracting business context: {repo_id}...", file=sys.stderr)

        if not os.path.isdir(repo_path):
            results.append({"repo_id": repo_id, "error": "not_found"})
            continue

        entry = {"repo_id": repo_id, "type": proj_type}
        entry["commits"] = get_commits_detail(repo_path)

        if proj_type in ("java-maven", "java-gradle"):
            entry["context"] = analyze_java_deep(repo_path)
        elif proj_type == "php":
            entry["context"] = analyze_php_deep(repo_path)
        elif proj_type == "node":
            entry["context"] = analyze_node_deep(repo_path)
        else:
            entry["context"] = {}

        results.append(entry)

    json.dump(results, sys.stdout, ensure_ascii=False, indent=2)
    print(f"\nDone: {total} repos", file=sys.stderr)


if __name__ == "__main__":
    main()
