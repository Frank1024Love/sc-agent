"""Code tracing for anomaly root cause analysis.

Given config keys or anomaly dates, searches local git repos for:
  1. Config key usage in code — what does this config actually control?
  2. Git log around anomaly dates — what code was deployed?
"""

from __future__ import annotations

import logging
import os
import subprocess
from dataclasses import dataclass
from datetime import date, timedelta

logger = logging.getLogger(__name__)

MAX_GREP_LINES = 8
MAX_COMMITS = 10
CMD_TIMEOUT = 15


@dataclass
class ConfigTrace:
    config_key: str
    repo: str
    matches: list[str]


@dataclass
class DeployTrace:
    repo: str
    date_range: str
    commits: list[str]


def _run(cmd: list[str], cwd: str) -> str:
    try:
        result = subprocess.run(
            cmd, cwd=cwd, capture_output=True, text=True,
            timeout=CMD_TIMEOUT, env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        )
        return result.stdout.strip()
    except Exception as e:
        logger.debug("Command failed in %s: %s", cwd, e)
        return ""


def _derive_search_terms(config_key: str) -> list[str]:
    """Derive search terms from a Pangu config key.

    E.g. 'SC_API.sc_product_client_mode_v2_en' →
      ['sc_product_client_mode_v2_en', 'sc_product_client_mode_v2_', 'product_client_mode']
    """
    terms = []
    dot_parts = config_key.split(".")
    raw_key = dot_parts[-1] if len(dot_parts) >= 2 else config_key
    terms.append(raw_key)

    underscore_parts = raw_key.rsplit("_", 1)
    if len(underscore_parts) == 2 and len(underscore_parts[1]) <= 3:
        terms.append(underscore_parts[0] + "_")

    core = raw_key
    for prefix in ("sc_", "SC_"):
        if core.startswith(prefix):
            core = core[len(prefix):]
            break
    if "_v2_" in core:
        core = core.split("_v2_")[0]
    elif "_v2" in core:
        core = core.split("_v2")[0]
    if core and core not in terms:
        terms.append(core)

    return terms


def trace_config_key(config_key: str, repo_paths: dict[str, str]) -> list[ConfigTrace]:
    """Grep all repos for usage of a Pangu config key."""
    search_terms = _derive_search_terms(config_key)

    results: list[ConfigTrace] = []
    for appkey, repo_path in repo_paths.items():
        if not os.path.isdir(repo_path):
            continue
        for term in search_terms:
            output = _run(
                ["grep", "-rn", "--include=*.php", "--include=*.java",
                 "--include=*.yaml", "--include=*.yml", "--include=*.xml",
                 "--include=*.properties", "--include=*.json",
                 "-l", term, "."],
                cwd=repo_path,
            )
            if not output:
                continue
            files = output.strip().split("\n")[:5]

            matches: list[str] = []
            for f in files:
                fpath = os.path.join(repo_path, f.lstrip("./"))
                context = _run(
                    ["grep", "-n", "-B1", "-A3", term, fpath],
                    cwd=repo_path,
                )
                if context:
                    lines = context.split("\n")[:MAX_GREP_LINES]
                    rel = os.path.relpath(fpath, repo_path)
                    matches.append(f"📄 {rel}:\n" + "\n".join(lines))

            if matches:
                results.append(ConfigTrace(
                    config_key=config_key,
                    repo=appkey.split(".")[-1] if "." in appkey else appkey,
                    matches=matches,
                ))
                break
    return results


def trace_deploys_around_date(
    target_date: date,
    repo_paths: dict[str, str],
    window_days: int = 1,
) -> list[DeployTrace]:
    """Git log around a date across all repos."""
    since = (target_date - timedelta(days=window_days)).isoformat()
    until = (target_date + timedelta(days=window_days + 1)).isoformat()
    date_range = f"{since} ~ {until}"

    results: list[DeployTrace] = []
    for appkey, repo_path in repo_paths.items():
        if not os.path.isdir(repo_path):
            continue
        output = _run(
            ["git", "log", "--oneline", "--since", since, "--until", until,
             "--all", f"--max-count={MAX_COMMITS}",
             "--format=%h %ai %s"],
            cwd=repo_path,
        )
        if not output:
            continue

        repo_name = appkey.split(".")[-1] if "." in appkey else appkey
        commits = output.strip().split("\n")
        results.append(DeployTrace(
            repo=repo_name,
            date_range=date_range,
            commits=commits,
        ))

    return results


def enrich_context(
    config_changes: list[dict],
    anomaly_dates: list[date],
    repo_paths: dict[str, str],
) -> str:
    """Build enriched code context text for LLM synthesis.

    Args:
        config_changes: Pangu config change records (with 'configKey' field).
        anomaly_dates: Dates where data anomalies were detected.
        repo_paths: appKey → local repo path mapping.
    """
    if not repo_paths:
        return ""

    parts: list[str] = []

    seen_keys: set[str] = set()
    for change in config_changes:
        key = change.get("configKey", "")
        if not key or key in seen_keys:
            continue
        seen_keys.add(key)

        traces = trace_config_key(key, repo_paths)
        if traces:
            parts.append(f"### 配置 `{key}` 在代码中的用途")
            for t in traces:
                parts.append(f"**仓库: {t.repo}**")
                for m in t.matches[:3]:
                    parts.append(m)
            parts.append("")

    seen_dates: set[str] = set()
    for d in anomaly_dates:
        ds = d.isoformat()
        if ds in seen_dates:
            continue
        seen_dates.add(ds)

        deploys = trace_deploys_around_date(d, repo_paths)
        if deploys:
            parts.append(f"### {ds} 前后的代码提交")
            for dt in deploys:
                parts.append(f"**{dt.repo}** ({dt.date_range}):")
                for c in dt.commits:
                    parts.append(f"  - {c}")
            parts.append("")

    if not parts:
        return ""

    return "## 代码溯源上下文\n\n" + "\n".join(parts)
