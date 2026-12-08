"""Focused regression tests for multimodal attachment safety and routing."""

import ast
import importlib.util
import json
import os
import sqlite3
import tempfile
from pathlib import Path
from urllib.parse import urlparse


VISION_SOURCE = Path(__file__).resolve().parents[1] / "agent" / "vision.py"
SERVER_SOURCE = Path(__file__).resolve().parents[1] / "server.py"
CHAT_HISTORY_SOURCE = Path(__file__).resolve().parents[1] / "agent" / "chat_history.py"
FUNCTIONS = {
    "_normalize_attachment",
    "validate_image_attachments",
    "_content_to_text",
    "_extract_json",
    "format_direct_vision_context",
    "is_pure_visual_question",
}


def load_vision_guards():
    tree = ast.parse(VISION_SOURCE.read_text())
    selected = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name in FUNCTIONS]
    namespace = {
        "Any": object,
        "VISION_ALLOWED_IMAGE_HOSTS": frozenset({"projectx.momocdn.com"}),
        "VISION_MAX_IMAGES": 20,
        "json": json,
        "urlparse": urlparse,
    }
    future_annotations = ast.ImportFrom(
        module="__future__",
        names=[ast.alias(name="annotations")],
        level=0,
    )
    selected_module = ast.fix_missing_locations(
        ast.Module(body=[future_annotations, *selected], type_ignores=[])
    )
    exec(
        compile(selected_module, str(VISION_SOURCE), "exec"),
        namespace,
    )
    return namespace


def load_server_guards():
    tree = ast.parse(SERVER_SOURCE.read_text())
    selected = [
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "_is_expected_solution_result"
    ]
    namespace = {}
    exec(compile(ast.Module(body=selected, type_ignores=[]), str(SERVER_SOURCE), "exec"), namespace)
    return namespace


def test_attachment_guard_accepts_only_whitelisted_https_images():
    guards = load_vision_guards()
    validate = guards["validate_image_attachments"]

    result = validate([
        {
            "url": "https://projectx.momocdn.com/agent/example.webp",
            "name": "prototype.webp",
            "mime_type": "image/webp",
        }
    ], max_images=4)
    assert result[0]["url"].startswith("https://projectx.momocdn.com/")

    rejected = [
        {"url": "http://projectx.momocdn.com/a.webp", "mime_type": "image/webp"},
        {"url": "https://projectx.momocdn.com.attacker.test/a.webp", "mime_type": "image/webp"},
        {"url": "https://projectx.momocdn.com/a.pdf", "mime_type": "application/pdf"},
    ]
    for attachment in rejected:
        try:
            validate([attachment], max_images=4)
        except ValueError:
            continue
        raise AssertionError(f"unsafe attachment was accepted: {attachment}")


def test_attachment_guard_enforces_web_chat_limit():
    guards = load_vision_guards()
    attachments = [
        {"url": f"https://projectx.momocdn.com/{index}.webp", "mime_type": "image/webp"}
        for index in range(5)
    ]
    try:
        guards["validate_image_attachments"](attachments, max_images=4)
    except ValueError as exc:
        assert "最多分析 4 张" in str(exc)
    else:
        raise AssertionError("attachment count limit was not enforced")


def test_model_json_extractor_handles_wrapped_output():
    guards = load_vision_guards()
    parsed = guards["_extract_json"]('模型结果如下：\n```json\n{"images": [{"index": 1}]}\n```')
    assert parsed == {"images": [{"index": 1}]}


def test_pure_visual_questions_route_without_tools():
    classify = load_vision_guards()["is_pure_visual_question"]

    direct_questions = [
        "这是几麦位的房间？",
        "图片中有哪些按钮？",
        "这个页面当前是什么状态？",
        "两张原型图有什么不同？",
        "Which value is highest in this chart?",
    ]
    tool_questions = [
        "根据截图查一下相关代码",
        "帮我查日志并定位根因",
        "这个原型图对应的需求会影响哪些服务？",
        "页面报错应该怎么修复？",
        "检查这份 PRD 的完整性",
        "在「me」页面的task center对应的页面地址是什么？",
        "图片里这个按钮对应的 URL 是什么？",
    ]

    assert all(classify(question) for question in direct_questions)
    assert not any(classify(question) for question in tool_questions)


def test_direct_visual_answer_is_persisted_as_follow_up_context():
    format_context = load_vision_guards()["format_direct_vision_context"]

    context = format_context(
        "图片里有哪些按钮？",
        "页面中有 Task Center 和 Join the guild 两个按钮。",
        image_count=1,
    )

    assert "[历史图片问答摘要]" in context
    assert "图片里有哪些按钮？" in context
    assert "Task Center" in context
    assert "图片数量: 1" in context


def test_visual_models_use_moai_api_v1_and_separate_auth():
    router_source = (VISION_SOURCE.parent / "model_router.py").read_text()

    assert 'os.getenv("VISION_MODEL", "google/gemini-3.8-flash")' in router_source
    assert 'os.getenv("DIRECT_VISION_MODEL", "google/gemini-3.8-flash")' in router_source
    assert 'os.getenv("VISION_MODEL_FALLBACK", "google/gemini-3.8-flash")' in router_source
    assert '"http://api-moai.momo.com/api/v1"' in router_source
    assert 'default_headers={"x-api-key": f"Bearer {VISION_X_API_KEY}"}' in router_source
    assert 'raise ValueError("VISION_API_KEY 未配置")' in router_source
    assert '"vision": {"model": VISION_MODEL' in router_source


def test_web_chat_has_direct_and_tool_assisted_visual_routes():
    source = SERVER_SOURCE.read_text()

    assert "and is_pure_visual_question(req.message)" in source
    assert "and (not user_id or is_protected_project_team(user_team))" in source
    assert "normalized_attachments\n            and is_pure_visual_question(message)" in source
    assert "answer_visual_question(" in source
    assert "format_direct_vision_context(" in source
    assert "vision_context=direct_vision_context" in source
    assert "analyze_images(" in source
    assert "'route': 'direct_visual'" in source
    assert "Direct visual answer failed, falling back to layered route" in source


def test_visual_follow_up_context_reaches_repo_router_and_request_analyzer():
    source = SERVER_SOURCE.read_text()

    assert "build_follow_up_context(history[\"messages\"])" in source
    assert "or follow_up_context" in source
    assert "classification_context = follow_up_context" in source


def test_document_review_routes_vision_and_text_to_separate_models():
    source = SERVER_SOURCE.read_text()

    assert 'Literal["discovery", "draft", "review", "prototype", "document_review"]' in source
    assert 'purpose="product_document_review"' in source
    assert 'llm = get_llm(model_name=STRONG_MODEL, temperature=0, max_tokens=8192)' in source
    assert 'parsed_result["visionCoverage"] = coverage' in source


def test_document_review_requires_a_scored_result():
    validate = load_server_guards()["_is_expected_solution_result"]
    valid = {
        "summary": "主流程完整，但异常状态仍需补充。",
        "overallScore": 78,
        "dimensions": [{"name": "流程完整度", "score": 75}],
        "issues": [],
    }

    assert validate("document_review", valid)
    assert not validate("document_review", {**valid, "overallScore": 120})
    assert not validate("document_review", {**valid, "dimensions": [{"name": "流程完整度"}]})


def test_chat_history_migrates_and_round_trips_attachments():
    with tempfile.TemporaryDirectory() as data_dir:
        history_db = Path(data_dir) / "chat_history.db"
        with sqlite3.connect(history_db) as conn:
            conn.execute(
                "CREATE TABLE messages ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, thread_id TEXT NOT NULL, run_id TEXT DEFAULT '', "
                "role TEXT NOT NULL, content TEXT NOT NULL, tool_name TEXT DEFAULT '', user_id TEXT DEFAULT '', "
                "user_name TEXT DEFAULT '', user_avatar TEXT DEFAULT '', created_at REAL)"
            )

        spec = importlib.util.spec_from_file_location("chat_history_multimodal_test", CHAT_HISTORY_SOURCE)
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        previous_data_dir = os.environ.get("DATA_DIR")
        os.environ["DATA_DIR"] = data_dir
        try:
            spec.loader.exec_module(module)
        finally:
            if previous_data_dir is None:
                os.environ.pop("DATA_DIR", None)
            else:
                os.environ["DATA_DIR"] = previous_data_dir

        attachment = {
            "url": "https://projectx.momocdn.com/agent/example.webp",
            "name": "原型图",
            "mime_type": "image/webp",
        }
        module.save_message(
            "thread-1",
            "user",
            "分析原型",
            run_id="run-1",
            attachments=[attachment],
            vision_context="[视觉模型解析结果] 原型包含提交按钮",
        )
        conversation = module.get_conversation("thread-1")

        assert conversation["messages"][0]["attachments"] == [attachment]
        assert "提交按钮" in conversation["messages"][0]["vision_context"]


if __name__ == "__main__":
    test_attachment_guard_accepts_only_whitelisted_https_images()
    test_attachment_guard_enforces_web_chat_limit()
    test_model_json_extractor_handles_wrapped_output()
    test_pure_visual_questions_route_without_tools()
    test_direct_visual_answer_is_persisted_as_follow_up_context()
    test_visual_models_use_moai_api_v1_and_separate_auth()
    test_web_chat_has_direct_and_tool_assisted_visual_routes()
    test_visual_follow_up_context_reaches_repo_router_and_request_analyzer()
    test_document_review_routes_vision_and_text_to_separate_models()
    test_document_review_requires_a_scored_result()
    test_chat_history_migrates_and_round_trips_attachments()
    print("multimodal guard tests passed")
