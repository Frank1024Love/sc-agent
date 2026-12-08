"""Regression tests for MOAI error chunks hidden by OpenAI-compatible streaming."""

import importlib.util
import sys
from pathlib import Path


SOURCE = Path(__file__).resolve().parents[1] / "agent" / "model_errors.py"
SPEC = importlib.util.spec_from_file_location("model_errors_under_test", SOURCE)
assert SPEC and SPEC.loader
MODULE = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = MODULE
SPEC.loader.exec_module(MODULE)


def test_flash_tpm_throttle_is_classified_without_leaking_gateway_message():
    try:
        MODULE.raise_for_gateway_chunk({
            "code": 632,
            "message": "Throttling.AllocationQuota: insufficient_quota SECRET",
            "trace_id": "trace-123",
            "choices": None,
        })
    except MODULE.ModelQuotaExceededError as exc:
        assert exc.code == "632"
        assert exc.trace_id == "trace-123"
        assert "SECRET" not in str(exc)
    else:
        raise AssertionError("expected quota error")


def test_normal_empty_choices_chunk_is_not_mistaken_for_an_error():
    MODULE.raise_for_gateway_chunk({"choices": [], "usage": {"total_tokens": 1}})


def test_null_choices_without_code_is_still_rejected_as_gateway_error():
    try:
        MODULE.raise_for_gateway_chunk({"choices": None, "trace_id": "trace/unsafe value"})
    except MODULE.ModelGatewayResponseError as exc:
        assert exc.code == "unknown"
        assert exc.trace_id == "traceunsafevalue"
    else:
        raise AssertionError("expected gateway error")


def test_pydantic_style_chunk_is_inspected_before_langchain_conversion():
    class Chunk:
        def model_dump(self):
            return {"code": "632", "choices": None, "traceId": "trace-456"}

    try:
        MODULE.raise_for_gateway_chunk(Chunk())
    except MODULE.ModelQuotaExceededError as exc:
        assert exc.trace_id == "trace-456"
    else:
        raise AssertionError("expected quota error")


if __name__ == "__main__":
    test_flash_tpm_throttle_is_classified_without_leaking_gateway_message()
    test_normal_empty_choices_chunk_is_not_mistaken_for_an_error()
    test_null_choices_without_code_is_still_rejected_as_gateway_error()
    test_pydantic_style_chunk_is_inspected_before_langchain_conversion()
    print("model gateway error tests passed")
