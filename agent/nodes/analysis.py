"""分析节点 — RootCauseAnalyzer / FixPlanGenerator / PatchGenerator。

这些节点必须使用 Pro 模型。
Pro 输入必须是经过 Flash 整理后的结构化上下文。
"""

import json
import logging

from agent.pipeline_state import PipelineContext, ModelRouteInput
from agent.model_router import select_model, get_llm, STRONG_MODEL
from agent.model_logger import ModelCallLogger

logger = logging.getLogger("agent.nodes.analysis")


def analyze_root_cause(
    message: str,
    context: PipelineContext,
    model_logger: ModelCallLogger,
) -> dict:
    """RootCauseAnalyzer: 根因分析。必须使用 Pro。

    输入必须是结构化上下文（由 Flash 预处理完成）。
    """
    route = ModelRouteInput(
        node="root_cause_analyze",
        risk_level=context.risk_level,
        needs_code_change=context.needs_code_change,
        is_cross_repo=context.is_cross_repo,
        domains=context.domains,
    )
    model, reason = select_model(route, model_logger)

    structured = context.to_structured_context()
    llm = get_llm(model_name=model, temperature=0)
    prompt = f"""你是一位资深后端工程师。请基于以下结构化上下文进行根因分析。

## 原始问题
{message}

## 结构化上下文
{json.dumps(structured, ensure_ascii=False, indent=2)}

## 要求
1. 明确指出根本原因（root cause）
2. 说明问题的触发路径
3. 评估影响范围
4. 给出置信度

输出 JSON：
{{
  "root_cause": "根本原因的一句话描述",
  "trigger_path": "问题触发路径",
  "impact_scope": "影响范围",
  "evidence": ["支撑根因判断的证据"],
  "confidence": 0.0-1.0
}}"""

    response = llm.invoke(prompt)
    result = _parse_json(response.content, {"root_cause": "未能确定根因", "confidence": 0.3})

    context.root_cause = result.get("root_cause")
    context.overall_confidence = result.get("confidence", 0.5)
    return result


def generate_fix_plan(
    context: PipelineContext,
    model_logger: ModelCallLogger,
) -> dict:
    """FixPlanGenerator: 生成修复方案。必须使用 Pro。"""
    route = ModelRouteInput(
        node="fix_plan",
        needs_code_change=True,
        risk_level=context.risk_level,
        domains=context.domains,
    )
    model, _ = select_model(route, model_logger)

    llm = get_llm(model_name=model, temperature=0)
    prompt = f"""基于以下根因分析，生成修复方案。

## 根因
{context.root_cause}

## 上下文
- 仓库: {', '.join(context.selected_repos)}
- 可疑文件: {json.dumps(context.related_files[:5], ensure_ascii=False)}
- 可疑点: {json.dumps(context.suspicious_points[:5], ensure_ascii=False)}

## 要求
1. 列出需要修改的文件和函数
2. 描述每处修改的内容
3. 评估修复风险
4. 给出是否需要回归测试的建议

输出 JSON：
{{
  "fix_steps": [
    {{"file": "路径", "function": "函数名", "action": "修改内容", "risk": "low/medium/high"}}
  ],
  "needs_regression_test": true/false,
  "estimated_impact": "预估影响范围",
  "alternative_approaches": ["备选方案"]
}}"""

    response = llm.invoke(prompt)
    result = _parse_json(response.content, {"fix_steps": [], "needs_regression_test": True})
    context.fix_plan = json.dumps(result, ensure_ascii=False)
    context.needs_code_change = True
    return result


def generate_patch(
    context: PipelineContext,
    model_logger: ModelCallLogger,
) -> dict:
    """PatchGenerator: 生成代码补丁。必须使用 Pro。

    Flash 不能直接生成最终 patch。
    """
    route = ModelRouteInput(
        node="patch_generate",
        needs_code_change=True,
        risk_level=context.risk_level,
    )
    model, _ = select_model(route, model_logger)

    llm = get_llm(model_name=model, temperature=0)
    prompt = f"""请根据修复方案生成代码补丁。

## 修复方案
{context.fix_plan}

## 可疑代码位置
{json.dumps(context.suspicious_points[:5], ensure_ascii=False)}

## 要求
1. 生成 unified diff 格式的补丁
2. 每个修改需要说明原因
3. 确保修改最小化，不引入不必要的变更

输出 JSON：
{{
  "patches": [
    {{
      "file": "文件路径",
      "description": "修改说明",
      "diff": "unified diff 内容"
    }}
  ],
  "summary": "修改总结"
}}"""

    response = llm.invoke(prompt)
    result = _parse_json(response.content, {"patches": [], "summary": "无法生成补丁"})
    context.patch = json.dumps(result, ensure_ascii=False)
    return result


def analyze_test_failure(
    failure_output: str,
    context: PipelineContext,
    model_logger: ModelCallLogger,
) -> dict:
    """TestFailureAnalyzer: 验证失败后的分析。必须使用 Pro。"""
    context.verification_failed = True

    route = ModelRouteInput(
        node="test_failure_analyze",
        verification_failed=True,
        risk_level=context.risk_level,
    )
    model, _ = select_model(route, model_logger)

    llm = get_llm(model_name=model, temperature=0)
    prompt = f"""验证命令执行失败，请分析原因并提出修正方案。

## 失败输出
{failure_output[:3000]}

## 当前修复方案
{context.fix_plan}

## 已应用的补丁
{context.patch[:2000] if context.patch else '无'}

输出 JSON：
{{
  "failure_reason": "失败原因",
  "is_patch_issue": true/false,
  "suggested_fix": "修正建议",
  "retry_approach": "重试策略"
}}"""

    response = llm.invoke(prompt)
    return _parse_json(response.content, {"failure_reason": "未知", "is_patch_issue": False})


def _parse_json(text: str, fallback: dict) -> dict:
    try:
        extracted = _extract_json(text)
        return json.loads(extracted)
    except (json.JSONDecodeError, TypeError, ValueError):
        logger.warning("JSON 解析失败: %s", text[:200])
        return fallback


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
    end = text.rfind("}") + 1
    if start >= 0 and end > start:
        return text[start:end]
    return text
