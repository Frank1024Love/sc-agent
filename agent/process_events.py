"""Versioned process events shared by live SSE and persisted history."""

from __future__ import annotations

import json
import logging
import os
import re
import time
import uuid
from collections.abc import Callable
from typing import Any, Optional

from agent.chat_history import save_execution_event, save_tool_artifact


logger = logging.getLogger(__name__)
PROCESS_EVENT_VERSION = 2
TOOL_OUTPUT_PREVIEW_CHARS = int(os.getenv("TOOL_OUTPUT_PREVIEW_CHARS", "800"))
TOOL_ARTIFACT_MAX_CHARS = int(os.getenv("TOOL_ARTIFACT_MAX_CHARS", "1000000"))
TOOL_ARGS_MAX_CHARS = int(os.getenv("TOOL_ARGS_MAX_CHARS", "12000"))
_SENSITIVE_KEY = re.compile(
    r"(^|_)(authorization|password|passwd|secret|token|cookie|api_?key|access_?key)($|_)",
    re.IGNORECASE,
)


def _sanitize_arg_value(value: Any, key: str = "") -> Any:
    if key and _SENSITIVE_KEY.search(key):
        return "[REDACTED]"
    if isinstance(value, dict):
        return {str(k): _sanitize_arg_value(v, str(k)) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_sanitize_arg_value(item) for item in value]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    text = str(value)
    return text if len(text) <= 2000 else text[:2000] + "…"


def sanitize_tool_args(args: Optional[dict]) -> dict:
    sanitized = _sanitize_arg_value(args or {})
    serialized = json.dumps(sanitized, ensure_ascii=False, default=str)
    limit = max(1, TOOL_ARGS_MAX_CHARS)
    if len(serialized) <= limit:
        return sanitized
    return {"_truncated": True, "preview": serialized[:limit] + "…"}


class ProcessEventStream:
    """Publish one canonical event to SSE and SQLite with stable run-local ordering."""

    def __init__(
        self,
        thread_id: str,
        run_id: str,
        emit_json: Callable[[str], None],
    ) -> None:
        self.thread_id = thread_id
        self.run_id = run_id
        self._emit_json = emit_json
        self._sequence = 0

    def publish(
        self,
        event_type: str,
        data: Optional[dict] = None,
        *,
        item_id: str = "",
        parent_id: str = "",
        status: str = "",
        persist: bool = True,
    ) -> dict:
        self._sequence += 1
        payload = dict(data or {})
        payload.pop("type", None)
        payload.pop("run_id", None)
        event = {
            "version": PROCESS_EVENT_VERSION,
            "event_id": f"{self.run_id}:{self._sequence}",
            "sequence": self._sequence,
            "thread_id": self.thread_id,
            "run_id": self.run_id,
            "type": event_type,
            "created_at": time.time(),
            **payload,
        }
        if item_id:
            event["item_id"] = item_id
        if parent_id:
            event["parent_id"] = parent_id
        if status:
            event["status"] = status
        serialized = json.dumps(event, ensure_ascii=False, default=str)
        self._emit_json(serialized)
        if persist:
            try:
                save_execution_event(
                    self.thread_id,
                    event_type,
                    serialized,
                    run_id=self.run_id,
                )
            except Exception:
                # Live progress and the final answer are the critical path.
                # A transient SQLite lock must not abort model execution.
                logger.exception("Failed to persist process event %s", event_type)
        return event

    def tool_start(
        self,
        name: str,
        args: Optional[dict],
        label: str,
        phase: str,
        *,
        item_id: str = "",
    ) -> str:
        stable_item_id = item_id or uuid.uuid4().hex
        self.publish(
            "tool_start",
            {
                "name": name,
                "args": sanitize_tool_args(args),
                "label": label,
                "phase": phase,
            },
            item_id=stable_item_id,
            status="running",
        )
        return stable_item_id

    def tool_end(
        self,
        name: str,
        output: str,
        phase: str,
        *,
        item_id: str,
        duration_ms: int = 0,
        attempts: int = 1,
        success: bool = True,
        execution_success: Optional[bool] = None,
        result_status: str = "",
        security_blocked: bool = False,
    ) -> dict:
        result = output if isinstance(output, str) else str(output)
        transport_success = success if execution_success is None else execution_success
        outcome = result_status or ("useful" if transport_success else "failed")
        artifact = None
        try:
            artifact = save_tool_artifact(
                self.thread_id,
                self.run_id,
                item_id,
                name,
                result,
                max_chars=TOOL_ARTIFACT_MAX_CHARS,
            )
        except Exception:
            # Full detail is an enhancement, not part of the answer's critical
            # path. Keep the preview flowing when SQLite is temporarily busy.
            logger.exception("Failed to persist tool artifact for %s", item_id)
        preview_limit = max(1, TOOL_OUTPUT_PREVIEW_CHARS)
        artifact_fields = {}
        if artifact:
            artifact_fields = {
                "detail_ref": artifact["detail_ref"],
                "artifact_truncated": artifact["artifact_truncated"],
            }
        return self.publish(
            "tool_end",
            {
                "name": name,
                "output": result[:preview_limit],
                "duration_ms": duration_ms,
                "retried": attempts > 1,
                "attempts": attempts,
                # Preserve the V2 contract: success means the tool executed.
                # result_status/useful report whether it produced usable data.
                "success": transport_success,
                "execution_success": transport_success,
                "result_status": outcome,
                "useful": outcome == "useful",
                "phase": phase,
                "result_size": len(result),
                "truncated": len(result) > preview_limit,
                **artifact_fields,
                **({"security_blocked": True} if security_blocked else {}),
            },
            item_id=item_id,
            status="done" if transport_success else "failed",
        )
