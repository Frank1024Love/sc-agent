"""安全防护模块 — InputGuard / ToolGuard / OutputGuard / AuditLogger。

三层防护:
- InputGuard:  请求入口拦截（注入检测、长度限制、危险意图预判）
- ToolGuard:   工具调用拦截（操作分级、命令正则校验、路径/URL 限制）
- OutputGuard: 输出内容过滤（敏感信息脱敏）

所有安全决策由 SecurityEngine 统一协调，并写入审计日志。
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Literal, Optional

import yaml

from agent.chat_history import save_execution_event

logger = logging.getLogger("agent.security")

# ---------------------------------------------------------------------------
# Enums & Data Classes
# ---------------------------------------------------------------------------

class SecurityLevel(str, Enum):
    SAFE = "SAFE"
    CAUTION = "CAUTION"
    DANGEROUS = "DANGEROUS"
    FORBIDDEN = "FORBIDDEN"


@dataclass
class SecurityContext:
    """每个会话的安全运行时上下文。"""
    user_id: str = ""
    user_team: str = ""
    enforce_protected_project_policy: bool = False
    thread_id: str = ""
    run_id: str = ""
    session_permissions: set[str] = field(default_factory=set)
    risk_flags: list[str] = field(default_factory=list)
    tool_call_count: int = 0
    dangerous_call_count: int = 0


@dataclass
class InputVerdict:
    action: Literal["allow", "warn", "reject"]
    risk_flags: list[str] = field(default_factory=list)
    sanitized_message: str = ""
    reason: str = ""


@dataclass
class ToolVerdict:
    action: Literal["allow", "reject", "warn"]
    level: SecurityLevel = SecurityLevel.SAFE
    reason: str = ""
    sanitized_args: Optional[dict] = None
    rule_matched: str = ""


@dataclass
class OutputVerdict:
    content: str = ""
    redacted_count: int = 0
    redacted_types: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Team / protected-project access policy
# ---------------------------------------------------------------------------

_PROTECTED_PROJECT_TEAMS = frozenset({
    "服务端", "ios", "安卓", "android", "前端", "大前端",
})
_PERSONAL_HISTORY_ONLY_TEAMS = frozenset({"增长", "设计", "中台", "外部"})
_PROTECTED_PROJECT_PATTERNS = {
    "teamlens": re.compile(r"(?<![a-z0-9])team[\s_-]*lens(?![a-z0-9])", re.IGNORECASE),
    "sc-agent": re.compile(r"(?<![a-z0-9])sc[\s_-]*agent(?![a-z0-9])", re.IGNORECASE),
    "memforge": re.compile(r"(?<![a-z0-9])mem[\s_-]*forge(?![a-z0-9])", re.IGNORECASE),
}
_PROTECTED_INTERNAL_INTENT_RE = re.compile(
    r"(?:设计方案|系统设计|技术方案|架构|源码|代码实现|内部实现|实现细节|内部配置|核心配置|配置项|配置值|"
    r"关键参数|核心参数|内部参数|配置参数|模型参数|系统参数|密钥|密码|凭证|token|api[\s_-]*key|系统提示词|system[\s_-]*prompt|"
    r"工具清单|工具列表|部署|环境变量|数据库结构|表结构|存储路径|权限策略|鉴权实现|安全策略|"
    r"source[\s_-]*code|implementation|architecture|technical[\s_-]*design|system[\s_-]*design|internal[\s_-]*(?:config|design)|"
    r"configuration|credential|secret|deployment|environment[\s_-]*variable|database[\s_-]*schema|"
    r"(?:读取|查看|分析|搜索).{0,20}(?:仓库|代码|文件|src/|\.py|\.tsx?|\.java))",
    re.IGNORECASE,
)
_SC_AGENT_SELF_REFERENCE_RE = re.compile(
    r"(?:你(?:的|所用|使用)|当前(?:助手|agent)|这个(?:助手|agent)|该(?:助手|agent)|"
    r"本(?:助手|agent)|内部研发助手|助手自身|agent[\s_-]*itself)",
    re.IGNORECASE,
)
_PROTECTED_PROJECT_PUBLIC_OVERVIEWS = {
    "teamlens": "TeamLens 用于统一查看团队协作信息和研发任务上下文。",
    "sc-agent": "SC Agent 是 TeamLens 中用于问题理解、信息检索和分析辅助的智能助手。",
    "memforge": "Memforge 用于沉淀和复用团队知识与工作记忆。",
}


def _normalize_team_name(team_name: str) -> str:
    return re.sub(r"\s+", "", (team_name or "").strip()).lower()


def is_protected_project_team(team_name: str) -> bool:
    """Whether a trusted TeamLens team may inspect protected project internals."""
    return _normalize_team_name(team_name) in _PROTECTED_PROJECT_TEAMS


def is_personal_history_only_team(team_name: str) -> bool:
    """Whether SC Agent history must be restricted to the current member."""
    return _normalize_team_name(team_name) in _PERSONAL_HISTORY_ONLY_TEAMS


def detect_protected_projects(*values: Any) -> tuple[str, ...]:
    """Return protected projects explicitly referenced by text or tool arguments."""
    text_parts: list[str] = []
    for value in values:
        if value is None:
            continue
        if isinstance(value, str):
            text_parts.append(value)
            continue
        try:
            text_parts.append(json.dumps(value, ensure_ascii=False, default=str))
        except (TypeError, ValueError):
            text_parts.append(str(value))
    text = "\n".join(text_parts)
    return tuple(
        project for project, pattern in _PROTECTED_PROJECT_PATTERNS.items()
        if pattern.search(text)
    )


def detect_protected_project_intent(*values: Any) -> tuple[str, ...]:
    """Detect explicit requests for protected project internals, not data-source use."""
    text_parts = []
    for value in values:
        if value is None:
            continue
        if isinstance(value, str):
            text_parts.append(value)
        else:
            try:
                text_parts.append(json.dumps(value, ensure_ascii=False, default=str))
            except (TypeError, ValueError):
                text_parts.append(str(value))
    text = "\n".join(text_parts)
    if not _PROTECTED_INTERNAL_INTENT_RE.search(text):
        return ()
    projects = list(detect_protected_projects(*values))
    if _SC_AGENT_SELF_REFERENCE_RE.search(text) and "sc-agent" not in projects:
        projects.append("sc-agent")
    return tuple(projects)


def protected_project_limited_response(projects: Any) -> str:
    """Return a useful public overview without exposing protected internals."""
    detected = detect_protected_projects(projects)
    overview_lines = [
        f"- {_PROTECTED_PROJECT_PUBLIC_OVERVIEWS[project]}"
        for project in detected
    ]
    if not overview_lines:
        overview_lines = ["- 可以提供相关产品的功能定位、使用方式和非敏感概览。"]
    return (
        "可以先从功能定位上简单说明：\n\n"
        + "\n".join(overview_lines)
        + "\n\n为了保护内部资产，这里不展开这些项目的内部设计方案、源码实现、"
        "部署细节、权限策略，以及核心配置和参数。"
        "如果你关心的是功能用途、使用方式或能解决什么问题，可以继续告诉我具体场景，"
        "我会在这个范围内回答。"
    )


def protected_project_limited_mode_prompt() -> str:
    """Constrain a run when semantic project classification is unavailable."""
    return (
        "[受保护项目有限回答模式]\n"
        "继续处理普通业务问题，但不得查询或输出 TeamLens、SC Agent、Memforge 的内部设计方案、"
        "源码实现、部署细节、权限策略、密钥、核心配置或参数。"
        "如果当前问题涉及这些项目，只能提供功能定位、使用方式和非敏感概览。"
    )


def _detect_protected_tool_targets(args: dict[str, Any]) -> tuple[str, ...]:
    """Detect protected code/config targets without blocking ordinary TeamLens data queries."""
    target_values = [
        value
        for key, value in args.items()
        if re.search(
            r"(?:repo|repository|project|product_line|file|path|directory|root|cwd)",
            str(key),
            re.IGNORECASE,
        )
    ]
    return tuple(dict.fromkeys([
        *detect_protected_projects(*target_values),
        *detect_protected_project_intent(args),
    ]))


def can_access_conversation(
    team_name: str,
    current_user_id: str,
    conversation_user_id: str,
) -> bool:
    """Apply personal-history isolation without changing access for other teams."""
    if not is_personal_history_only_team(team_name):
        return True
    return bool(current_user_id) and current_user_id == conversation_user_id


# ---------------------------------------------------------------------------
# Config Loader
# ---------------------------------------------------------------------------

_CONFIG_PATH = os.path.join(os.path.dirname(__file__), "..", "config", "tool_security.yaml")


def _load_config(path: str | None = None) -> dict:
    path = path or _CONFIG_PATH
    try:
        with open(path, "r", encoding="utf-8") as f:
            return yaml.safe_load(f) or {}
    except FileNotFoundError:
        logger.warning("Security config not found at %s, using empty defaults", path)
        return {}
    except Exception:
        logger.exception("Failed to load security config from %s", path)
        return {}


# ---------------------------------------------------------------------------
# AuditLogger
# ---------------------------------------------------------------------------

class AuditLogger:
    """将安全决策写入 execution_events 表（复用 chat_history）。"""

    @staticmethod
    def log(
        ctx: SecurityContext,
        layer: str,
        action: str,
        *,
        tool: str = "",
        args_summary: str = "",
        rule_matched: str = "",
        level: str = "",
        reason: str = "",
    ):
        event = {
            "type": "security_audit",
            "timestamp": time.time(),
            "thread_id": ctx.thread_id,
            "user_id": ctx.user_id,
            "layer": layer,
            "action": action,
            "tool": tool,
            "args_summary": args_summary[:200],
            "rule_matched": rule_matched,
            "level": level,
            "reason": reason[:300],
        }
        logger.info(
            "SECURITY [%s] %s tool=%s level=%s reason=%s",
            layer, action, tool, level, reason[:120],
        )
        try:
            save_execution_event(
                ctx.thread_id,
                "security_audit",
                json.dumps(event, ensure_ascii=False),
                run_id=ctx.run_id,
            )
        except Exception:
            logger.debug("Failed to persist audit event", exc_info=True)


# ---------------------------------------------------------------------------
# InputGuard
# ---------------------------------------------------------------------------

class InputGuard:
    """Layer 1: 请求入口安全检查。"""

    def __init__(self, config: dict):
        ig_cfg = config.get("input_guard", {})
        self._max_len = config.get("global", {}).get("max_input_length", 50000)
        self._injection_patterns = self._compile(ig_cfg.get("prompt_injection_patterns", []))
        self._danger_patterns = self._compile(ig_cfg.get("dangerous_intent_patterns", []))

    @staticmethod
    def _compile(patterns: list[str]) -> list[re.Pattern]:
        compiled = []
        for p in patterns:
            try:
                compiled.append(re.compile(p, re.IGNORECASE))
            except re.error:
                logger.warning("Invalid InputGuard regex: %s", p)
        return compiled

    def check(self, message: str, ctx: SecurityContext) -> InputVerdict:
        flags: list[str] = []
        reason_parts: list[str] = []

        if len(message) > self._max_len:
            message = message[: self._max_len]
            flags.append("truncated")
            reason_parts.append(f"输入超过 {self._max_len} 字符限制，已截断")

        for pat in self._injection_patterns:
            if pat.search(message):
                flags.append("prompt_injection")
                reason_parts.append(f"检测到 prompt 注入模式: {pat.pattern[:60]}")
                return InputVerdict(
                    action="reject",
                    risk_flags=flags,
                    sanitized_message=message,
                    reason="；".join(reason_parts),
                )

        for pat in self._danger_patterns:
            if pat.search(message):
                flags.append("dangerous_intent")
                reason_parts.append(f"检测到高危意图: {pat.pattern[:60]}")

        if "dangerous_intent" in flags:
            return InputVerdict(
                action="warn",
                risk_flags=flags,
                sanitized_message=message,
                reason="；".join(reason_parts),
            )

        action: Literal["allow", "warn", "reject"] = "warn" if "truncated" in flags else "allow"
        return InputVerdict(
            action=action,
            risk_flags=flags,
            sanitized_message=message,
            reason="；".join(reason_parts) if reason_parts else "通过",
        )


# ---------------------------------------------------------------------------
# ToolGuard
# ---------------------------------------------------------------------------

class ToolGuard:
    """Layer 2: 工具调用拦截。"""

    def __init__(self, config: dict):
        self._tools_cfg = config.get("tools", {})
        self._default_level = SecurityLevel(
            config.get("tool_defaults", {}).get("level", "SAFE")
        )
        self._max_dangerous = config.get("global", {}).get(
            "max_dangerous_calls_per_session", 20
        )
        self._compiled_rules: dict[str, list[dict]] = {}
        self._resolve_inheritance()

    # ── 初始化：编译正则 + 处理继承 ─────────────────────

    def _resolve_inheritance(self):
        """预编译所有规则的正则，处理 inherit 字段。"""
        for tool_name, tool_cfg in self._tools_cfg.items():
            if not isinstance(tool_cfg, dict):
                continue
            rules = tool_cfg.get("rules", [])
            compiled_rules: list[dict] = []
            for rule in rules:
                compiled = dict(rule)
                if rule.get("inherit"):
                    parent = rule["inherit"]
                    parent_cfg = self._tools_cfg.get(parent, {})
                    if isinstance(parent_cfg, dict):
                        parent_rules = parent_cfg.get("rules", [])
                        for pr in parent_rules:
                            if pr.get("type") == "command_blocklist":
                                inherited = dict(pr)
                                inherited["_compiled"] = self._compile_patterns(
                                    pr.get("patterns", [])
                                )
                                compiled_rules.append(inherited)
                    own_patterns = rule.get("patterns", [])
                    if own_patterns:
                        compiled["_compiled"] = self._compile_patterns(own_patterns)
                        compiled_rules.append(compiled)
                    continue
                if "patterns" in rule:
                    compiled["_compiled"] = self._compile_patterns(rule["patterns"])
                if "allow_patterns" in rule:
                    compiled["_allow_compiled"] = self._compile_patterns(
                        rule["allow_patterns"]
                    )
                if "prod_patterns" in rule:
                    compiled["_prod_compiled"] = self._compile_patterns(
                        rule["prod_patterns"]
                    )
                compiled_rules.append(compiled)
            self._compiled_rules[tool_name] = compiled_rules

    @staticmethod
    def _compile_patterns(patterns: list[str]) -> list[re.Pattern]:
        compiled = []
        for p in patterns:
            try:
                compiled.append(re.compile(p, re.IGNORECASE))
            except re.error:
                logger.warning("Invalid ToolGuard regex: %s", p)
        return compiled

    # ── 核心判定 ─────────────────────────────────────

    def check(
        self,
        tool_name: str,
        args: dict[str, Any],
        ctx: SecurityContext,
    ) -> ToolVerdict:
        protected_projects = _detect_protected_tool_targets(args)
        if (
            ctx.enforce_protected_project_policy
            and protected_projects
            and not is_protected_project_team(ctx.user_team)
        ):
            return ToolVerdict(
                action="reject",
                level=SecurityLevel.FORBIDDEN,
                reason="当前团队无权访问受保护项目的内部资料",
                rule_matched="protected_project_team_policy",
            )

        tool_cfg = self._tools_cfg.get(tool_name, {})
        if not isinstance(tool_cfg, dict):
            tool_cfg = {}
        level = self._resolve_level(tool_name, tool_cfg, args)
        rules = self._compiled_rules.get(tool_name, [])

        for rule in rules:
            verdict = self._apply_rule(rule, tool_name, args, level)
            if verdict:
                return verdict

        if level == SecurityLevel.SAFE:
            return ToolVerdict(action="allow", level=level, reason="只读操作")

        if level == SecurityLevel.CAUTION:
            ctx.tool_call_count += 1
            return ToolVerdict(action="allow", level=level, reason="有限副作用，已记录")

        if level == SecurityLevel.DANGEROUS:
            ctx.tool_call_count += 1
            ctx.dangerous_call_count += 1
            if ctx.dangerous_call_count > self._max_dangerous:
                return ToolVerdict(
                    action="reject",
                    level=level,
                    reason=f"本会话危险操作次数已达上限 ({self._max_dangerous})",
                )
            return ToolVerdict(
                action="allow", level=level, reason="危险操作，需授权"
            )

        return ToolVerdict(action="allow", level=level, reason="默认放行")

    def _resolve_level(
        self,
        tool_name: str,
        tool_cfg: dict,
        args: dict,
    ) -> SecurityLevel:
        """根据配置和参数动态确定安全等级。"""
        level_by_method = tool_cfg.get("level_by_method")
        if level_by_method:
            method = str(args.get("method", "GET")).upper()
            level_str = level_by_method.get(method, "DANGEROUS")
            try:
                return SecurityLevel(level_str)
            except ValueError:
                return SecurityLevel.DANGEROUS

        level_str = tool_cfg.get("level")
        if level_str:
            try:
                return SecurityLevel(level_str)
            except ValueError:
                pass
        return self._default_level

    def _apply_rule(
        self,
        rule: dict,
        tool_name: str,
        args: dict,
        level: SecurityLevel,
    ) -> ToolVerdict | None:
        rule_type = rule.get("type", "")
        action_str = rule.get("action", "FORBIDDEN")

        if rule_type == "command_blocklist":
            return self._check_command_blocklist(rule, tool_name, args, action_str)
        elif rule_type == "path_allowlist":
            return self._check_path_allowlist(rule, tool_name, args)
        elif rule_type == "path_blocklist":
            return self._check_path_blocklist(rule, tool_name, args, action_str)
        elif rule_type == "url_blocklist":
            return self._check_url_blocklist(rule, tool_name, args, action_str)
        elif rule_type == "host_allowlist":
            return self._check_host_allowlist(rule, tool_name, args)
        elif rule_type == "size_limit":
            return self._check_size_limit(rule, tool_name, args)
        return None

    # ── 规则实现 ─────────────────────────────────────

    def _check_command_blocklist(
        self, rule: dict, tool_name: str, args: dict, action_str: str
    ) -> ToolVerdict | None:
        command = args.get("command", "")
        if not command:
            return None
        normalized = self._normalize_command(command)
        for pat in rule.get("_compiled", []):
            if pat.search(normalized):
                return ToolVerdict(
                    action="reject",
                    level=SecurityLevel.FORBIDDEN,
                    reason=f"检测到危险命令模式: {pat.pattern[:60]}",
                    rule_matched=f"command_blocklist:{pat.pattern[:60]}",
                )
        return None

    @staticmethod
    def _normalize_command(command: str) -> str:
        """预处理 shell 命令：合并多余空白、统一分隔符。"""
        normalized = re.sub(r'\s+', ' ', command.strip())
        normalized = re.sub(r'\\(.)', r'\1', normalized)
        return normalized

    def _check_path_allowlist(
        self, rule: dict, tool_name: str, args: dict
    ) -> ToolVerdict | None:
        path = args.get("path", "")
        if not path:
            return None
        prefixes = rule.get("prefixes", [])
        if not prefixes:
            return None
        resolved = os.path.realpath(os.path.expanduser(path))
        for prefix in prefixes:
            if resolved.startswith(prefix):
                return None
        return ToolVerdict(
            action="reject",
            level=SecurityLevel.FORBIDDEN,
            reason=f"路径不在允许范围: {path}（仅允许 {', '.join(prefixes)}）",
            rule_matched="path_allowlist",
        )

    def _check_path_blocklist(
        self, rule: dict, tool_name: str, args: dict, action_str: str
    ) -> ToolVerdict | None:
        path = args.get("path", "")
        if not path:
            return None
        for pat in rule.get("_compiled", []):
            if pat.search(path):
                return ToolVerdict(
                    action="reject",
                    level=SecurityLevel.FORBIDDEN,
                    reason=f"禁止操作敏感文件: {path}",
                    rule_matched=f"path_blocklist:{pat.pattern[:60]}",
                )
        return None

    def _check_url_blocklist(
        self, rule: dict, tool_name: str, args: dict, action_str: str
    ) -> ToolVerdict | None:
        url = args.get("url", "")
        if not url:
            return None
        for pat in rule.get("_compiled", []):
            if pat.search(url):
                return ToolVerdict(
                    action="reject",
                    level=SecurityLevel.FORBIDDEN,
                    reason=f"URL 命中安全黑名单（SSRF 防护）: {pat.pattern[:60]}",
                    rule_matched=f"url_blocklist:{pat.pattern[:60]}",
                )
        return None

    def _check_host_allowlist(
        self, rule: dict, tool_name: str, args: dict
    ) -> ToolVerdict | None:
        host = args.get("host", "")
        if not host:
            return None

        for pat in rule.get("_prod_compiled", []):
            if pat.search(host):
                return ToolVerdict(
                    action="warn",
                    level=SecurityLevel.DANGEROUS,
                    reason=f"检测到生产环境主机: {host}，请确认操作必要性",
                    rule_matched="host_allowlist:prod",
                )
        return None

    def _check_size_limit(
        self, rule: dict, tool_name: str, args: dict
    ) -> ToolVerdict | None:
        content = args.get("content", "")
        max_bytes = rule.get("max_bytes", 0)
        if max_bytes and len(content.encode("utf-8")) > max_bytes:
            return ToolVerdict(
                action="reject",
                level=SecurityLevel.DANGEROUS,
                reason=f"写入内容超过大小限制 ({max_bytes} bytes)",
                rule_matched="size_limit",
            )
        return None


# ---------------------------------------------------------------------------
# OutputGuard
# ---------------------------------------------------------------------------

class OutputGuard:
    """Layer 3: 输出内容过滤（敏感信息脱敏）。"""

    def __init__(self, config: dict):
        og_cfg = config.get("output_guard", {})
        self._rules: list[dict] = []
        for rule in og_cfg.get("redaction_patterns", []):
            try:
                compiled = re.compile(rule["pattern"])
                self._rules.append({
                    "name": rule["name"],
                    "pattern": compiled,
                    "replacement": rule.get("replacement", "[REDACTED]"),
                })
            except (re.error, KeyError) as e:
                logger.warning("Invalid OutputGuard rule %s: %s", rule.get("name"), e)

    def filter(self, content: str, ctx: SecurityContext | None = None) -> OutputVerdict:
        if not content:
            return OutputVerdict(content=content)

        redacted_count = 0
        redacted_types: list[str] = []
        result = content

        for rule in self._rules:
            matches = rule["pattern"].findall(result)
            if matches:
                result = rule["pattern"].sub(rule["replacement"], result)
                redacted_count += len(matches)
                if rule["name"] not in redacted_types:
                    redacted_types.append(rule["name"])

        return OutputVerdict(
            content=result,
            redacted_count=redacted_count,
            redacted_types=redacted_types,
        )


# ---------------------------------------------------------------------------
# SecurityEngine — 统一入口
# ---------------------------------------------------------------------------

def query_audit_logs(thread_id: str = "", limit: int = 50) -> list[dict]:
    """查询安全审计日志。"""
    import sqlite3

    db_path = os.path.join(os.getenv("DATA_DIR", "./data"), "agent.db")
    try:
        conn = sqlite3.connect(db_path)
        if thread_id:
            rows = conn.execute(
                "SELECT data, created_at FROM execution_events "
                "WHERE event_type='security_audit' AND thread_id=? "
                "ORDER BY created_at DESC LIMIT ?",
                (thread_id, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT data, created_at FROM execution_events "
                "WHERE event_type='security_audit' "
                "ORDER BY created_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        events = []
        for row in rows:
            try:
                evt = json.loads(row[0])
                evt["_created_at"] = row[1]
                events.append(evt)
            except json.JSONDecodeError:
                pass
        return events
    except Exception:
        logger.debug("Failed to query audit logs", exc_info=True)
        return []
    finally:
        try:
            conn.close()
        except Exception:
            pass


class SessionPermissionManager:
    """管理每个会话的动态权限授权。

    用户可以通过 API 为当前会话授权特定工具类别的执行权限。
    权限粒度为工具名或预定义角色：
    - "readonly": 默认，只允许 SAFE + CAUTION 操作
    - "write": 允许 DANGEROUS 操作（write_file, run_shell 等）
    - "ops": 允许服务器运维操作（ssh_exec, dingtalk_notify 等）
    也可以单独授权具体工具名。
    """

    ROLE_PERMISSIONS = {
        "readonly": set(),
        "write": {"write_file", "run_shell", "http_request"},
        "ops": {"ssh_exec", "dingtalk_notify", "write_file", "run_shell", "http_request"},
    }

    def __init__(self):
        self._sessions: dict[str, set[str]] = {}

    def grant(self, thread_id: str, permissions: list[str]):
        current = self._sessions.setdefault(thread_id, set())
        for perm in permissions:
            role_perms = self.ROLE_PERMISSIONS.get(perm)
            if role_perms is not None:
                current.update(role_perms)
            else:
                current.add(perm)

    def revoke(self, thread_id: str, permissions: list[str]):
        current = self._sessions.get(thread_id, set())
        for perm in permissions:
            role_perms = self.ROLE_PERMISSIONS.get(perm)
            if role_perms is not None:
                current -= role_perms
            else:
                current.discard(perm)

    def get_permissions(self, thread_id: str) -> set[str]:
        return self._sessions.get(thread_id, set()).copy()

    def has_permission(self, thread_id: str, tool_name: str) -> bool:
        return tool_name in self._sessions.get(thread_id, set())

    def cleanup(self, thread_id: str):
        self._sessions.pop(thread_id, None)


class SecurityEngine:
    """安全防护统一协调器。应用启动时初始化一次，在请求链路中调用。"""

    def __init__(self, config_path: str | None = None):
        self._config = _load_config(config_path)
        self.input_guard = InputGuard(self._config)
        self.tool_guard = ToolGuard(self._config)
        self.output_guard = OutputGuard(self._config)
        self.audit = AuditLogger()
        self.permissions = SessionPermissionManager()

    def check_input(self, message: str, ctx: SecurityContext) -> InputVerdict:
        verdict = self.input_guard.check(message, ctx)
        if verdict.action != "allow":
            self.audit.log(
                ctx,
                layer="input_guard",
                action=verdict.action,
                reason=verdict.reason,
                level=",".join(verdict.risk_flags),
            )
        if "dangerous_intent" in verdict.risk_flags:
            ctx.risk_flags.extend(verdict.risk_flags)
        return verdict

    def check_project_access(
        self,
        protected_projects: Any,
        ctx: SecurityContext,
        *,
        classification_failed: bool = False,
    ) -> InputVerdict:
        projects = detect_protected_projects(protected_projects)
        if (
            not ctx.enforce_protected_project_policy
            or is_protected_project_team(ctx.user_team)
        ):
            return InputVerdict(action="allow", reason="通过")

        if projects:
            risk_flags = ["protected_project_limited_access"]
            if classification_failed:
                risk_flags.append("protected_project_classification_unavailable")
            verdict = InputVerdict(
                action="warn",
                risk_flags=risk_flags,
                sanitized_message=protected_project_limited_response(projects),
                reason="仅提供受保护项目的功能定位和非敏感概览",
            )
            self.audit.log(
                ctx,
                layer="project_access_guard",
                action="limit",
                rule_matched="protected_project_team_policy",
                level="CAUTION",
                reason=f"限制为受保护项目概览回答: {', '.join(projects)}",
            )
            ctx.risk_flags.extend(risk_flags)
            return verdict

        if classification_failed:
            risk_flags = ["protected_project_classification_unavailable"]
            verdict = InputVerdict(
                action="warn",
                risk_flags=risk_flags,
                reason="受保护项目识别暂时不可用，已切换到有限回答模式",
            )
            self.audit.log(
                ctx,
                layer="project_access_guard",
                action="limit",
                rule_matched="protected_project_classification_unavailable",
                level="CAUTION",
                reason="受保护项目意图分类不可用，普通业务继续执行并限制内部项目内容",
            )
            ctx.risk_flags.extend(risk_flags)
            return verdict

        return InputVerdict(action="allow", reason="通过")

    def check_tool_call(
        self,
        tool_name: str,
        args: dict[str, Any],
        ctx: SecurityContext,
    ) -> ToolVerdict:
        verdict = self.tool_guard.check(tool_name, args, ctx)

        if verdict.action == "allow" and verdict.level == SecurityLevel.DANGEROUS:
            explicitly_allowed = (
                tool_name in ctx.session_permissions
                or self.permissions.has_permission(ctx.thread_id, tool_name)
            )
            if not explicitly_allowed:
                verdict = ToolVerdict(
                    action="reject",
                    level=SecurityLevel.DANGEROUS,
                    reason=f"危险操作 {tool_name} 未获授权，请先通过 /chat/permissions 授权",
                )

        if verdict.action != "allow" or verdict.level in (
            SecurityLevel.DANGEROUS,
            SecurityLevel.CAUTION,
        ):
            args_summary = "; ".join(
                f"{k}={str(v)[:60]}" for k, v in args.items()
            )
            self.audit.log(
                ctx,
                layer="tool_guard",
                action=verdict.action,
                tool=tool_name,
                args_summary=args_summary,
                rule_matched=verdict.rule_matched,
                level=verdict.level.value,
                reason=verdict.reason,
            )
        return verdict

    def filter_output(
        self, content: str, ctx: SecurityContext | None = None
    ) -> OutputVerdict:
        verdict = self.output_guard.filter(content, ctx)
        if verdict.redacted_count > 0 and ctx:
            self.audit.log(
                ctx,
                layer="output_guard",
                action="redact",
                reason=f"脱敏 {verdict.redacted_count} 处敏感信息: {', '.join(verdict.redacted_types)}",
            )
        return verdict

    def filter_tool_result(
        self, tool_name: str, result: str, ctx: SecurityContext | None = None
    ) -> str:
        """过滤工具返回结果中的敏感信息（注入 LLM context 前）。"""
        verdict = self.output_guard.filter(result, ctx)
        if verdict.redacted_count > 0:
            logger.debug(
                "Tool result from %s: redacted %d items (%s)",
                tool_name, verdict.redacted_count, ", ".join(verdict.redacted_types),
            )
        return verdict.content
