"""Regression tests for the prototype-engineer structural quality gates."""

import ast
import re
from pathlib import Path


SOURCE = Path(__file__).resolve().parents[1] / "server.py"
FUNCTIONS = {
    "_assess_prototype_quality",
    "_has_complete_prototype_interactions",
    "_has_visible_default_prototype_screen",
    "_is_expected_solution_result",
}


def load_guards():
    tree = ast.parse(SOURCE.read_text())
    selected = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name in FUNCTIONS]
    namespace = {"re": re}
    exec(compile(ast.Module(body=selected, type_ignores=[]), str(SOURCE), "exec"), namespace)
    return namespace


def review_ready_prototype():
    return {
        "title": "城堡送礼活动",
        "summary": "用户完成送礼任务后领取奖励，并可查看排行榜。",
        "device": "mobile",
        "screenNames": ["活动首页", "奖励结果"],
        "bodyHtml": """
        <section class="screen" id="screen-home">
          <h1>城堡送礼狂欢</h1><p>今日送礼 40 / 50 钻石，完成后领取限定奖励。</p>
          <a href="#screen-result">领取奖励</a>
        </section>
        <section class="screen" id="screen-result">
          <h1>领取结果</h1><p>恭喜你获得城堡限定礼物，奖励已发放到背包。</p>
          <a href="#screen-home">返回活动首页</a>
        </section>
        """,
        "css": """
        body { padding: 16px; background: #f8fafc; color: #1f2937; }
        .screen { display: none; margin: 12px; padding: 16px; border: 1px solid #dbe3ef; }
        #screen-home { display: block; }
        .screen:target { display: block; }
        """,
    }


def test_prototype_engineer_scores_a_walkable_flow():
    guards = load_guards()
    prototype = review_ready_prototype()

    assert guards["_is_expected_solution_result"]("prototype", prototype)
    quality = guards["_assess_prototype_quality"](prototype)
    assert quality["level"] == "review_ready"
    assert quality["score"] >= 80
    assert sum(check["status"] == "passed" for check in quality["checks"]) >= 4


def test_prototype_engineer_rejects_a_link_to_nowhere():
    guards = load_guards()
    prototype = review_ready_prototype()
    prototype["bodyHtml"] = prototype["bodyHtml"].replace("#screen-result", "#screen-missing", 1)

    assert not guards["_is_expected_solution_result"]("prototype", prototype)


if __name__ == "__main__":
    test_prototype_engineer_scores_a_walkable_flow()
    test_prototype_engineer_rejects_a_link_to_nowhere()
    print("prototype engineer guard tests passed")
