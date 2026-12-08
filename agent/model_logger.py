"""模型调用日志 — 记录每次模型调用的选择原因和结果。"""

import logging
import time
from dataclasses import dataclass, field
from typing import Optional

logger = logging.getLogger("agent.model_logger")


@dataclass
class ModelCallRecord:
    node: str
    selected_model: str
    reason: str
    risk_level: str = "low"
    confidence: float = 1.0
    fallback_to_pro: bool = False
    previous_model: Optional[str] = None
    previous_confidence: Optional[float] = None
    duration_ms: Optional[float] = None
    timestamp: float = field(default_factory=time.time)

    def to_dict(self) -> dict:
        d = {
            "节点": self.node,
            "模型": self.selected_model,
            "原因": self.reason,
            "风险等级": self.risk_level,
            "置信度": self.confidence,
        }
        if self.fallback_to_pro:
            d["升级到Pro"] = True
            if self.previous_model:
                d["原模型"] = self.previous_model
            if self.previous_confidence is not None:
                d["原置信度"] = self.previous_confidence
        if self.duration_ms is not None:
            d["耗时ms"] = round(self.duration_ms, 1)
        return d

    def to_sse_event(self) -> dict:
        """生成 SSE 事件数据（前端展示用）。"""
        return {
            "type": "model_route",
            "data": {
                "node": self.node,
                "model": _model_display_name(self.selected_model),
                "reason": self.reason,
                "risk_level": self.risk_level,
                "confidence": self.confidence,
                "fallback": self.fallback_to_pro,
            },
        }


def _model_display_name(model: str) -> str:
    """模型名转中文显示名。"""
    if "flash" in model.lower():
        return "快速模型"
    if "pro" in model.lower():
        return "深度模型"
    return model


class ModelCallLogger:
    """收集一次 Pipeline 执行的所有模型调用记录。"""

    def __init__(self):
        self.records: list[ModelCallRecord] = []

    def log(self, record: ModelCallRecord):
        self.records.append(record)
        logger.info(
            "模型调用: node=%s model=%s reason=%s confidence=%.2f",
            record.node, record.selected_model, record.reason, record.confidence,
        )

    def summary(self) -> dict:
        """生成调用统计摘要。"""
        if not self.records:
            return {"total_calls": 0}

        pro_calls = [r for r in self.records if "pro" in r.selected_model.lower()]
        flash_calls = [r for r in self.records if "flash" in r.selected_model.lower()]
        fallbacks = [r for r in self.records if r.fallback_to_pro]

        return {
            "总调用次数": len(self.records),
            "Pro调用": len(pro_calls),
            "Flash调用": len(flash_calls),
            "升级次数": len(fallbacks),
            "各节点": [r.to_dict() for r in self.records],
        }
