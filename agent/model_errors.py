"""Safe classification of OpenAI-compatible gateway error chunks."""

from __future__ import annotations

import re
from typing import Any


_SAFE_TRACE_ID = re.compile(r"[^a-zA-Z0-9._:-]")


class ModelGatewayResponseError(ValueError):
    """The gateway returned an error payload instead of model choices."""

    def __init__(self, code: str, trace_id: str = "") -> None:
        self.code = code or "unknown"
        self.trace_id = _SAFE_TRACE_ID.sub("", trace_id or "")[:128]
        detail = f" (trace_id={self.trace_id})" if self.trace_id else ""
        super().__init__(f"Model gateway rejected the request: code={self.code}{detail}")


class ModelQuotaExceededError(ModelGatewayResponseError):
    """The model's token-throughput allocation is temporarily exhausted."""


def raise_for_gateway_chunk(chunk: Any) -> None:
    """Raise a typed, sanitized error for non-standard MOAI error chunks.

    A normal OpenAI streaming usage chunk may contain ``choices=[]``. MOAI
    throttling instead returns ``code=632`` and ``choices=null``; LangChain
    otherwise converts that payload into an empty text chunk and hides the
    actionable error code from the caller.
    """
    if not isinstance(chunk, dict):
        model_dump = getattr(chunk, "model_dump", None)
        if not callable(model_dump):
            return
        chunk = model_dump()
        if not isinstance(chunk, dict):
            return

    code_value = chunk.get("code")
    code = str(code_value) if code_value is not None else "unknown"
    choices_are_null = "choices" in chunk and chunk.get("choices") is None
    rejected = code_value is not None and code not in {"0", "200"}
    if not rejected and not choices_are_null:
        return

    raw_message = str(chunk.get("message") or "").lower()
    trace_id = str(
        chunk.get("trace_id")
        or chunk.get("traceId")
        or chunk.get("request_id")
        or chunk.get("requestId")
        or ""
    )
    if code == "632" or "insufficient_quota" in raw_message:
        raise ModelQuotaExceededError(code=code, trace_id=trace_id)
    raise ModelGatewayResponseError(code=code, trace_id=trace_id)
