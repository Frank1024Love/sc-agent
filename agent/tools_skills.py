"""Skills 管理工具 — 从本地 skills 仓库加载执行指南。"""

import os
import re

from langchain_core.tools import tool

SKILLS_DIR = os.getenv("SKILLS_DIR", "/home/momobot/repos/soulchill/skills")

_whitelist_env = os.getenv("SKILLS_WHITELIST", "")
SKILLS_WHITELIST: set[str] | None = (
    {s.strip() for s in _whitelist_env.split(",") if s.strip()}
    if _whitelist_env
    else None
)


def _get_skill_desc(skill_path: str) -> str:
    """从 SKILL.md 提取 description（frontmatter 单行或多行 YAML）。"""
    skill_file = os.path.join(skill_path, "SKILL.md")
    if not os.path.isfile(skill_file):
        return ""
    try:
        with open(skill_file, "r", encoding="utf-8") as f:
            content = f.read(3000)
        match = re.search(r"^description:\s*(.+)$", content, re.MULTILINE)
        if match:
            return match.group(1).strip().strip('"').strip("'")
        match_ml = re.search(
            r"^description:\s*\n((?:[ \t]+.+\n?)+)", content, re.MULTILINE
        )
        if match_ml:
            lines = match_ml.group(1).strip().split("\n")
            desc = " ".join(l.strip() for l in lines)
            return desc[:200]
        for line in content.split("\n"):
            line = line.strip()
            if line and not line.startswith(("#", "---", "name:", "description:")):
                return line[:120]
        return ""
    except Exception:
        return ""


@tool
def list_skills() -> str:
    """列出所有可用的 Skills（执行指南），包括名称和简要描述。"""
    if not os.path.isdir(SKILLS_DIR):
        return f"Skills 目录不存在: {SKILLS_DIR}"

    skills = []
    for name in sorted(os.listdir(SKILLS_DIR)):
        if SKILLS_WHITELIST is not None and name not in SKILLS_WHITELIST:
            continue
        skill_path = os.path.join(SKILLS_DIR, name)
        if os.path.isdir(skill_path) and os.path.isfile(os.path.join(skill_path, "SKILL.md")):
            desc = _get_skill_desc(skill_path)
            skills.append(f"- **{name}**: {desc}")

    if not skills:
        return "未找到任何 Skill"

    return f"可用 Skills ({len(skills)} 个):\n\n" + "\n".join(skills)


@tool
def load_skill(skill_name: str) -> str:
    """加载指定 Skill 的完整执行指南（SKILL.md）。加载后按其中的步骤执行。

    Args:
        skill_name: Skill 名称（如 'sc-alarm-analyzer', 'soulchill-server-connector'）
    """
    if SKILLS_WHITELIST is not None and skill_name not in SKILLS_WHITELIST:
        return f"Skill '{skill_name}' 未在白名单中。请调用 list_skills 查看可用列表。"
    skill_file = os.path.join(SKILLS_DIR, skill_name, "SKILL.md")
    if not os.path.isfile(skill_file):
        return f"Skill '{skill_name}' 不存在。请调用 list_skills 查看可用列表。"

    skill_dir = os.path.join(SKILLS_DIR, skill_name)

    try:
        with open(skill_file, "r", encoding="utf-8") as f:
            content = f.read()

        subdirs = [
            d for d in os.listdir(skill_dir)
            if os.path.isdir(os.path.join(skill_dir, d)) and not d.startswith(".")
        ]
        dir_hint = ""
        if subdirs:
            dir_listing = ", ".join(f"{d}/" for d in sorted(subdirs))
            dir_hint = f"\n包含子目录: {dir_listing}"

        header = (
            f"=== Skill: {skill_name} ===\n\n"
            f"⚠️ Skill 目录: {skill_dir}\n"
            f"执行此 Skill 中引用的任何文件或脚本时，必须基于上述目录拼接绝对路径。"
            f"{dir_hint}\n\n"
        )
        return header + content
    except Exception as e:
        return f"加载 Skill 失败: {e}"


SKILLS_TOOLS = [list_skills, load_skill]
