"""Gemini 工具 schema 与可视化参数回归测试。"""

import json

import pytest
from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage, ToolMessage
from langchain_core.tools import tool
from langchain_openai import ChatOpenAI

import agent.model_router as model_router
from agent.model_router import get_llm
from agent.tools_visualization import render_diagram


@pytest.fixture(autouse=True)
def _dummy_api_key(monkeypatch):
    monkeypatch.setattr(model_router, "API_KEY", "test-key")


@tool
def _dummy_tool(query: str) -> str:
    """测试工具。"""
    return query


def test_gemini_with_tools_keeps_model():
    llm = get_llm(model_name="google/gemini-3.8-flash", tools=[_dummy_tool])

    assert llm.model_name == "google/gemini-3.8-flash"


def test_gemini_without_tools_keeps_model():
    llm = get_llm(model_name="google/gemini-3.8-flash")

    assert llm.model_name == "google/gemini-3.8-flash"


def test_non_gemini_with_tools_keeps_model():
    llm = get_llm(model_name="alibaba/glm-5.3-flash", tools=[_dummy_tool])

    assert llm.model_name == "alibaba/glm-5.3-flash"


def test_stream_tool_calls_preserve_independent_thought_signatures():
    chunk = model_router._oai_base._convert_delta_to_message_chunk({
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {
                "index": 0,
                "id": "call_1",
                "type": "function",
                "function": {"name": "first", "arguments": "{}"},
                "thought_signature": "signature-1",
            },
            {
                "index": 1,
                "id": "call_2",
                "type": "function",
                "function": {"name": "second", "arguments": "{}"},
                "thought_signature": "signature-2",
            },
        ],
    }, AIMessageChunk)

    assert chunk.additional_kwargs[model_router.MOAI_THOUGHT_SIGNATURES_KEY] == {
        "call_1": "signature-1",
        "call_2": "signature-2",
    }


def test_non_stream_tool_call_preserves_thought_signature():
    message = model_router._oai_base._convert_dict_to_message({
        "role": "assistant",
        "content": None,
        "tool_calls": [{
            "id": "call_1",
            "type": "function",
            "function": {"name": "first", "arguments": "{}"},
            "thought_signature": "signature-1",
        }],
    })

    assert message.additional_kwargs[model_router.MOAI_THOUGHT_SIGNATURES_KEY] == {
        "call_1": "signature-1",
    }


def _tool_round_messages(signature: str):
    return [
        HumanMessage(content="run the tool"),
        AIMessage(
            content="",
            tool_calls=[{
                "name": "first",
                "args": {},
                "id": "call_1",
                "type": "tool_call",
            }],
            additional_kwargs={
                model_router.MOAI_THOUGHT_SIGNATURES_KEY: {"call_1": signature},
            },
        ),
        ToolMessage(content="ok", tool_call_id="call_1"),
    ]


def test_gemini_request_restores_thought_signature():
    llm = model_router.ReasoningChatOpenAI(
        model="google/gemini-3.8-flash", api_key="test-key"
    )

    payload = llm._get_request_payload(_tool_round_messages("signature-1"))

    assert payload["messages"][1]["tool_calls"][0]["thought_signature"] == "signature-1"


def test_non_gemini_request_does_not_send_thought_signature():
    llm = model_router.ReasoningChatOpenAI(
        model="alibaba/glm-5.3-flash", api_key="test-key"
    )

    payload = llm._get_request_payload(_tool_round_messages("signature-1"))

    assert "thought_signature" not in payload["messages"][1]["tool_calls"][0]


def test_missing_or_null_thought_signature_is_ignored():
    message = model_router._oai_base._convert_dict_to_message({
        "role": "assistant",
        "content": None,
        "tool_calls": [{
            "id": "call_1",
            "type": "function",
            "function": {"name": "first", "arguments": "{}"},
            "thought_signature": None,
        }],
    })

    assert model_router.MOAI_THOUGHT_SIGNATURES_KEY not in message.additional_kwargs


def test_gemini_multi_tool_round_trip_restores_each_signature():
    assistant = model_router._oai_base._convert_dict_to_message({
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": "call_1",
                "type": "function",
                "function": {"name": "first", "arguments": "{}"},
                "thought_signature": "signature-1",
            },
            {
                "id": "call_2",
                "type": "function",
                "function": {"name": "second", "arguments": "{}"},
                "thought_signature": "signature-2",
            },
        ],
    })
    llm = model_router.ReasoningChatOpenAI(
        model="google/gemini-3.8-flash", api_key="test-key"
    )

    payload = llm._get_request_payload([
        HumanMessage(content="run both tools"),
        assistant,
        ToolMessage(content="first ok", tool_call_id="call_1"),
        ToolMessage(content="second ok", tool_call_id="call_2"),
    ])

    assert [
        tool_call["thought_signature"]
        for tool_call in payload["messages"][1]["tool_calls"]
    ] == ["signature-1", "signature-2"]


def test_render_diagram_schema_has_no_array_params():
    schema = ChatOpenAI(model="x", api_key="k").bind_tools([render_diagram]).kwargs["tools"][0]

    assert "array" not in json.dumps(schema)
    params = schema["function"]["parameters"]["properties"]
    assert params["nodes"]["type"] == "string"
    assert params["edges"]["type"] == "string"


def test_render_diagram_accepts_json_string_inputs():
    nodes = [{"id": "a", "label": "服务A"}, {"id": "b", "label": "服务B"}]
    edges = [{"from": "a", "to": "b", "label": "调用"}]

    result = json.loads(render_diagram.invoke({
        "kind": "flow",
        "title": "调用关系",
        "nodes": json.dumps(nodes, ensure_ascii=False),
        "edges": json.dumps(edges, ensure_ascii=False),
    }))

    assert result["ok"] is True
    assert [n["id"] for n in result["nodes"]] == ["a", "b"]
    assert result["edges"][0]["from"] == "a"


def test_render_diagram_rejects_invalid_json_string():
    result = json.loads(render_diagram.invoke({
        "kind": "flow",
        "title": "调用关系",
        "nodes": "not-json",
        "edges": "[]",
    }))

    assert result["ok"] is False
    assert "nodes" in result["error"]
