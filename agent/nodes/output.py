"""输出节点 — FinalSummaryGenerator / MRDescriptionGenerator。使用 Flash。"""

import json
import logging

from agent.pipeline_state import PipelineContext, ModelRouteInput
from agent.model_router import select_model, get_llm
from agent.model_logger import ModelCallLogger

logger = logging.getLogger("agent.nodes.output")


def generate_final_summary(
    message: str,
    context: PipelineContext,
    model_logger: ModelCallLogger,
) -> str:
    """FinalSummaryGenerator: 生成最终分析报告。使用 Flash。"""
    route = ModelRouteInput(node="final_summary")
    model, _ = select_model(route, model_logger)

    llm = get_llm(model_name=model, temperature=0.3)

    budget_info = context.budget.to_dict()
    model_summary = model_logger.summary()

    prompt = f"""请基于以下分析结果生成中文总结报告。

## 原始问题
{message}

## 分析结果
- 任务类型: {context.task_type.value}
- 风险等级: {context.risk_level.value}
- 目标仓库: {', '.join(context.selected_repos)}
- 根因: {context.root_cause or '未确定'}
- 修复方案: {context.fix_plan[:500] if context.fix_plan else '无'}
- 可疑点: {json.dumps(context.suspicious_points[:5], ensure_ascii=False)}
- 已确认事实: {context.confirmed_facts}
- 整体置信度: {context.overall_confidence:.2f}

## 检索统计
{json.dumps(budget_info, ensure_ascii=False)}

## 要求
- 使用中文
- 结构清晰：问题描述 → 分析过程 → 根因 → 建议
- 如果有修复方案，列出具体步骤
- 标注置信度和风险"""

    response = llm.invoke(prompt)
    return response.content


def generate_mr_description(
    context: PipelineContext,
    model_logger: ModelCallLogger,
) -> str:
    """MRDescriptionGenerator: 生成 MR 描述。使用 Flash。"""
    route = ModelRouteInput(node="mr_description")
    model, _ = select_model(route, model_logger)

    llm = get_llm(model_name=model, temperature=0.2)
    prompt = f"""请生成一个 GitLab MR 描述（中文）。

## 修复内容
根因: {context.root_cause or '未知'}
修复方案: {context.fix_plan[:1000] if context.fix_plan else '无'}
补丁: {context.patch[:1000] if context.patch else '无'}
风险等级: {context.risk_level.value}
涉及仓库: {', '.join(context.selected_repos)}

## 格式要求
```
## 问题描述
<一句话描述问题>

## 根因分析
<根因>

## 修复方案
<修改内容>

## 影响范围
<影响的功能/服务>

## 测试建议
<需要回归测试的点>
```"""

    response = llm.invoke(prompt)
    return response.content
