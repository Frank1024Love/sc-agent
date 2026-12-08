"""Focused regression tests for the product-solution output guard.

These functions are extracted from server.py so the test stays independent from
the FastAPI application and external model configuration.
"""

import ast
import json
import re
from pathlib import Path


SOURCE = Path(__file__).resolve().parents[1] / "server.py"
FUNCTIONS = {
    "_is_expected_solution_result",
    "_contains_product_implementation_detail",
    "_sanitize_product_draft",
}


def load_guards():
    tree = ast.parse(SOURCE.read_text())
    selected = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name in FUNCTIONS]
    namespace = {"json": json, "re": re}
    exec(compile(ast.Module(body=selected, type_ignores=[]), str(SOURCE), "exec"), namespace)
    return namespace


def complete_draft():
    return {
        "solutionTitle": "城堡送礼增长活动",
        "executiveSummary": "通过城堡主题活动提升送礼参与和活跃。",
        "solutionStrategy": [],
        "userJourney": [{"step": "进入活动", "userAction": "用户查看入口", "systemResponse": "展示活动进度", "exception": "无资格时说明原因"}],
        "businessRules": [{"name": "参与资格", "condition": "活动期间", "behavior": "允许参与", "exceptions": []}],
        "edgeCases": [{"scenario": "活动结束", "expectedBehavior": "停止新增奖励", "priority": "P0"}],
        "metrics": [],
        "rolloutPlan": [],
        "risks": [],
        "acceptanceCriteria": [{"title": "主流程", "given": "用户满足资格", "when": "完成送礼", "then": "展示进度", "priority": "P0", "type": "MAIN_FLOW"}],
        "decisionQuestions": [],
    }


def test_complete_draft_is_sanitized_without_requiring_ai_rewrite():
    guards = load_guards()
    draft = complete_draft()
    draft["businessRules"][0]["behavior"] = (
        "通过 Orders_Consume_Castle、GiftActivityService 和 rewards-distribute-service "
        "任务引擎完成奖励下发"
    )

    assert guards["_is_expected_solution_result"]("draft", draft)
    assert guards["_contains_product_implementation_detail"](draft)

    sanitized = guards["_sanitize_product_draft"](draft)
    assert guards["_is_expected_solution_result"]("draft", sanitized)
    assert not guards["_contains_product_implementation_detail"](sanitized)
    assert "GiftActivityService" not in sanitized["businessRules"][0]["behavior"]
    assert "rewards-distribute-service" not in sanitized["businessRules"][0]["behavior"]


def test_draft_generation_has_bounded_latency_and_output():
    source = SOURCE.read_text()

    assert 'SOLUTION_DRAFT_PRIMARY_TIMEOUT_SECONDS = int(os.getenv("SOLUTION_DRAFT_PRIMARY_TIMEOUT_SECONDS", "120"))' in source
    assert 'SOLUTION_DRAFT_FALLBACK_TIMEOUT_SECONDS = int(os.getenv("SOLUTION_DRAFT_FALLBACK_TIMEOUT_SECONDS", "60"))' in source
    assert 'SOLUTION_DRAFT_REPAIR_TIMEOUT_SECONDS = int(os.getenv("SOLUTION_DRAFT_REPAIR_TIMEOUT_SECONDS", "45"))' in source
    assert 'SOLUTION_DRAFT_MAX_OUTPUT_TOKENS = int(os.getenv("SOLUTION_DRAFT_MAX_OUTPUT_TOKENS", "8192"))' in source
    assert "relatedDiscovery 已包含需求探索阶段检索到" in source
    assert "acceptanceCriteria 8-10 条" in source
    assert 'elif req.action == "draft":\n                    # The draft path already spent' in source


if __name__ == "__main__":
    test_complete_draft_is_sanitized_without_requiring_ai_rewrite()
    test_draft_generation_has_bounded_latency_and_output()
    print("solution draft guard tests passed")
