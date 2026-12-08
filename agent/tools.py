import asyncio
import os
import subprocess

import httpx
from langchain_core.tools import tool


@tool
def web_search(query: str) -> str:
    """搜索互联网获取最新信息。注意：当前服务器可能无法访问外网，优先使用 recall_memory 或本地工具。"""
    try:
        resp = httpx.get(
            "https://api.duckduckgo.com/",
            params={"q": query, "format": "json", "no_html": 1},
            timeout=10,
        )
        data = resp.json()
        if data.get("AbstractText"):
            return data["AbstractText"]
        if data.get("RelatedTopics"):
            results = []
            for topic in data["RelatedTopics"][:3]:
                if isinstance(topic, dict) and "Text" in topic:
                    results.append(topic["Text"])
            if results:
                return "\n".join(results)
        return f"未找到关于 '{query}' 的直接结果，请尝试更具体的关键词。"
    except Exception:
        return "外网搜索不可用（服务器无公网访问）。请使用 recall_memory 检索知识库，或使用 code_search 搜索本地代码。"


@tool
def calculator(expression: str) -> str:
    """计算数学表达式。支持基本运算、幂运算等。示例: '2 ** 10', '(3 + 5) * 2'"""
    import ast
    import operator

    allowed_ops = {
        ast.Add: operator.add,
        ast.Sub: operator.sub,
        ast.Mult: operator.mul,
        ast.Div: operator.truediv,
        ast.FloorDiv: operator.floordiv,
        ast.Mod: operator.mod,
        ast.Pow: operator.pow,
        ast.USub: operator.neg,
        ast.UAdd: operator.pos,
    }

    def _safe_eval(node):
        if isinstance(node, ast.Expression):
            return _safe_eval(node.body)
        elif isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
            return node.value
        elif isinstance(node, ast.BinOp) and type(node.op) in allowed_ops:
            left = _safe_eval(node.left)
            right = _safe_eval(node.right)
            if isinstance(node.op, ast.Pow) and right > 1000:
                raise ValueError("指数过大")
            return allowed_ops[type(node.op)](left, right)
        elif isinstance(node, ast.UnaryOp) and type(node.op) in allowed_ops:
            return allowed_ops[type(node.op)](_safe_eval(node.operand))
        else:
            raise ValueError(f"不支持的表达式: {ast.dump(node)}")

    try:
        tree = ast.parse(expression, mode="eval")
        result = _safe_eval(tree)
        return str(result)
    except (ValueError, SyntaxError, TypeError, ZeroDivisionError) as e:
        return f"计算错误: {e}"


@tool
def http_request(url: str, method: str = "GET", body: str = "") -> str:
    """发起 HTTP 请求。用于调用 API、获取网页内容等。

    Args:
        url: 完整的 URL（必须以 http:// 或 https:// 开头）
        method: HTTP 方法，支持 GET/POST/PUT/DELETE
        body: POST/PUT 时的请求体（JSON 字符串）
    """
    if not url.startswith(("http://", "https://")):
        return "错误：URL 必须以 http:// 或 https:// 开头"

    headers = {"User-Agent": "SC-Agent/1.0"}
    if body:
        headers["Content-Type"] = "application/json"

    try:
        with httpx.Client(timeout=15, follow_redirects=True) as client:
            resp = client.request(method.upper(), url, content=body if body else None, headers=headers)
            content = resp.text
            return f"HTTP {resp.status_code}\n\n{content}"
    except httpx.TimeoutException:
        return f"请求超时: {url}"
    except Exception as e:
        return f"请求失败: {e}"


@tool
def run_shell(command: str) -> str:
    """在服务器上执行 Shell 命令。用于查看系统状态、文件内容、进程信息等。

    安全限制由 ToolGuard 统一处理（正则级命令黑名单）。
    超时限制：最多执行 10 秒。

    Args:
        command: 要执行的 shell 命令
    """
    try:
        result = subprocess.run(
            command,
            shell=True,
            capture_output=True,
            text=True,
            timeout=10,
            cwd=os.getenv("DATA_DIR", "/tmp"),
        )
        output = result.stdout + result.stderr
        return f"Exit code: {result.returncode}\n{output}" if output else f"Exit code: {result.returncode} (无输出)"
    except subprocess.TimeoutExpired:
        return "命令执行超时（10秒限制）"
    except Exception as e:
        return f"执行失败: {e}"


@tool
def read_file(path: str) -> str:
    """读取服务器上的文件内容。支持文本文件（代码、配置、日志等）。
    路径限制由 ToolGuard 统一处理。

    Args:
        path: 文件的绝对路径或相对路径
    """
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            content = f.read()
        return content if content else "(文件为空)"
    except FileNotFoundError:
        return f"文件不存在: {path}"
    except PermissionError:
        return f"无权限读取: {path}"
    except Exception as e:
        return f"读取失败: {e}"


@tool
def write_file(path: str, content: str) -> str:
    """将内容写入文件。如果文件已存在会被覆盖。
    路径和大小限制由 ToolGuard 统一处理。

    Args:
        path: 文件路径
        content: 要写入的文本内容
    """
    try:
        dir_name = os.path.dirname(path)
        if dir_name:
            os.makedirs(dir_name, exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(content)
        return f"成功写入 {len(content)} 字符到 {path}"
    except PermissionError:
        return f"无权限写入: {path}"
    except Exception as e:
        return f"写入失败: {e}"


@tool
def get_current_time() -> str:
    """获取当前服务器时间。"""
    from datetime import datetime
    now = datetime.now()
    return now.strftime("%Y-%m-%d %H:%M:%S (%A)")


from agent.tools_code import CODE_TOOLS
from agent.tools_codegraph import CODEGRAPH_TOOLS
from agent.tools_composite import COMPOSITE_TOOLS
from agent.tools_config import CONFIG_TOOLS
from agent.tools_dingtalk import DINGTALK_TOOLS
from agent.tools_ssh import SSH_TOOLS
from agent.tools_skills import SKILLS_TOOLS
from agent.tools_visualization import VISUALIZATION_TOOLS

# Composite tools first — model tends to prefer tools listed earlier
ALL_TOOLS = COMPOSITE_TOOLS + VISUALIZATION_TOOLS + [
    get_current_time,
    calculator,
    http_request,
    run_shell,
    read_file,
    write_file,
    web_search,
] + CONFIG_TOOLS + CODEGRAPH_TOOLS + CODE_TOOLS + DINGTALK_TOOLS + SSH_TOOLS + SKILLS_TOOLS
