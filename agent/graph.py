import os
from typing import List

from langchain_core.messages import SystemMessage
from langchain_core.tools import BaseTool
from langgraph.graph import StateGraph, END
from langgraph.prebuilt import ToolNode

from agent.prompts import SYSTEM_PROMPT
from agent.state import AgentState
from agent.tools import ALL_TOOLS
from agent.model_router import get_llm, detect_complexity

TOOL_CALL_WARN_THRESHOLD = int(os.getenv("TOOL_CALL_WARN_THRESHOLD", "10"))

# LLM 生成回答 → 回答里带 tool_calls工具调用请求？→ 是就执行工具 → 把工具结果塞回上下文 → 再问 LLM → 直到 LLM 不再要求调工具
# 构成了经典的 ReAct 循环：
# LLM 生成 → 带工具调用？→ 执行工具 → 结果塞回上下文 → 再问 LLM → 直到不再调工具。
def _should_continue(state: AgentState) -> str:
    last_message = state["messages"][-1]
    # 如过回答中有工具调用，就执行工具，返回塞进上下文
    if last_message.tool_calls:
        return "tools"
    return END

# 把 state 里的 working_memory（工作记忆）压缩成一段简短提示，追加到上下文中，包括：
# 已确认的事实（最近 5 条）
# 发现的符号/文件（最近 5 条，格式 symbol@file）
# 目标仓库列表
# 工具调用次数告警：当调用次数达到阈值（TOOL_CALL_WARN_THRESHOLD，默认 10）时注入 ⚠️ 提醒，敦促模型尽快收敛结论、别无限调工具
# 这是一种节省 token 的做法——不把完整历史塞给模型，而是用滚动摘要维持“记忆”。
def _build_memory_hint(state: AgentState) -> str:
    """Build a compact hint from working memory to inject into context."""
    wm = state.get("working_memory")
    if not wm:
        return ""
    parts = []
    if wm.get("confirmed"):
        parts.append("已确认: " + "; ".join(wm["confirmed"][-5:]))
    if wm.get("findings"):
        recent = wm["findings"][-5:]
        parts.append("发现: " + "; ".join(
            f"{f.get('symbol', f.get('type', '?'))}@{f.get('file', '?')}" for f in recent
        ))
    if wm.get("target_repos"):
        parts.append("目标仓库: " + ", ".join(wm["target_repos"]))
    count = state.get("tool_call_count", 0)
    if count >= TOOL_CALL_WARN_THRESHOLD:
        parts.append(f"⚠️ 已调用 {count} 次工具，请尽快收敛结论")
    if not parts:
        return ""
    return "\n[工作记忆] " + " | ".join(parts)


def create_agent(checkpointer=None, extra_tools: List[BaseTool] = None):
    """创建 Agent，支持动态注入 MCP 工具。"""
    all_tools = list(ALL_TOOLS)
    if extra_tools:
        all_tools.extend(extra_tools)

    def _call_model(state: AgentState) -> AgentState:
        # 评估对话复杂度
        complexity = detect_complexity(state["messages"])
        # 再通过 get_llm 按不同复杂度路由到不同的 LLM（模型分级调度，省钱/提质）
        llm_with_tools = get_llm(phase="execute", tools=all_tools, complexity=complexity)
        messages = list(state["messages"])
        if (
            not messages
            or not isinstance(messages[0], SystemMessage)
            or messages[0].content != SYSTEM_PROMPT
        ):
            # 拼上系统提示词
            messages = [SystemMessage(content=SYSTEM_PROMPT)] + messages

        memory_hint = _build_memory_hint(state)
        # 拼上工作记忆 hint！
        if memory_hint:
            messages = messages + [SystemMessage(content=memory_hint)]

        # 调用 LLM，并累加 tool_call_count 计数
        response = llm_with_tools.invoke(messages)

        new_count = state.get("tool_call_count", 0) + len(response.tool_calls or [])
        return {"messages": [response], "tool_call_count": new_count}
    # graph是图纸，编译后变成执行器
    graph = StateGraph(AgentState)

    graph.add_node("agent", _call_model)
    graph.add_node("tools", ToolNode(all_tools))

    graph.set_entry_point("agent")
    graph.add_conditional_edges("agent", _should_continue, {"tools": "tools", END: END})
    graph.add_edge("tools", "agent")
    # 返回“编译好的 Agent 执行器”
    # checkpointer 参数支持 LangGraph 的持久化检查点（多轮对话状态保存/恢复）
    return graph.compile(checkpointer=checkpointer)
