"""SSH 远程执行和日志查看工具。

命令安全检查由 ToolGuard 统一处理（正则级命令黑名单 + 主机白名单）。
"""

import shlex
import subprocess

from langchain_core.tools import tool

LFGA_JUMP_HOST = "lfga-platform-bastion-001.prod.lfga.momo.com"


def _build_ssh_cmd(host: str, command: str, user: str = "", jump_host: str = "") -> list:
    """构建 SSH 命令。"""
    ssh_args = ["ssh", "-o", "StrictHostKeyChecking=no", "-o", "ConnectTimeout=10"]
    if jump_host:
        ssh_args += ["-J", jump_host]
    target = f"{user}@{host}" if user else host
    ssh_args += [target, command]
    return ssh_args


@tool
def ssh_exec(host: str, command: str, user: str = "", jump_host: str = "") -> str:
    """通过 SSH 在远程服务器上执行命令。

    命令安全检查由 ToolGuard 统一处理。

    Args:
        host: 目标服务器 IP 或域名
        command: 要执行的 shell 命令
        user: SSH 用户名（Java 容器服务用 'worker'，PHP 物理机留空）
        jump_host: 跳板机地址。LFGA 测试环境（*.alpha.* 域名）会自动使用跳板机
    """
    if not jump_host and ".alpha." in host:
        jump_host = LFGA_JUMP_HOST

    ssh_cmd = _build_ssh_cmd(host, command, user, jump_host)
    timeout = 25 if jump_host else 15

    try:
        result = subprocess.run(
            ssh_cmd, capture_output=True, text=True, timeout=timeout
        )
        output = (result.stdout + result.stderr).strip()
        if result.returncode != 0:
            return f"Exit code: {result.returncode}\n{output}"
        return output if output else "(命令无输出)"
    except subprocess.TimeoutExpired:
        return f"SSH 命令超时（{timeout}秒限制）"
    except Exception as e:
        return f"SSH 执行失败: {e}"


@tool
def ssh_search_log(
    host: str,
    log_path: str,
    pattern: str,
    timestamp: str = "",
    context_lines: int = 20,
    user: str = "",
    jump_host: str = "",
) -> str:
    """在远程服务器上搜索日志。支持按时间点获取前后上下文。

    Args:
        host: 服务器地址
        log_path: 日志文件路径（如 '/home/logs/moa-service/error.log'）
        pattern: grep 搜索模式（如 'NullPointerException', 'ERROR'）
        timestamp: 报错发生时间（如 '2026-06-02 15:30'），搜该时间点附近的日志
        context_lines: 匹配行前后显示的行数（默认 20）
        user: SSH 用户名
        jump_host: 跳板机地址
    """
    safe_pattern = shlex.quote(pattern)
    safe_log_path = shlex.quote(log_path)
    if timestamp:
        safe_ts = shlex.quote(timestamp[:16])
        cmd = f"grep -n {safe_ts} {safe_log_path} | tail -1 | cut -d: -f1"
        line_cmd = f"LINE=$({cmd}); if [ -n \"$LINE\" ]; then sed -n \"$((LINE-{context_lines})),$((LINE+{context_lines}))p\" {safe_log_path}; else grep -B{context_lines} -A{context_lines} {safe_pattern} {safe_log_path} | tail -100; fi"
        command = line_cmd
    else:
        command = f"grep -B5 -A{context_lines} {safe_pattern} {safe_log_path} | tail -200"

    if not jump_host and ".alpha." in host:
        jump_host = LFGA_JUMP_HOST

    ssh_cmd = _build_ssh_cmd(host, command, user, jump_host)
    timeout = 25 if jump_host else 15

    try:
        result = subprocess.run(
            ssh_cmd, capture_output=True, text=True, timeout=timeout
        )
        output = (result.stdout + result.stderr).strip()
        if not output:
            return f"未在 {log_path} 中找到匹配 '{pattern}' 的日志"
        return f"日志来源: {host}:{log_path}\n\n{output}"
    except subprocess.TimeoutExpired:
        return f"日志搜索超时（{timeout}秒）"
    except Exception as e:
        return f"日志搜索失败: {e}"


SSH_TOOLS = [ssh_exec, ssh_search_log]
