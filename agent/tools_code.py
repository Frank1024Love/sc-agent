"""本地代码仓库操作工具 — pull / search / read / blame。"""

import http.client
import json
import os
import re
import shutil
import subprocess
from typing import Optional
from urllib.parse import urlencode, urlsplit

from langchain_core.tools import tool

CONFIG_PATH = os.path.join(os.path.dirname(__file__), "..", "config", "repos.json")
PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))

_config_cache = None
_repo_path_cache: dict[str, str] = {}
_SENSITIVE_REPO_BASENAMES = {
    ".env", ".npmrc", ".pypirc", "credentials.json", "service-account.json",
}
_SENSITIVE_REPO_SUFFIXES = (".pem", ".key", ".p12", ".pfx")
_FEP_TEST_PAGE_DOMAIN = "fproject.immomo.com"
_SAFE_PAGE_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,80}$")
_DEPRECATED_FRONTEND_PAGES = {
    ("first-recharge", "monthFirstRechargeHalfPopup"): {
        "replacement_repo": "fe-fproject/soulchill-beta-projects/first-charge-guidance",
        "replacement_page": "firstDraw",
        "message": (
            "该页面依赖的 getGeneralMonthFirstRechargeGiftPack 接口已下线；"
            "请改用 first-charge-guidance/firstDraw。"
        ),
    },
}


def _load_config() -> dict:
    global _config_cache
    if _config_cache is None:
        with open(CONFIG_PATH, "r") as f:
            _config_cache = json.load(f)
    return _config_cache


def _self_repo_names(config: dict) -> set[str]:
    names = {str(config.get("self_repo_id", "")).strip().strip("/")}
    names.update(
        str(value).strip().strip("/")
        for value in config.get("self_repo_aliases", [])
        if value
    )
    names.discard("")
    return names


def _is_self_repo(repo_name: str, config: dict) -> bool:
    normalized = str(repo_name or "").strip().removesuffix(".git").strip("/")
    return normalized in _self_repo_names(config)


def _is_sensitive_repo_path(file_path: str) -> bool:
    basename = os.path.basename(str(file_path or "")).lower()
    return (
        basename in _SENSITIVE_REPO_BASENAMES
        or basename.startswith(".env")
        or basename.endswith(_SENSITIVE_REPO_SUFFIXES)
    )


def _resolve_repo_file(repo_path: str, file_path: str) -> str:
    root = os.path.realpath(repo_path)
    relative = str(file_path or "")
    while relative.startswith("./"):
        relative = relative[2:]
    candidate = os.path.realpath(os.path.join(root, relative))
    try:
        return candidate if os.path.commonpath([root, candidate]) == root else ""
    except ValueError:
        return ""


def _get_repo_path(repo_name: str) -> str:
    """获取仓库本地路径。路径格式: {repos_root}/{git_group}/{repo_name}。
    如果 repo_name 包含 '/'（如 'live/soulchill/sc-admin-moa'），直接拼接。
    否则在 repos_root 下递归查找同名目录（带缓存）。
    """
    if repo_name in _repo_path_cache:
        return _repo_path_cache[repo_name]

    config = _load_config()
    if _is_self_repo(repo_name, config) and os.path.exists(
        os.path.join(PROJECT_ROOT, ".git")
    ):
        _repo_path_cache[repo_name] = PROJECT_ROOT
        return PROJECT_ROOT
    repos_root = os.getenv("REPOS_ROOT", config.get("repos_root", "/home/momobot/repos"))

    if "/" in repo_name:
        path = os.path.join(repos_root, repo_name)
        _repo_path_cache[repo_name] = path
        return path

    for root, dirs, _ in os.walk(repos_root):
        dirs[:] = [d for d in dirs if d != ".git"]
        if repo_name in dirs:
            candidate = os.path.join(root, repo_name)
            if os.path.isdir(os.path.join(candidate, ".git")):
                _repo_path_cache[repo_name] = candidate
                return candidate

    fallback = os.path.join(repos_root, "live/soulchill", repo_name)
    _repo_path_cache[repo_name] = fallback
    return fallback


def _get_branch(repo_name: str, env: str) -> list:
    """返回候选分支（按优先级排序）。

    override 值支持 "a|b" 回退语法：优先 a，仓库无 a 分支时回退 b
    （前端层仓库配置为 dev|master）。
    """
    if env == "online":
        return ["master"]
    config = _load_config()
    overrides = config.get("branch_overrides", {})
    bare_name = repo_name.split("/")[-1] if "/" in repo_name else repo_name
    value = str(overrides.get(bare_name, config.get("default_test_branch", "dev")))
    candidates = [b.strip() for b in value.split("|") if b.strip()]
    return candidates or [config.get("default_test_branch", "dev")]


def _resolve_existing_branch(repo_path: str, candidates: list) -> str:
    """返回第一个真实存在的候选分支（本地分支或 origin 远端跟踪分支）。

    全部不存在时返回首个候选，交由后续 checkout 报错。
    """
    for candidate in candidates:
        for ref in (f"refs/heads/{candidate}", f"refs/remotes/origin/{candidate}"):
            ok, _ = _run_git(
                repo_path, ["show-ref", "--verify", "--quiet", ref], timeout=5,
            )
            if ok:
                return candidate
    return candidates[0]


def _get_gitlab_url(repo_name: str) -> str:
    config = _load_config()
    gitlab_base = config.get("gitlab_base", "https://git.wemomo.com")
    if "/" in repo_name:
        return f"{gitlab_base}/{repo_name}.git"
    return f"{gitlab_base}/live/soulchill/{repo_name}.git"


def _repo_key(repo_name: str, repo_path: str) -> str:
    config = _load_config()
    repos_root = os.path.realpath(
        os.getenv("REPOS_ROOT", config.get("repos_root", "/home/momobot/repos"))
    )
    resolved = os.path.realpath(repo_path)
    try:
        if os.path.commonpath([repos_root, resolved]) == repos_root:
            return os.path.relpath(resolved, repos_root).replace(os.sep, "/")
    except ValueError:
        pass
    return str(repo_name or "").strip().strip("/")


def _frontend_source_path(repo_path: str, page_name: str) -> str:
    candidates = (
        f"src/pages/{page_name}/view/Home.vue",
        f"src/pages/{page_name}/index.vue",
        f"src/pages/{page_name}/App.vue",
        f"src/pages/{page_name}/main.ts",
        f"src/pages/{page_name}/main.js",
    )
    for candidate in candidates:
        if os.path.isfile(_resolve_repo_file(repo_path, candidate)):
            return candidate
    return ""


def _preview_availability(url: str) -> Optional[bool]:
    """Check a derived FEP URL without following redirects or contacting other hosts."""
    parsed = urlsplit(url)
    if parsed.scheme != "https" or parsed.hostname != _FEP_TEST_PAGE_DOMAIN:
        return False
    connection = http.client.HTTPSConnection(parsed.hostname, timeout=1.5)
    try:
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"
        headers = {"User-Agent": "TeamLens-SCAgent/1.0 SoulChillKit"}
        preview_session = os.getenv("FEP_PREVIEW_WEB_SESSION", "").strip()
        if preview_session:
            headers["Cookie"] = f"web_session={preview_session}"
        connection.request("HEAD", path, headers=headers)
        response = connection.getresponse()
        response.read()
        return 200 <= response.status < 400
    except (OSError, http.client.HTTPException):
        return None
    finally:
        connection.close()


def _run_git(cwd: str, args: list, timeout: int = 30) -> tuple:
    """执行 git 命令，返回 (success, output)。"""
    try:
        result = subprocess.run(
            ["git"] + args,
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        output = (result.stdout + result.stderr).strip()
        return result.returncode == 0, output
    except subprocess.TimeoutExpired:
        return False, "git 命令超时"
    except Exception as e:
        return False, str(e)


@tool
def list_repos(keyword: str) -> str:
    """按关键词搜索服务器上已 clone 的代码仓库。必须提供关键词。

    Args:
        keyword: 搜索关键词（如 'share', 'user', 'room', 'activity'）。不支持空搜索。
    """
    if not keyword or not keyword.strip():
        return "请提供搜索关键词。例如：list_repos(keyword='share')"

    config = _load_config()
    repos_root = os.getenv("REPOS_ROOT", config.get("repos_root", "/home/momobot/repos"))

    repos = []
    root_exists = os.path.isdir(repos_root)
    if root_exists:
        for root, dirs, _ in os.walk(repos_root):
            dirs[:] = [d for d in dirs if d != ".git" and not d.startswith(".")]
            if ".git" in os.listdir(root) if os.path.isdir(root) else []:
                rel = os.path.relpath(root, repos_root)
                repos.append(rel)
                dirs.clear()

    config_self_names = _self_repo_names(config)
    if any(keyword.lower() in name.lower() for name in config_self_names):
        repos.append(str(config.get("self_repo_id", "sc-agent")))

    repos = list(dict.fromkeys(
        r for r in repos if keyword.lower() in r.lower()
    ))

    if not repos:
        if not root_exists:
            return f"仓库根目录不存在: {repos_root}"
        return f"未找到匹配 '{keyword}' 的仓库。尝试更短的关键词或直接用 code_search 搜索代码。"

    repos.sort()
    return "\n".join(f"{r.split('/')[-1]} ({r})" for r in repos[:20])


@tool
def repo_pull(repo_name: str, env: str = "test", update: bool = False) -> str:
    """确认仓库状态；默认快速模式不联网，update=true 时拉取远端最新代码。

    Args:
        repo_name: 仓库名（如 'sc-admin-moa', 'fproject-api'）
        env: 环境类型 - 'online' 切 master 分支，'test' 切对应测试分支。
             配置了回退分支的仓库（如前端 dev|master）会自动选择实际存在的最高优先级分支。
        update: 是否执行 fetch/checkout/reset 更新到远端分支。默认 False，避免每次分析都等待网络和强制 reset。
    """
    config = _load_config()
    self_repo = _is_self_repo(repo_name, config)
    repo_path = _get_repo_path(repo_name)
    candidates = _get_branch(repo_name, env)

    if not os.path.exists(os.path.join(repo_path, ".git")):
        repos_root = os.getenv("REPOS_ROOT", config.get("repos_root", "/home/momobot/repos"))
        for root, dirs, _ in os.walk(repos_root):
            dirs[:] = [d for d in dirs if d != ".git" and not d.startswith(".")]
            bare = repo_name.split("/")[-1] if "/" in repo_name else repo_name
            if bare in dirs:
                candidate = os.path.join(root, bare)
                if os.path.isdir(os.path.join(candidate, ".git")):
                    repo_path = candidate
                    break
        else:
            return (
                f"仓库 '{repo_name}' 在本地不存在。"
                f"请调用 list_repos(keyword='{repo_name.split('/')[-1]}') 查找正确名称，"
                f"或确认该仓库已 clone 到 {repos_root} 下。"
            )

    if not update:
        ok_branch, current_branch = _run_git(repo_path, ["rev-parse", "--abbrev-ref", "HEAD"], timeout=5)
        current_branch = current_branch.strip() if ok_branch else ""
        switched = ""
        if self_repo:
            branch = current_branch or candidates[0]
            switched = f"\n当前运行仓库为只读映射，保持分支 {current_branch or 'unknown'}。"
        else:
            branch = _resolve_existing_branch(repo_path, candidates)
            if current_branch and current_branch != branch:
                ok_checkout, checkout_out = _run_git(repo_path, ["checkout", branch], timeout=10)
                if ok_checkout:
                    switched = f"\n已切换到本地分支 {branch}。"
                else:
                    switched = f"\n未切换分支（目标 {branch}）: {checkout_out}"

        ok_hash, hash_out = _run_git(repo_path, ["rev-parse", "--short", "HEAD"], timeout=5)
        ok_log, log_out = _run_git(repo_path, ["log", "--oneline", "-3"], timeout=5)
        ok_status, status_out = _run_git(repo_path, ["status", "--short"], timeout=5)
        dirty_hint = "工作区干净" if ok_status and not status_out else f"工作区有改动:\n{status_out}"
        displayed_branch = current_branch or branch
        refresh_hint = (
            "当前运行仓库只提供只读分析，禁止 fetch、切分支或 reset。"
            if self_repo
            else "快速模式：未执行 fetch/reset；如需远端最新代码，请调用 repo_pull(update=true)。"
        )
        return (
            f"已确认 {repo_name} 本地仓库 @ {displayed_branch} (commit: {hash_out if ok_hash else 'unknown'})"
            f"{switched}\n{refresh_hint}"
            f"\n最近提交:\n{log_out if ok_log else '(读取失败)'}"
            f"\n{dirty_hint}"
        )

    if self_repo:
        return "拒绝刷新当前运行仓库：该映射仅供只读代码分析，禁止 fetch、切分支或 reset。"

    ok_status, status_out = _run_git(repo_path, ["status", "--short"], timeout=5)
    if not ok_status or status_out.strip():
        return (
            f"拒绝刷新 {repo_name}：分析缓存工作区存在未提交改动，"
            "为避免覆盖数据，请先由维护者处理。"
        )

    _run_git(repo_path, ["remote", "set-branches", "origin", "*"])
    _run_git(repo_path, ["fetch", "--prune"], timeout=60)

    # fetch 后 origin 引用已更新，此时解析回退分支才准确
    branch = _resolve_existing_branch(repo_path, candidates)
    ok, _ = _run_git(repo_path, ["checkout", branch])
    if not ok:
        ok, out = _run_git(repo_path, ["checkout", "-b", branch, f"origin/{branch}"])
        if not ok:
            return f"切换分支失败 ({branch}): {out}"

    ok, output = _run_git(repo_path, ["reset", "--hard", f"origin/{branch}"])
    if not ok:
        _run_git(repo_path, ["pull", "origin", branch], timeout=30)

    ok, hash_out = _run_git(repo_path, ["rev-parse", "--short", "HEAD"])
    ok2, log_out = _run_git(repo_path, ["log", "--oneline", "-3"])
    return f"已更新 {repo_name} @ {branch} (commit: {hash_out})\n最近提交:\n{log_out}"


@tool
def code_search(repo_name: str, keyword: str, file_pattern: str = "") -> str:
    """在本地仓库中搜索代码（grep）。适合搜索错误消息、日志文本、配置值等字符串。
    搜索函数/类定义请优先使用 cg_search 或 deep_code_analyze。

    Args:
        repo_name: 仓库名（如 'sc-admin-moa'）
        keyword: 搜索关键词（函数名、类名、错误信息等）
        file_pattern: 文件过滤模式（如 '*.java', '*.php'），留空搜全部代码文件
    """
    from agent.output_utils import format_grep_results

    if file_pattern and _is_sensitive_repo_path(file_pattern):
        return f"拒绝搜索敏感文件类型: {file_pattern}"

    repo_path = _get_repo_path(repo_name)
    if not os.path.isdir(repo_path):
        return f"仓库 {repo_name} 尚未克隆，请先调用 repo_pull"

    rg = shutil.which("rg")
    if rg:
        cmd = [
            rg, "-n", "--hidden",
            "--glob", "!.git", "--glob", "!node_modules",
            "--glob", "!vendor", "--glob", "!target",
            "--glob", "!.env", "--glob", "!.env.*",
            "--glob", "!*.pem", "--glob", "!*.key",
            "--glob", "!*.p12", "--glob", "!*.pfx",
            "--glob", "!.npmrc", "--glob", "!.pypirc",
            "--glob", "!credentials.json", "--glob", "!service-account.json",
        ]
        if file_pattern:
            cmd.extend(["--glob", file_pattern])
        cmd.extend([keyword, "."])
    else:
        cmd = ["grep", "-rn", "--include", file_pattern or "*", keyword, "."]
        if not file_pattern:
            cmd = ["grep", "-rn", "--exclude-dir=.git", "--exclude-dir=node_modules",
                   "--exclude-dir=vendor", "--exclude-dir=target",
                   "--exclude=.env", "--exclude=.env.*", "--exclude=*.pem",
                   "--exclude=*.key", "--exclude=*.p12", "--exclude=*.pfx",
                   "--exclude=.npmrc", "--exclude=.pypirc",
                   "--exclude=credentials.json", "--exclude=service-account.json",
                   keyword, "."]

    try:
        timeout_s = int(os.getenv("CODE_SEARCH_TIMEOUT_S", "10"))
        result = subprocess.run(
            cmd, cwd=repo_path, capture_output=True, text=True, timeout=timeout_s
        )
        output = result.stdout.strip()
        if not output:
            return f"未在 {repo_name} 中找到 '{keyword}'"
        return format_grep_results(output, repo_name, keyword)
    except subprocess.TimeoutExpired:
        return f"搜索超时（{os.getenv('CODE_SEARCH_TIMEOUT_S', '10')}秒限制）"
    except Exception as e:
        return f"搜索失败: {e}"


@tool
def code_read(repo_name: str, file_path: str, line_start: int = 0, line_end: int = 0) -> str:
    """读取本地仓库中的文件内容。

    Args:
        repo_name: 仓库名（如 'sc-admin-moa'）
        file_path: 仓库内的相对文件路径（如 'src/main/java/.../Service.java'）
        line_start: 起始行号（1-based，0 表示从头开始）
        line_end: 结束行号（0 表示到文件末尾）
    """
    if _is_sensitive_repo_path(file_path):
        return f"拒绝读取敏感文件: {file_path}"

    repo_path = _get_repo_path(repo_name)
    full_path = _resolve_repo_file(repo_path, file_path)
    if not full_path:
        return f"拒绝读取仓库外路径: {file_path}"

    if not os.path.isfile(full_path):
        return f"文件不存在: {repo_name}/{file_path}"

    try:
        with open(full_path, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()

        total = len(lines)
        start = max(0, line_start - 1) if line_start > 0 else 0
        end = min(total, line_end) if line_end > 0 else total

        selected = lines[start:end]
        content = ""
        for i, line in enumerate(selected, start=start + 1):
            content += f"{i:4d} | {line}"

        header = f"文件: {repo_name}/{file_path} (行 {start+1}-{end}/{total})\n"
        return header + content
    except Exception as e:
        return f"读取失败: {e}"


@tool
def inspect_frontend_page(repo_name: str, page: str = "index") -> str:
    """读取前端仓库的页面入口和受信 FEP 预览地址，生成页面预览所需元数据。

    当用户询问某个前端页面、活动页、页面入口或“页面长什么样”时，在定位仓库后调用。
    该工具只读取本地仓库，不构建项目，也不接受任意 URL。

    Args:
        repo_name: 已 clone 的前端仓库名或完整仓库路径。
        page: 页面入口名，默认 index。
    """
    page_name = str(page or "index").strip()
    if not _SAFE_PAGE_NAME_RE.fullmatch(page_name):
        return json.dumps({"ok": False, "error": "invalid page name"})

    repo_path = _get_repo_path(repo_name)
    if not os.path.isdir(repo_path):
        return json.dumps({"ok": False, "error": f"repository not found: {repo_name}"})

    deprecated = _DEPRECATED_FRONTEND_PAGES.get((os.path.basename(repo_path), page_name))
    if deprecated:
        return json.dumps({
            "ok": False,
            "reason": "deprecated_page",
            "repo": _repo_key(repo_name, repo_path),
            "page": page_name,
            **deprecated,
        }, ensure_ascii=False)

    source_path = _frontend_source_path(repo_path, page_name)
    if not source_path:
        return json.dumps({
            "ok": False,
            "error": f"page entry not found: {page_name}",
        })

    bid = ""
    config_path = _resolve_repo_file(repo_path, "config.json")
    if config_path and os.path.isfile(config_path):
        try:
            with open(config_path, "r", encoding="utf-8", errors="replace") as stream:
                raw_bid = json.load(stream).get("bid")
            if isinstance(raw_bid, (str, int)) and str(raw_bid).isdigit():
                bid = str(raw_bid)
        except (OSError, ValueError, AttributeError):
            bid = ""

    key = _repo_key(repo_name, repo_path)
    relative_url = f"/fep/momo/{key}/{page_name}.html"
    query = urlencode({"_bid": bid}) if bid else ""
    url = f"https://{_FEP_TEST_PAGE_DOMAIN}{relative_url}"
    if query:
        url = f"{url}?{query}"
    environments = [{
        "environment": "stage",
        "url": url,
        "available": _preview_availability(url),
    }]

    package_name = os.path.basename(repo_path)
    package_path = _resolve_repo_file(repo_path, "package.json")
    if package_path and os.path.isfile(package_path):
        try:
            with open(package_path, "r", encoding="utf-8", errors="replace") as stream:
                package_name = str(json.load(stream).get("name") or package_name)[:120]
        except (OSError, ValueError, AttributeError):
            pass

    return json.dumps({
        "ok": True,
        "title": f"{package_name} · {page_name}",
        "repo": key,
        "framework": "Vue" if source_path.endswith(".vue") else "Web",
        "device": "mobile",
        "page": page_name,
        "source_path": source_path,
        "environments": environments,
    }, ensure_ascii=False)


@tool
def code_blame(repo_name: str, file_path: str, line_start: int, line_end: int) -> str:
    """获取代码的 git blame 信息，定位谁在何时引入了代码。

    Args:
        repo_name: 仓库名
        file_path: 文件路径（仓库内相对路径）
        line_start: 起始行号
        line_end: 结束行号
    """
    if _is_sensitive_repo_path(file_path):
        return f"拒绝读取敏感文件: {file_path}"

    repo_path = _get_repo_path(repo_name)
    if not os.path.isdir(repo_path):
        return f"仓库 {repo_name} 尚未克隆，请先调用 repo_pull"
    full_path = _resolve_repo_file(repo_path, file_path)
    if not full_path:
        return f"拒绝读取仓库外路径: {file_path}"
    relative_path = os.path.relpath(full_path, repo_path)

    ok, output = _run_git(
        repo_path,
        ["blame", "-L", f"{line_start},{line_end}", "--date=short", relative_path],
        timeout=15,
    )
    if not ok:
        return f"blame 失败: {output}"

    return output


inspect_frontend_page.metadata = {"side_effect": "none"}


CODE_TOOLS = [
    list_repos,
    repo_pull,
    inspect_frontend_page,
    code_search,
    code_read,
    code_blame,
]
