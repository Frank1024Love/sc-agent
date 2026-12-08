"""统一模型路由 — selectModel 实现。

所有 Agent 节点调用模型前都必须经过 selectModel。
根据节点类型、风险等级、置信度、搜索状态等信号动态选择模型。

默认使用 fast 模型，仅在满足升级条件时切换到 strong 模型。
strong 与 fast 默认均使用 Gemini 3.8 Flash；深入模式通过推理配置和证据预算区分。
"""

import os
import time
from dataclasses import dataclass
from enum import Enum
from typing import Any, Optional

from langchain_openai import ChatOpenAI
from langchain_core.messages import AIMessage

import langchain_openai.chat_models.base as _oai_base

from agent.pipeline_state import ModelRouteInput, RiskLevel, HIGH_RISK_DOMAINS
from agent.model_logger import ModelCallRecord, ModelCallLogger
from agent.model_errors import raise_for_gateway_chunk

# ─── Patch: 保留 MOAI 扩展响应字段 ─────────────────────────────────────────────

_orig_convert_delta = _oai_base._convert_delta_to_message_chunk
_orig_convert_dict = _oai_base._convert_dict_to_message

MOAI_THOUGHT_SIGNATURES_KEY = "_moai_thought_signatures"


def _extract_thought_signatures(raw_tool_calls) -> dict[str, str]:
    """Keep Gemini signatures outside LangChain's normalized tool-call shape."""
    signatures = {}
    for index, tool_call in enumerate(raw_tool_calls or []):
        if not isinstance(tool_call, dict):
            continue
        signature = tool_call.get("thought_signature")
        if not isinstance(signature, str) or not signature:
            continue
        call_id = tool_call.get("id")
        key = str(call_id) if call_id else f"index:{tool_call.get('index', index)}"
        signatures[key] = signature
    return signatures


def _preserve_thought_signatures(message, raw_tool_calls):
    signatures = _extract_thought_signatures(raw_tool_calls)
    if signatures:
        message.additional_kwargs[MOAI_THOUGHT_SIGNATURES_KEY] = signatures
    return message


def _patched_convert_delta(raw_delta, default_class):
    chunk = _orig_convert_delta(raw_delta, default_class)
    rc = raw_delta.get("reasoning_content")
    if rc:
        chunk.additional_kwargs["reasoning_content"] = rc
    return _preserve_thought_signatures(chunk, raw_delta.get("tool_calls"))


def _patched_convert_dict(raw_message):
    message = _orig_convert_dict(raw_message)
    return _preserve_thought_signatures(message, raw_message.get("tool_calls"))


_oai_base._convert_delta_to_message_chunk = _patched_convert_delta
_oai_base._convert_dict_to_message = _patched_convert_dict


def _is_gemini_model(model_name: Any) -> bool:
    return str(model_name or "").lower().startswith("google/gemini-")


def _restore_gemini_thought_signatures(message: AIMessage, message_dict: dict) -> None:
    signatures = message.additional_kwargs.get(MOAI_THOUGHT_SIGNATURES_KEY)
    if not isinstance(signatures, dict):
        return
    for index, tool_call in enumerate(message_dict.get("tool_calls") or []):
        call_id = tool_call.get("id")
        signature = signatures.get(str(call_id)) if call_id else None
        signature = signature or signatures.get(f"index:{index}")
        if isinstance(signature, str) and signature:
            tool_call["thought_signature"] = signature


def _merge_system_messages(messages: list) -> None:
    """把多条 system 消息合并进第一条（就地修改 payload 消息列表）。

    MOAI 网关转发 Gemini 时会静默丢弃请求中的 system 消息（Gemini 原生只有
    单条 system instruction），导致风格/深度指令和证据上下文全部丢失。
    合并对 DeepSeek/GLM 等模型语义等价，因此对所有模型统一生效。
    含非纯文本 content 的 system 消息不参与合并，保持原有行为。
    """
    system_indexes = [
        index for index, msg in enumerate(messages)
        if isinstance(msg, dict) and msg.get("role") == "system"
    ]
    if len(system_indexes) < 2:
        return
    contents = []
    for index in system_indexes:
        content = messages[index].get("content")
        if not isinstance(content, str):
            return
        contents.append(content)
    merged = "\n\n".join(part for part in contents if part.strip())
    drop = set(system_indexes[1:])
    messages[:] = [
        msg for index, msg in enumerate(messages) if index not in drop
    ]
    for msg in messages:
        if isinstance(msg, dict) and msg.get("role") == "system":
            msg["content"] = merged
            break


class ReasoningChatOpenAI(ChatOpenAI):
    """ChatOpenAI subclass that preserves MOAI reasoning and Gemini signatures."""

    def _convert_chunk_to_generation_chunk(self, chunk, *args, **kwargs):
        # MOAI may return an HTTP-200 error object with choices=null. Inspect
        # the original object before LangChain turns it into an empty chunk.
        raise_for_gateway_chunk(chunk)
        return super()._convert_chunk_to_generation_chunk(chunk, *args, **kwargs)

    def _get_request_payload(self, input_: Any, *, stop=None, **kwargs):
        payload = super()._get_request_payload(input_, stop=stop, **kwargs)
        # 新版 langchain-openai 会把 max_tokens 序列化成 max_completion_tokens，
        # 但 moai 网关（无论是普通 /api/v1 还是 /moai/agent/v1）只认 max_tokens。
        # 这里统一转回 max_tokens，否则网关会忽略该参数并按默认上限提前截断输出。
        max_completion_tokens = payload.pop("max_completion_tokens", None)
        if max_completion_tokens is not None and "max_tokens" not in payload:
            payload["max_tokens"] = max_completion_tokens
        messages = payload.get("messages", [])
        src_messages = self._convert_input(input_).to_messages() if hasattr(self, '_convert_input') else []
        for src, msg_dict in zip(src_messages, messages):
            if isinstance(src, AIMessage) and msg_dict.get("role") == "assistant":
                if src.additional_kwargs.get("reasoning_content"):
                    msg_dict["reasoning_content"] = src.additional_kwargs["reasoning_content"]
                if _is_gemini_model(self.model_name):
                    _restore_gemini_thought_signatures(src, msg_dict)
        _merge_system_messages(messages)
        return payload

    def _uses_moai_agent_api(self) -> bool:
        base_url = str(getattr(self, "openai_api_base", "") or "")
        return "/moai/agent/" in base_url


# ─── 模型配置 ─────────────────────────────────────────────────────────────────

# 两个阶段可独立配置，默认统一使用 Gemini 3.8 Flash。
STRONG_MODEL = os.getenv("LLM_MODEL", "google/gemini-3.8-flash")
FAST_MODEL = os.getenv("LLM_MODEL_FAST", "google/gemini-3.8-flash")
BASE_URL = os.getenv("LLM_BASE_URL", "http://api-moai.momo.com/api/v1")
BASE_URL_STRONG = os.getenv("LLM_BASE_URL_STRONG", "http://api-moai.momo.com/api/v1")
API_KEY = os.getenv("OPENAI_API_KEY", "")
VISION_MODEL = os.getenv("VISION_MODEL", "google/gemini-3.8-flash")
DIRECT_VISION_MODEL = os.getenv("DIRECT_VISION_MODEL", "google/gemini-3.8-flash")
VISION_FALLBACK_MODEL = os.getenv("VISION_MODEL_FALLBACK", "google/gemini-3.8-flash")
VISION_BASE_URL = os.getenv("VISION_BASE_URL", "http://api-moai.momo.com/api/v1")
VISION_API_KEY = os.getenv("VISION_API_KEY", "")
VISION_X_API_KEY = os.getenv("VISION_X_API_KEY") or API_KEY
MAX_OUTPUT_TOKENS = int(os.getenv("LLM_MAX_TOKENS", "16384"))

# 必须使用 Pro 的节点
_PRO_REQUIRED_NODES = frozenset([
    "root_cause_analyze",
    "fix_plan",
    "patch_generate",
    "test_failure_analyze",
])


class ModelStage(str, Enum):
    """Stable model-routing stages used by the interactive evidence pipeline."""

    INTENT = "intent"
    RETRIEVAL_PLAN = "retrieval_plan"
    RETRIEVAL_EXECUTE = "retrieval_execute"
    EVIDENCE_COMPRESS = "evidence_compress"
    SYNTHESIS = "synthesis"
    CONFLICT_RESOLUTION = "conflict_resolution"
    GROUNDING_REVIEW = "grounding_review"


@dataclass(frozen=True)
class StageRouteInput:
    """Observable runtime signals for one pipeline stage.

    Keeping these signals separate from the user's raw prompt makes routing
    decisions explainable and suitable for offline evaluation.
    """

    stage: ModelStage
    complexity: str = "moderate"
    source_count: int = 0
    evidence_conflicts: int = 0
    missing_required_evidence: bool = False
    tool_failures: int = 0
    context_tokens: int = 0
    is_cross_repo: bool = False
    is_production_issue: bool = False
    user_requested_depth: str = "normal"


def select_stage_model(
    route_input: StageRouteInput,
    logger: Optional[ModelCallLogger] = None,
) -> tuple[str, str]:
    """Route each evidence-pipeline stage independently.

    Cheap, bounded classification and context work stays on the fast model.
    Strong-model escalation is driven by conflicts, production risk and the
    amount of evidence that must be reconciled, not merely prompt length.
    """
    stage = route_input.stage
    model = FAST_MODEL
    reason = f"{stage.value} 属于结构化、可验证的快速阶段"

    if route_input.user_requested_depth == "deep" and stage in {
        ModelStage.RETRIEVAL_EXECUTE, ModelStage.SYNTHESIS,
    }:
        model = STRONG_MODEL
        reason = "用户选择深入分析，启用深度阶段配置"
    elif stage == ModelStage.CONFLICT_RESOLUTION:
        model = STRONG_MODEL
        reason = "证据冲突消解需要深度推理"
    elif route_input.evidence_conflicts > 0:
        model = STRONG_MODEL
        reason = f"存在 {route_input.evidence_conflicts} 处证据冲突"
    elif stage == ModelStage.GROUNDING_REVIEW:
        reason = "最终事实校验是结构化证据映射，默认使用快速模型"
    elif stage == ModelStage.RETRIEVAL_EXECUTE and route_input.complexity == "complex":
        model = STRONG_MODEL
        reason = "复杂代码与配置分析需要深度模型规划跨文件调用链，减少碎片化和重复检索"
    elif route_input.is_production_issue and stage in {
        ModelStage.RETRIEVAL_PLAN,
        ModelStage.RETRIEVAL_EXECUTE,
        ModelStage.SYNTHESIS,
    }:
        model = STRONG_MODEL
        reason = "线上问题的检索和结论需要深度模型"
    elif route_input.is_cross_repo and stage in {
        ModelStage.RETRIEVAL_PLAN,
        ModelStage.SYNTHESIS,
    }:
        model = STRONG_MODEL
        reason = "跨仓库证据规划或汇总需要深度模型"
    elif stage == ModelStage.SYNTHESIS and route_input.complexity == "complex":
        model = STRONG_MODEL
        reason = "复杂任务最终结论使用深度模型"
    elif (
        stage == ModelStage.SYNTHESIS
        and route_input.complexity == "moderate"
        and route_input.source_count > 0
    ):
        model = STRONG_MODEL
        reason = "工具型中等任务的最终答案优先准确性，使用深度模型综合代码与配置"
    elif stage == ModelStage.SYNTHESIS and route_input.source_count >= 3:
        model = STRONG_MODEL
        reason = f"需要综合 {route_input.source_count} 类数据源"
    elif stage == ModelStage.SYNTHESIS and route_input.missing_required_evidence:
        model = STRONG_MODEL
        reason = "最终回答仍有证据缺口，需要深度模型执行受限综合"
    elif route_input.context_tokens >= 64_000 and stage in {
        ModelStage.RETRIEVAL_PLAN,
        ModelStage.SYNTHESIS,
    }:
        model = STRONG_MODEL
        reason = f"上下文约 {route_input.context_tokens} tokens，需要深度模型综合"
    elif route_input.tool_failures >= 2 and stage == ModelStage.SYNTHESIS:
        model = STRONG_MODEL
        reason = "多个数据源调用失败，需要基于不完整证据谨慎总结"

    if logger:
        logger.log(ModelCallRecord(
            node=stage.value,
            selected_model=model,
            reason=reason,
            confidence=1.0 if model == FAST_MODEL else 0.7,
            fallback_to_pro=model == STRONG_MODEL,
            previous_model=FAST_MODEL if model == STRONG_MODEL else None,
        ))
    return model, reason

# ─── selectModel 核心路由 ─────────────────────────────────────────────────────


def select_model(route_input: ModelRouteInput, logger: Optional[ModelCallLogger] = None) -> tuple[str, str]:
    """统一模型选择函数。返回 (model_name, reason)。

    路由规则（按优先级）：
    1. 特定节点强制 Pro
    2. 需要代码修改 → Pro
    3. 验证失败 → Pro
    4. 高风险等级 → Pro
    5. 跨仓库 → Pro
    6. 线上问题 → Pro
    7. 置信度 < 0.75 → Pro
    8. 仓库数 >= 2 → Pro
    9. 候选文件 > 15 → Pro
    10. 搜索次数 > 6 → Pro
    11. 高风险业务域 → Pro
    12. 其他 → Flash
    """
    model = FAST_MODEL
    reason = "默认使用快速模型"

    # Rule 1: 特定节点
    if route_input.node in _PRO_REQUIRED_NODES:
        model = STRONG_MODEL
        reason = f"节点 {route_input.node} 需要深度推理能力"

    # Rule 2: 代码修改
    elif route_input.needs_code_change:
        model = STRONG_MODEL
        reason = "涉及代码修改，需要深度模型保证准确性"

    # Rule 3: 验证失败
    elif route_input.verification_failed:
        model = STRONG_MODEL
        reason = "验证失败后的二次分析需要深度模型"

    # Rule 4: 高风险
    elif route_input.risk_level == RiskLevel.HIGH:
        model = STRONG_MODEL
        reason = "高风险任务，使用深度模型"

    # Rule 5: 跨仓库
    elif route_input.is_cross_repo:
        model = STRONG_MODEL
        reason = "跨仓库调用链分析需要深度模型"

    # Rule 6: 线上问题
    elif route_input.is_production_issue:
        model = STRONG_MODEL
        reason = "线上问题需要深度模型确保准确"

    # Rule 7: 低置信度
    elif route_input.confidence < 0.75:
        model = STRONG_MODEL
        reason = f"置信度 {route_input.confidence:.2f} 低于阈值，升级到深度模型"

    # Rule 8: 多仓库
    elif route_input.repo_count >= 2:
        model = STRONG_MODEL
        reason = f"涉及 {route_input.repo_count} 个仓库，需要深度模型"

    # Rule 9: 候选文件过多
    elif route_input.candidate_file_count > 15:
        model = STRONG_MODEL
        reason = f"候选文件 {route_input.candidate_file_count} 个超过阈值"

    # Rule 10: 搜索次数过多
    elif route_input.search_count > 6:
        model = STRONG_MODEL
        reason = f"搜索 {route_input.search_count} 次仍未定位，升级深度模型"

    # Rule 11: 高风险业务域
    elif set(route_input.domains) & HIGH_RISK_DOMAINS:
        matched = set(route_input.domains) & HIGH_RISK_DOMAINS
        model = STRONG_MODEL
        reason = f"涉及高风险业务域: {', '.join(matched)}"

    # 记录日志
    if logger:
        is_fallback = (model == STRONG_MODEL and route_input.node not in _PRO_REQUIRED_NODES)
        record = ModelCallRecord(
            node=route_input.node,
            selected_model=model,
            reason=reason,
            risk_level=route_input.risk_level.value,
            confidence=route_input.confidence,
            fallback_to_pro=is_fallback,
            previous_model=FAST_MODEL if is_fallback else None,
            previous_confidence=route_input.confidence if is_fallback else None,
        )
        logger.log(record)

    return model, reason


def get_llm(
    model_name: Optional[str] = None,
    phase: str = "execute",
    tools: Optional[list] = None,
    temperature: float = 0,
    complexity: str = "complex",
    max_tokens: Optional[int] = None,
    enable_thinking: Optional[bool] = None,
) -> ChatOpenAI:
    """获取 LLM 实例。

    优先使用 model_name（由 selectModel 指定）。
    如果未指定，按 complexity 回退到旧逻辑（兼容现有代码）。
    根据模型用途选择对应的 base_url。文本模型保持既有接口，视觉模型使用
    get_vision_llm 显式走 MOAI Agent 接口，禁止通过模型名猜测接口。
    """
    if model_name is None:
        if complexity == "simple":
            model_name = FAST_MODEL
        elif phase in ("plan", "summarize"):
            model_name = STRONG_MODEL
        else:
            model_name = FAST_MODEL

    base_url = BASE_URL_STRONG if model_name == STRONG_MODEL else BASE_URL

    llm_kwargs = {
        "model": model_name,
        "base_url": base_url,
        "api_key": API_KEY,
        "temperature": temperature,
        "max_tokens": max_tokens or MAX_OUTPUT_TOKENS,
    }
    if enable_thinking is not None:
        llm_kwargs["extra_body"] = {"enable_thinking": enable_thinking}

    llm = ReasoningChatOpenAI(
        **llm_kwargs,
    )
    if tools:
        llm = llm.bind_tools(tools)
    return llm


def _get_vision_model(model_name: str, temperature: float, max_tokens: int) -> ChatOpenAI:
    """使用 MOAI 多模态接口创建视觉模型实例。"""
    if not VISION_API_KEY:
        raise ValueError("VISION_API_KEY 未配置")
    if not VISION_X_API_KEY:
        raise ValueError("VISION_X_API_KEY 和 OPENAI_API_KEY 均未配置")
    return ReasoningChatOpenAI(
        model=model_name,
        base_url=VISION_BASE_URL,
        api_key=VISION_API_KEY,
        default_headers={"x-api-key": f"Bearer {VISION_X_API_KEY}"},
        temperature=temperature,
        max_tokens=max_tokens,
        extra_body={"enable_thinking": False},
    )


def get_vision_llm(temperature: float = 0, max_tokens: int = 4096) -> ChatOpenAI:
    """获取视觉事实提取模型。"""
    return _get_vision_model(VISION_MODEL, temperature, max_tokens)


def get_direct_vision_llm(temperature: float = 0, max_tokens: int = 4096) -> ChatOpenAI:
    """获取面向纯视觉问答的模型。"""
    return _get_vision_model(DIRECT_VISION_MODEL, temperature, max_tokens)


def get_vision_fallback_llm(temperature: float = 0, max_tokens: int = 4096) -> Optional[ChatOpenAI]:
    """视觉降级模型（主视觉模型失败时兜底）。"""
    if not VISION_FALLBACK_MODEL:
        return None
    return _get_vision_model(VISION_FALLBACK_MODEL, temperature, max_tokens)


def get_fallback_llm(tools: Optional[list] = None) -> Optional[ChatOpenAI]:
    """Fallback LLM（主模型失败时降级）。"""
    fallback = os.getenv("LLM_MODEL_FALLBACK", "alibaba_alt_1/deepseek-v4-flash-0731")
    if not fallback:
        return None
    base_url = BASE_URL_STRONG if fallback == STRONG_MODEL else BASE_URL
    llm = ReasoningChatOpenAI(
        model=fallback,
        base_url=base_url,
        api_key=API_KEY,
        temperature=0,
        max_tokens=MAX_OUTPUT_TOKENS,
        extra_body={"enable_thinking": False},
    )
    if tools:
        llm = llm.bind_tools(tools)
    return llm


def detect_complexity(messages) -> str:
    """从消息列表推断任务复杂度（兼容 graph.py 调用）。

    Returns 'simple' or 'complex'.
    """
    import re
    _COMPLEX_RE = re.compile(
        r'(分析|排查|bug|error|故障|根因|调用链|跨仓库|修复|重构|架构|性能|安全|权限|支付|并发)',
        re.IGNORECASE,
    )
    for msg in reversed(messages):
        content = getattr(msg, 'content', '') or ''
        if isinstance(content, list):
            content = ' '.join(str(c.get('text', '')) if isinstance(c, dict) else str(c) for c in content)
        if not content:
            continue
        if len(content) >= 80 or _COMPLEX_RE.search(content):
            return "complex"
        break
    return "simple"


def get_model_info() -> dict:
    """返回当前模型配置（用于 /models 端点）。"""
    return {
        "strong": {"model": STRONG_MODEL, "base_url": BASE_URL_STRONG[:40] + "..."},
        "fast": {"model": FAST_MODEL, "base_url": BASE_URL[:40] + "..."},
        "vision": {"model": VISION_MODEL, "base_url": VISION_BASE_URL[:40] + "..."},
        "vision_direct": {"model": DIRECT_VISION_MODEL, "base_url": VISION_BASE_URL[:40] + "..."},
        "vision_fallback": {"model": VISION_FALLBACK_MODEL, "base_url": VISION_BASE_URL[:40] + "..."},
        "routing": "Strong/Fast 默认均为 Gemini 3.8 Flash；深入模式启用推理并增加证据与补查预算",
        "pro_nodes": list(_PRO_REQUIRED_NODES),
        "high_risk_domains": list(HIGH_RISK_DOMAINS),
    }
