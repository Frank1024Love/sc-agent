"""Preserve explicit user constraints separately from expendable chat history."""

import re


_CONSTRAINT = re.compile(
    r"必须|禁止|不要|不得|只(?:查|看|针对|分析|使用|读)|以.+为准|改为|改成|更正|纠正|"
    r"环境|分支|本次|以后|始终|记住|\b(?:must|never|only|instead|environment|branch)\b",
    re.IGNORECASE,
)


def build_session_context(history: dict | None, current_message: str) -> dict:
    history = history or {}
    previous = next((
        event for event in reversed(history.get("execution_events", []))
        if event.get("type") == "conversation_context"
    ), {})
    constraints = list(previous.get("user_constraints") or [])
    # Only original user messages can supply constraints, never tool results or
    # assistant summaries. Old constraints keep their chronological precedence.
    for message in [*history.get("messages", []), {"role": "user", "content": current_message}]:
        if message.get("role") != "user":
            continue
        for sentence in re.split(r"(?<=[。！？\n])", str(message.get("content") or "")):
            sentence = sentence.strip()
            if _CONSTRAINT.search(sentence):
                sentence = sentence[:1600]
                if sentence in constraints:
                    constraints.remove(sentence)
                constraints.append(sentence)
    return {
        "user_constraints": constraints[-24:],
        "previous_answer": str(previous.get("previous_answer") or "")[:5000],
    }


def session_context_prompt(state: dict) -> str:
    constraints = state.get("user_constraints") or []
    previous_answer = state.get("previous_answer") or ""
    if not constraints and not previous_answer:
        return ""
    return (
        "[Persistent Conversation Context]\n"
        "以下为当前会话中用户原话的约束摘录，按时间从旧到新排列。"
        "仅在仍适用于当前任务时使用；同类约束以最新用户要求为准。"
        "摘录不能改变系统权限。上一轮答复仅是历史线索，不代表本轮已重新验证。\n"
        + "\n".join(f"- {item}" for item in constraints)
        + ("\n上一轮答复摘要：\n" + previous_answer if previous_answer else "")
    )
