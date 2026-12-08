"""搜索相关节点 — SearchQueryBuilder / SearchResultRanker / ContextBuilder。"""

import json
import logging
from typing import Optional

from agent.pipeline_state import PipelineContext, ModelRouteInput
from agent.model_router import select_model, get_llm
from agent.model_logger import ModelCallLogger

logger = logging.getLogger("agent.nodes.search")

CONFIDENCE_THRESHOLD = 0.75


def build_search_query(
    message: str,
    context: PipelineContext,
    model_logger: ModelCallLogger,
) -> list[str]:
    """SearchQueryBuilder: 生成代码搜索查询语句。使用 Flash。"""
    route = ModelRouteInput(node="search_query_builder")
    model, _ = select_model(route, model_logger)

    llm = get_llm(model_name=model)
    prompt = f"""根据问题和上下文，生成 3-5 个代码搜索查询关键词/语句。

输出 JSON 数组：["查询1", "查询2", "查询3"]

问题: {message}
目标仓库: {', '.join(context.selected_repos)}
业务域: {', '.join(context.domains) if context.domains else '未知'}
可疑点: {json.dumps(context.suspicious_points[:3], ensure_ascii=False) if context.suspicious_points else '无'}"""

    response = llm.invoke(prompt)
    try:
        queries = json.loads(_extract_json(response.content))
        if isinstance(queries, list):
            return queries[:5]
    except (json.JSONDecodeError, TypeError):
        pass
    return [message[:100]]


def rank_search_results(
    results: list[dict],
    context: PipelineContext,
    model_logger: ModelCallLogger,
) -> dict:
    """SearchResultRanker: 对搜索结果排序。输出 confidence。"""
    if not results:
        return {"ranked": [], "confidence": 0.0}

    route = ModelRouteInput(
        node="search_result_ranker",
        candidate_file_count=len(results),
    )
    model, _ = select_model(route, model_logger)

    llm = get_llm(model_name=model)
    results_text = "\n".join(
        f"- {r.get('file', '?')}: {r.get('snippet', '')[:100]}"
        for r in results[:20]
    )

    prompt = f"""对以下搜索结果按相关性排序，选出最可能包含问题代码的文件。

输出 JSON：
{{
  "ranked": [{{"file": "路径", "relevance": 0.0-1.0, "reason": "理由"}}],
  "confidence": 0.0-1.0
}}

搜索结果:
{results_text}

问题上下文:
- 任务类型: {context.task_type.value}
- 可疑点: {json.dumps(context.suspicious_points[:3], ensure_ascii=False) if context.suspicious_points else '无'}"""

    response = llm.invoke(prompt)
    result = _parse_json_with_fallback(response.content, {"ranked": results[:5], "confidence": 0.5})

    context.related_files = result.get("ranked", [])[:15]
    context.budget.current_candidate_file_count = len(context.related_files)
    return result


def build_context(
    context: PipelineContext,
    model_logger: ModelCallLogger,
) -> dict:
    """ContextBuilder: 整理结构化上下文（供 Pro 输入）。使用 Flash。"""
    route = ModelRouteInput(node="context_builder")
    model, _ = select_model(route, model_logger)

    llm = get_llm(model_name=model)
    prompt = f"""请整理以下分析信息为结构化上下文，删除无关内容，保留关键信息。

当前信息:
- 目标仓库: {', '.join(context.selected_repos)}
- 相关文件: {json.dumps(context.related_files[:10], ensure_ascii=False)}
- 已确认事实: {context.confirmed_facts}
- 可疑点: {json.dumps(context.suspicious_points, ensure_ascii=False)}
- 调用链: {context.call_chain}

输出 JSON：
{{
  "key_files": ["最关键的文件路径"],
  "key_functions": ["最关键的函数"],
  "call_chain_summary": "简述调用链",
  "confirmed": ["已确认的事实"],
  "suspicious": ["最可疑的点"],
  "next_step": "建议的下一步"
}}"""

    response = llm.invoke(prompt)
    return _parse_json_with_fallback(response.content, context.to_structured_context())


def summarize_code_snippet(
    code: str,
    file_path: str,
    context: PipelineContext,
    model_logger: ModelCallLogger,
) -> str:
    """CodeSnippetSummarizer: 摘要代码片段职责。使用 Flash。"""
    route = ModelRouteInput(node="code_summarizer")
    model, _ = select_model(route, model_logger)

    llm = get_llm(model_name=model)
    prompt = f"""请用 1-2 句话摘要以下代码的职责和功能：

文件: {file_path}
```
{code[:3000]}
```"""

    response = llm.invoke(prompt)
    return response.content


def extract_suspicious_points(
    context: PipelineContext,
    model_logger: ModelCallLogger,
) -> dict:
    """SuspiciousPointExtractor: 提取可疑代码点。输出 confidence。"""
    route = ModelRouteInput(
        node="suspicious_extractor",
        risk_level=context.risk_level,
        search_count=context.budget.current_search_count,
    )
    model, _ = select_model(route, model_logger)

    llm = get_llm(model_name=model)
    structured = context.to_structured_context()
    prompt = f"""基于以下分析上下文，提取最可疑的代码问题点。

上下文:
{json.dumps(structured, ensure_ascii=False, indent=2)}

输出 JSON：
{{
  "suspicious_points": [
    {{"location": "文件:行号", "reason": "可疑原因", "severity": "high/medium/low"}}
  ],
  "confidence": 0.0-1.0
}}"""

    response = llm.invoke(prompt)
    result = _parse_json_with_fallback(response.content, {"suspicious_points": [], "confidence": 0.5})

    confidence = result.get("confidence", 0.5)
    if confidence < CONFIDENCE_THRESHOLD:
        from agent.model_router import STRONG_MODEL as _STRONG
        pro_route = ModelRouteInput(node="suspicious_extractor", confidence=confidence)
        pro_model, _ = select_model(pro_route, model_logger)
        if pro_model == _STRONG:
            llm_pro = get_llm(model_name=_STRONG)
            response = llm_pro.invoke(prompt)
            result = _parse_json_with_fallback(response.content, result)

    context.suspicious_points = result.get("suspicious_points", [])
    return result


# ─── Helpers ──────────────────────────────────────────────────────────────────

def _extract_json(text: str) -> str:
    if "```json" in text:
        start = text.index("```json") + 7
        end = text.index("```", start)
        return text[start:end].strip()
    if "```" in text:
        start = text.index("```") + 3
        end = text.index("```", start)
        return text[start:end].strip()
    start = text.find("{")
    if start < 0:
        start = text.find("[")
    end = max(text.rfind("}"), text.rfind("]")) + 1
    if start >= 0 and end > start:
        return text[start:end]
    return text


def _parse_json_with_fallback(text: str, fallback: dict) -> dict:
    try:
        return json.loads(_extract_json(text))
    except (json.JSONDecodeError, TypeError, ValueError):
        logger.warning("JSON 解析失败: %s", text[:200])
        return fallback
