import json

from agent.rich_results import (
    build_rich_result_blocks,
    format_selected_context,
    format_tool_result_for_model,
)


def _block(blocks, block_type):
    return next(item for item in blocks if item["type"] == block_type)


def test_requirement_list_becomes_selectable_entity_cards():
    result = json.dumps({
        "items": [
            {
                "id": "req-1",
                "seq": 7,
                "title": "卡片追问",
                "status": "IN_DEVELOPMENT",
                "priority": "P1",
                "assignee": {"name": "小明"},
            },
        ],
    })

    blocks = build_rich_result_blocks("list_my_requirements", {}, result)

    entity = _block(blocks, "entity_list")["data"]["items"][0]
    assert entity == {
        "id": "req-1",
        "entity_type": "requirement",
        "title": "卡片追问",
        "subtitle": "REQ-007 · 小明",
        "status": "IN_DEVELOPMENT",
        "priority": "P1",
        "href": "/board?req=req-1",
        "selectable": True,
    }


def test_gantt_result_uses_native_desktop_schedule_preview():
    result = json.dumps([
        {
            "id": "member-1",
            "name": "小红",
            "tasks": [
                {
                    "id": "task-1",
                    "title": "前端开发",
                    "status": "IN_PROGRESS",
                    "plannedStart": "2026-08-01T00:00:00.000Z",
                    "plannedEnd": "2026-08-05T00:00:00.000Z",
                    "requirement": {"id": "req-2", "title": "富结果一期"},
                },
            ],
        },
    ])

    blocks = build_rich_result_blocks(
        "get_gantt", {"versionId": "version 1", "month": "2026-08"}, result,
    )

    preview = _block(blocks, "page_preview")
    assert not any(block["type"] == "gantt" for block in blocks)
    assert preview["data"]["pages"][0]["href"] == (
        "/schedule?embed=true&version=version+1&month=2026-08"
    )
    assert preview["data"]["pages"][0]["device"] == "desktop"


def test_version_detail_deterministically_emits_complete_schedule_and_requirement_table():
    requirements = []
    for index, seq in enumerate((80, 82, 83, 85, 86, 93, 95)):
        requirements.append({
            "id": f"req-{seq}",
            "seq": seq,
            "title": f"4.29 需求 {seq}",
            "priority": "P0" if seq == 80 else "P2",
            "status": "TESTING" if seq == 80 else "INTEGRATION",
            "assignee": {"id": f"owner-{index}", "name": f"负责人{index}"},
            "tasks": [
                {
                    "id": f"task-{seq}-{task_index}",
                    "title": f"任务 {task_index}",
                    "status": "IN_PROGRESS",
                    "plannedStart": "2026-08-07T00:00:00.000Z",
                    "plannedEnd": "2026-08-20T00:00:00.000Z",
                    "assignee": {"id": f"dev-{task_index}", "name": f"开发{task_index}"},
                }
                for task_index in range(2)
            ],
        })
    result = json.dumps({
        "id": "version-429",
        "name": "SoulChill 4.29",
        "status": "TESTING",
        "startDate": None,
        "endDate": None,
        "requirements": requirements,
        "bugs": [{} for _ in range(27)],
    }, ensure_ascii=False)

    blocks = build_rich_result_blocks("get_version", {"id": "version-429"}, result)

    preview = _block(blocks, "page_preview")
    table = _block(blocks, "table")
    requirement_list = next(
        block for block in blocks
        if block["type"] == "entity_list"
        and block["data"]["items"][0]["entity_type"] == "requirement"
    )
    assert not any(block["type"] == "gantt" for block in blocks)
    assert preview["title"] == "TeamLens 排期页面 · SoulChill 4.29"
    assert preview["data"]["pages"][0]["device"] == "desktop"
    assert len(table["data"]["rows"]) == 7
    assert table["data"]["rows"][0] == {
        "需求": "REQ-080 4.29 需求 80",
        "优先级": "P0",
        "状态": "TESTING",
        "负责人": "负责人0",
        "任务数": 2,
        "排期": "2026-08-07 ～ 2026-08-20",
    }
    assert len(requirement_list["data"]["items"]) == 7


def test_version_detail_is_compacted_for_model_without_losing_task_level_schedule():
    result = json.dumps({
        "id": "version-429",
        "name": "SoulChill 4.29",
        "startDate": None,
        "endDate": None,
        "requirements": [{
            "id": "req-80",
            "seq": 80,
            "title": "阿语区社交达人优化上线提升供给",
            "priority": "P0",
            "status": "TESTING",
            "assignee": {"name": "周洁", "avatar": "ignored"},
            "description": "x" * 50000,
            "tasks": [{
                "id": "task-80",
                "title": "服务端开发",
                "plannedStart": "2026-08-07T00:00:00.000Z",
                "plannedEnd": "2026-08-14T00:00:00.000Z",
                "assignee": {"name": "开发同学"},
            }],
        }],
        "bugs": [{} for _ in range(27)],
    }, ensure_ascii=False)

    compact = json.loads(format_tool_result_for_model("get_version", result))

    assert compact["schedule"] == {
        "plannedStart": "2026-08-07",
        "plannedEnd": "2026-08-14",
        "taskCount": 1,
        "scheduledTaskCount": 1,
        "source": "requirements.tasks",
    }
    assert compact["requirements"][0]["owner"] == "周洁"
    assert compact["requirements"][0]["priority"] == "P0"
    assert compact["bugCount"] == 27
    assert len(json.dumps(compact, ensure_ascii=False)) < len(result) / 10


def test_bug_stats_become_distribution_chart_and_table():
    result = json.dumps({
        "statusDistribution": {"OPEN": 3, "RESOLVED": 5},
        "priorityDistribution": {"P0": 1},
        "byProject": [{"name": "TeamLens", "total": 8, "open": 3}],
    })

    blocks = build_rich_result_blocks("bug_stats", {"days": 30}, result)

    charts = [block for block in blocks if block["type"] == "chart"]
    assert [chart["title"] for chart in charts] == ["Bug 状态分布", "Bug 优先级分布"]
    assert all(chart["data"]["kind"] == "bar" for chart in charts)
    assert charts[0]["data"]["series"] == [
        {"label": "OPEN", "value": 3},
        {"label": "RESOLVED", "value": 5},
    ]
    assert _block(blocks, "table")["data"]["rows"] == [
        {"项目": "TeamLens", "Bug总数": 8, "待处理": 3},
    ]


def test_mcp_text_content_wrapper_is_unwrapped():
    wrapped = str([{
        "type": "text",
        "text": json.dumps({"items": [{"id": "bug-1", "seq": 1, "title": "示例 Bug"}]}),
    }])

    blocks = build_rich_result_blocks("list_my_bugs", {}, wrapped)

    assert _block(blocks, "entity_list")["data"]["items"][0]["id"] == "bug-1"


def test_dingtalk_document_keeps_teamlens_and_original_links():
    result = json.dumps({
        "docs": [{
            "id": "doc-1",
            "title": "富结果 PRD",
            "summary": "一期范围",
            "category": "PRD",
            "dingtalkUrl": "https://alidocs.dingtalk.com/i/nodes/example",
        }],
    })

    document = _block(
        build_rich_result_blocks(
            "search_product_docs", {"search": "富结果 PRD"}, result,
        ),
        "document",
    )["data"]["documents"][0]

    assert document["href"] == "/product-docs/doc-1"
    assert document["source_url"].startswith("https://alidocs.dingtalk.com/")
    assert document["source"] == "dingtalk"


def test_unfiltered_document_search_does_not_emit_related_cards():
    result = json.dumps({
        "docs": [{"id": "doc-1", "title": "最新但无关的文档"}],
    }, ensure_ascii=False)

    assert build_rich_result_blocks("search_product_docs", {}, result) == []


def test_live_dingtalk_document_read_still_emits_a_document_card():
    result = json.dumps({
        "id": "doc-1",
        "title": "富结果 PRD",
        "summary": "一期范围",
        "content": "## 完整正文",
        "dingtalkUrl": "https://alidocs.dingtalk.com/i/nodes/example",
        "source": "dingtalk",
        "live": True,
    })

    document = _block(
        build_rich_result_blocks("get_product_doc", {"id": "doc-1"}, result),
        "document",
    )["data"]["documents"][0]

    assert document["id"] == "doc-1"
    assert document["source"] == "dingtalk"
    assert document["selectable"] is True


def test_selected_context_prompt_only_contains_stable_references():
    prompt = format_selected_context([
        {"block_id": "entities:abc", "entity_type": "requirement", "entity_id": "req-1"},
        {"block_id": "entities:abc", "entity_type": "requirement", "entity_id": "req-2"},
    ])

    assert "requirement: req-1" in prompt
    assert "requirement: req-2" in prompt
    assert "重新调用只读工具" in prompt
    assert "product_doc 必须调用 get_product_doc" in prompt
    assert "block_id" not in prompt


def test_page_preview_requires_explicit_teamlens_repository():
    result = "实现位于 src/app/bugs/page.tsx"

    assert build_rich_result_blocks("code_search", {}, result) == []
    blocks = build_rich_result_blocks(
        "code_search", {"repo_name": "platform/teamlens"}, result,
    )
    page = _block(blocks, "page_preview")["data"]["pages"][0]
    assert page["href"] == "/bugs"
    assert page["device"] == "desktop"


def test_inspected_frontend_page_becomes_external_preview_card():
    result = json.dumps({
        "ok": True,
        "title": "2026newyear · index",
        "repo": "fe-fproject/soulchill-activity-projects/2026newyear",
        "framework": "Vue",
        "device": "mobile",
        "source_path": "src/pages/index/view/Home.vue",
        "environments": [{
            "environment": "stage",
            "url": "https://fproject.immomo.com/fep/momo/fe-fproject/soulchill-activity-projects/2026newyear/index.html?_bid=1006405",
            "available": True,
        }],
    }, ensure_ascii=False)

    page = _block(
        build_rich_result_blocks("inspect_frontend_page", {}, result),
        "page_preview",
    )["data"]["pages"][0]

    assert page["previewable"] is True
    assert page["available"] is True
    assert page["environment"] == "stage"
    assert page["repo"].endswith("/2026newyear")
    assert page["source_path"] == "src/pages/index/view/Home.vue"


def test_render_diagram_builds_renderer_safe_block():
    result = json.dumps({
        "ok": True,
        "kind": "architecture",
        "title": "服务架构",
        "nodes": [
            {"id": "web", "label": "Web", "emphasis": True},
            {"id": "api", "label": "API", "subtitle": "核心服务"},
        ],
        "edges": [{"from": "web", "to": "api", "label": "HTTP"}],
    }, ensure_ascii=False)

    block = _block(build_rich_result_blocks("render_diagram", {}, result), "diagram")

    assert block["title"] == "服务架构"
    assert block["data"]["kind"] == "architecture"
    assert block["data"]["edges"][0]["from"] == "web"
