import json

from agent.tools_visualization import recover_mermaid_diagram, render_diagram


def test_render_diagram_returns_bounded_safe_schema():
    result = json.loads(render_diagram.invoke({
        "kind": "flow",
        "title": "请求处理流程",
        "nodes": json.dumps([
            {"id": "client", "label": "客户端", "emphasis": True},
            {"id": "api", "label": "API", "subtitle": "鉴权与路由"},
        ], ensure_ascii=False),
        "edges": json.dumps([{"from": "client", "to": "api", "label": "HTTPS"}]),
    }))

    assert result["ok"] is True
    assert result["nodes"][0]["id"] == "client"
    assert result["edges"] == [{"from": "client", "to": "api", "label": "HTTPS"}]


def test_render_diagram_rejects_unknown_kind_and_invalid_nodes():
    unknown = json.loads(render_diagram.invoke({
        "kind": "html",
        "title": "bad",
        "nodes": json.dumps([{"id": "a", "label": "A"}, {"id": "b", "label": "B"}]),
        "edges": "[]",
    }))
    invalid = json.loads(render_diagram.invoke({
        "kind": "flow",
        "title": "bad",
        "nodes": json.dumps([{"id": "<script>", "label": "A"}, {"id": "b", "label": "B"}]),
        "edges": "[]",
    }))

    assert unknown["ok"] is False
    assert invalid["ok"] is False


def test_mermaid_flowchart_is_recovered_through_safe_diagram_tool():
    content = """## 核心链路如下：

```mermaid
graph TD
  A[检测触发<br/>域名被封/成功率下降] --> B[过滤域名池<br/>排除已封域名]
  B --> C{候选域名<br/>是否存在?}
  C -- 否 --> D[发出告警<br/>人工介入]
  C -- 是 --> E[逐个探测域名可用性<br/>HTTP probe]
  E -- 全部失败 --> D
  E -- 命中可用 --> F{频控校验<br/>12h 内只允许切一次}
  F -- 被限制 --> G[跳过本轮]
  F -- 通过 --> H[更新盘古配置<br/>backupDomainConfigV2]
  H --> I[客户端拉取新配置<br/>按国家+ISP替换域名]
```

## 规则
只在探测成功时切换。"""

    recovered = recover_mermaid_diagram(content)

    assert recovered is not None
    cleaned, tool_args, tool_result = recovered
    result = json.loads(tool_result)
    assert "```mermaid" not in cleaned
    assert "## 规则" in cleaned
    assert tool_args["kind"] == "flow"
    assert tool_args["title"] == "核心链路"
    assert len(result["nodes"]) == 9
    assert len(result["edges"]) == 9
    assert result["nodes"][0]["subtitle"] == "域名被封/成功率下降"
    assert next(node for node in result["nodes"] if node["id"] == "C")["emphasis"] is True


def test_active_or_unsupported_mermaid_is_not_recovered():
    active = """```mermaid
graph TD
A[入口] --> B[结果]
click A href \"javascript:alert(1)\"
```"""
    sequence = """```mermaid
sequenceDiagram
A->>B: hello
```"""

    assert recover_mermaid_diagram(active) is None
    assert recover_mermaid_diagram(sequence) is None
