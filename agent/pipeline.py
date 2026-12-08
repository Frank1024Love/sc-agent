"""Pipeline 编排 — 多阶段分析 Agent 的主调度逻辑。

根据 TaskClassifier 结果决定执行路径：
- simple_query / explanation → 直接用 Flash 回答（不进入完整 pipeline）
- code_search → 搜索 + 排序 + 摘要
- bug_analysis → 完整 pipeline（分类 → 路由 → 搜索 → 分析 → 总结）
- code_fix → 完整 pipeline + patch 生成
"""

import logging
from typing import AsyncGenerator, Optional, Callable

from agent.pipeline_state import PipelineContext, SafetyLevel, TaskType, UserIntent, SearchBudget
from agent.model_router import get_llm, FAST_MODEL, select_model
from agent.model_logger import ModelCallLogger, ModelCallRecord
from agent.nodes.classifiers import classify_task, classify_risk, route_repos
from agent.nodes.search import (
    build_search_query,
    rank_search_results,
    build_context,
    extract_suspicious_points,
)
from agent.nodes.analysis import analyze_root_cause, generate_fix_plan, generate_patch
from agent.nodes.output import generate_final_summary

logger = logging.getLogger("agent.pipeline")

# 流程编排
class PipelineOrchestrator:
    """Pipeline 调度器 — 编排各节点的执行顺序和数据流。"""

    def __init__(
        self,
        tools_executor: Optional[Callable] = None,
        available_repos: Optional[list[str]] = None,
        repo_route: Optional[dict] = None,
    ):
        self.tools_executor = tools_executor
        self.available_repos = available_repos or []
        self.repo_route = repo_route or {}
        self.context = PipelineContext()
        self.model_logger = ModelCallLogger()

    async def run(
        self,
        message: str,
        on_event: Optional[Callable] = None,
    ) -> dict:
        """执行完整 Pipeline。

        Args:
            message: 用户输入
            on_event: SSE 事件回调 (event_type, data)

        Returns:
            Pipeline 执行结果
        """
        # Phase 1: 任务分类 + 安全意图检测
        await self._emit(on_event, "pipeline_stage", {"阶段": "任务分类", "状态": "进行中"})
        task_result = classify_task(message, self.context, self.model_logger)
        await self._emit(on_event, "pipeline_stage", {
            "阶段": "任务分类",
            "状态": "完成",
            "结果": f"{self.context.task_type.value} (置信度: {task_result.get('confidence', 0):.2f})",
        })

        # 安全拦截：malicious 直接拒绝，suspicious 标记警告
        if self.context.safety_level == SafetyLevel.MALICIOUS:
            await self._emit(on_event, "safety_block", {
                "level": "malicious",
                "risk_type": self.context.safety_risk_type,
                "reason": self.context.safety_reason,
            })
            return {
                "summary": f"⚠️ 请求被安全策略拦截：{self.context.safety_reason}",
                "blocked": True,
                "safety": {
                    "level": "malicious",
                    "risk_type": self.context.safety_risk_type,
                    "reason": self.context.safety_reason,
                },
                "context": self.context.to_structured_context(),
                "model_calls": self.model_logger.summary(),
                "budget": self.context.budget.to_dict(),
            }

        if self.context.safety_level == SafetyLevel.SUSPICIOUS:
            await self._emit(on_event, "safety_warning", {
                "level": "suspicious",
                "risk_type": self.context.safety_risk_type,
                "reason": self.context.safety_reason,
            })
            logger.warning(
                "Suspicious request detected (risk_type=%s): %s",
                self.context.safety_risk_type,
                self.context.safety_reason,
            )

        # 简单任务：直接用 Flash 回答
        if self.context.task_type in (TaskType.SIMPLE_QUERY, TaskType.EXPLANATION):
            return await self._handle_simple(message, on_event)

        # Phase 2: 风险分类
        await self._emit(on_event, "pipeline_stage", {"阶段": "风险评估", "状态": "进行中"})
        risk_result = classify_risk(message, self.context, self.model_logger)
        await self._emit(on_event, "pipeline_stage", {
            "阶段": "风险评估",
            "状态": "完成",
            "结果": f"{self.context.risk_level.value} (业务域: {', '.join(self.context.domains) or '通用'})",
        })

        # Phase 3: 仓库路由
        await self._emit(on_event, "pipeline_stage", {"阶段": "仓库路由", "状态": "进行中"})
        if self.repo_route.get("selected_repos"):
            repo_result = self.repo_route
            self.context.candidate_repos = repo_result.get("candidates", [])
            self.context.selected_repos = repo_result.get("selected_repos", [])[:3]
            self.context.overall_confidence = repo_result.get("confidence", 0.5)
            self.context.is_cross_repo = len(self.context.selected_repos) >= 2
            self.context.budget.current_repo_count = len(self.context.selected_repos)
        else:
            repo_result = route_repos(
                message,
                self.context,
                self.model_logger,
                self.available_repos,
            )
        await self._emit(on_event, "pipeline_stage", {
            "阶段": "仓库路由",
            "状态": "完成",
            "结果": f"选中: {', '.join(self.context.selected_repos)}",
        })

        # Phase 4: 代码搜索（使用工具执行器）
        if self.tools_executor and self.context.selected_repos:
            await self._emit(on_event, "pipeline_stage", {"阶段": "代码搜索", "状态": "进行中"})
            search_queries = build_search_query(message, self.context, self.model_logger)
            search_results = []

            for query in search_queries[:3]:
                if self.context.budget.search_exhausted:
                    await self._emit(on_event, "budget_warning", {
                        "警告": "搜索预算已耗尽",
                        "详情": self.context.budget.to_dict(),
                    })
                    break
                results = await self.tools_executor("search", query, self.context.selected_repos)
                search_results.extend(results or [])
                self.context.budget.record_search()

            # 排序结果
            if search_results:
                rank_result = rank_search_results(search_results, self.context, self.model_logger)

            await self._emit(on_event, "pipeline_stage", {
                "阶段": "代码搜索",
                "状态": "完成",
                "结果": f"找到 {len(self.context.related_files)} 个相关文件",
            })

        # Phase 5: 提取可疑点
        if self.context.related_files:
            await self._emit(on_event, "pipeline_stage", {"阶段": "可疑点提取", "状态": "进行中"})
            suspicious_result = extract_suspicious_points(self.context, self.model_logger)
            await self._emit(on_event, "pipeline_stage", {
                "阶段": "可疑点提取",
                "状态": "完成",
                "结果": f"发现 {len(self.context.suspicious_points)} 个可疑点",
            })

        # Phase 6: 上下文构建（为 Pro 准备输入）
        await self._emit(on_event, "pipeline_stage", {"阶段": "上下文整理", "状态": "进行中"})
        structured_ctx = build_context(self.context, self.model_logger)
        await self._emit(on_event, "pipeline_stage", {"阶段": "上下文整理", "状态": "完成"})

        # Phase 7: 根因分析（Pro）
        if self.context.task_type in (TaskType.BUG_ANALYSIS, TaskType.CODE_FIX):
            await self._emit(on_event, "pipeline_stage", {"阶段": "根因分析", "状态": "进行中", "模型": "深度模型"})
            root_cause_result = analyze_root_cause(message, self.context, self.model_logger)
            await self._emit(on_event, "pipeline_stage", {
                "阶段": "根因分析",
                "状态": "完成",
                "结果": self.context.root_cause or "未确定",
            })

        # Phase 8: 修复方案（如果用户意图是 fix）
        if self.context.user_intent == UserIntent.FIX:
            await self._emit(on_event, "pipeline_stage", {"阶段": "修复方案", "状态": "进行中", "模型": "深度模型"})
            fix_result = generate_fix_plan(self.context, self.model_logger)
            await self._emit(on_event, "pipeline_stage", {
                "阶段": "修复方案",
                "状态": "完成",
                "结果": f"{len(fix_result.get('fix_steps', []))} 个修复步骤",
            })

            # Phase 9: 生成补丁
            await self._emit(on_event, "pipeline_stage", {"阶段": "生成补丁", "状态": "进行中", "模型": "深度模型"})
            patch_result = generate_patch(self.context, self.model_logger)
            await self._emit(on_event, "pipeline_stage", {"阶段": "生成补丁", "状态": "完成"})

        # Phase 10: 生成总结
        await self._emit(on_event, "pipeline_stage", {"阶段": "生成报告", "状态": "进行中"})
        summary = generate_final_summary(message, self.context, self.model_logger)
        await self._emit(on_event, "pipeline_stage", {"阶段": "生成报告", "状态": "完成"})

        return {
            "summary": summary,
            "context": self.context.to_structured_context(),
            "model_calls": self.model_logger.summary(),
            "budget": self.context.budget.to_dict(),
        }

    async def _handle_simple(self, message: str, on_event: Optional[Callable]) -> dict:
        """简单任务：直接用 Flash 回答。"""
        record = ModelCallRecord(
            node="simple_response",
            selected_model=FAST_MODEL,
            reason="简单查询，直接使用快速模型回答",
        )
        self.model_logger.log(record)

        llm = get_llm(model_name=FAST_MODEL, temperature=0.3)
        response = llm.invoke(message)

        return {
            "summary": response.content,
            "context": self.context.to_structured_context(),
            "model_calls": self.model_logger.summary(),
            "budget": self.context.budget.to_dict(),
        }

    async def _emit(self, on_event: Optional[Callable], event_type: str, data: dict):
        """发送 SSE 事件。"""
        if on_event:
            # 附加模型路由信息
            if self.model_logger.records:
                latest = self.model_logger.records[-1]
                data["_model_info"] = latest.to_sse_event()["data"]
            await on_event(event_type, data)
