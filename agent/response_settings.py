"""Execution settings independent of the model's display name."""

from dataclasses import dataclass
import os


@dataclass(frozen=True)
class ResponseSettings:
    thinking: bool
    max_tokens: int
    evidence_chars: int
    recovery_rounds: int


def response_settings(depth: str, complexity: str) -> ResponseSettings:
    deep = depth == "deep"
    return ResponseSettings(
        thinking=deep or complexity == "complex",
        max_tokens=16384 if deep else 8000,
        evidence_chars=max(8000, int(os.getenv(
            "SYNTHESIS_EVIDENCE_MAX_CHARS_DEEP" if deep else "SYNTHESIS_EVIDENCE_MAX_CHARS",
            "96000" if deep else "56000",
        ))),
        recovery_rounds=3 if deep else 2,
    )


def runtime_model_info(llm, requested_model: str) -> dict:
    """Report the bound client's model and parameters after compatibility routing."""
    client = getattr(llm, "bound", llm)
    actual = getattr(client, "model_name", requested_model)
    return {
        "requested_model_id": requested_model,
        "model_id": actual,
        "model": actual,
        "model_changed": actual != requested_model,
        "enable_thinking": (getattr(client, "extra_body", None) or {}).get("enable_thinking"),
        "max_tokens": getattr(client, "max_tokens", None),
    }
