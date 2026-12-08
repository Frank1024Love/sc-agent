# 回答质量优化与验证

本次针对 `/chat/stream` 的回答质量进行调整。深度和快速文本模型默认使用
`google/gemini-3.8-flash`，PM2 环境变量优先于 `.env`；文本失败时降级到
`alibaba_alt_1/deepseek-v4-flash-0731`，视觉模型同样使用 Gemini。

## 行为变化

- 工具原文在本轮内完整保留，经安全过滤后才入库。证据总预算够时传全文，预算不足时选择与问题相关的原文片段；`read_evidence` 按字符偏移补读，同一 ID 不能跨轮读取。
- 完整性复核区分“证据已有但表达不足”和“关键事实缺失”。后者允许定向只读补查，再更新证据包并重写。共享原有去重、调用预算和权限检查；复核异常仍保留原答复。
- 深入模式启用推理，输出预算 16,384 tokens、证据预算 96,000 字符、补查最多 3 轮；标准模式分别为 8,000 / 56,000 / 2，复杂任务同样启用推理。
- 路由事件记录请求模型及绑定后实际模型，区分推理设置和模型名称。网关是否实际执行推理参数需要部署环境验证。
- 用户的显式约束和上一轮答复线索单独持久化，独立于 12 条 / 24,000 字符的普通历史窗口。约束按时间排序，更新指令优先；历史答案不作为已重新验证的事实。
- 交互提示词按任务加载代码、日志、配置、知识和展示规则，不再全量携带静态页面目录。图文展示仍受现有产品协议约束。
- `discover_tools` 在当前用户已经获准的工具目录中搜索，命中工具下一轮可调用，不扩大权限。

## 固定证据评测

固定题集在 `tests/fixtures/answer_quality_cases.json`，覆盖中间分支、读写数据链路、配置未知状态和交付状态权威来源。
运行脚本不会自动打质量分，输出答案、耗时、token 用量和人工评分维度。

```bash
.venv/bin/python -B -m scripts.evaluate_answer_quality --dry-run --output /tmp/sc-quality-inputs.json
.venv/bin/python -B -m scripts.evaluate_answer_quality --depth standard --output /tmp/sc-quality-standard.json
.venv/bin/python -B -m scripts.evaluate_answer_quality --depth deep --output /tmp/sc-quality-deep.json
```

真实模型评测需要运行环境已配置 `OPENAI_API_KEY` 和可访问的 MOAI 网关。
输出文件须不存在，以免覆盖已有评测。`--dry-run` 只检查输入，不访问模型。

从现有负反馈只读导出候选问题：

```bash
.venv/bin/python -B -m scripts.evaluate_answer_quality --feedback-db /path/to/chat_history.db --limit 20 --output /tmp/sc-quality-feedback.json
```

候选问题保留 run_id 以便复查当轮工具轨迹。导出不发送到模型，不包含身份字段或工具原文；问题及评论仍可能有业务信息，按内部数据处理。
将经过复核的代表性问题加入题集，并为每题写出必须覆盖的事实和禁止的错误结论。

对比时固定模型和证据，只改变一个变量（提示词、证据选择或深入设置）。隐藏模型/版本标签、随机左右顺序进行盲评，每项 0–4 分：事实正确性、问题完整性、原因解释、可执行性、表达贴合度。同时比较耗时和 token 用量，不能把关键词命中率或单元测试通过率当成真实回答质量。

## 验证边界

离线回归包含实际 `_execute_task` 流程，替换外部模型、工具与存储，验证读取→综合→发现缺口→补查→重写→最终输出的接线。
这能证明证据与流程没有丢失，不能证明 Gemini 的实际回答质量或视觉能力。部署前应在目标网关运行固定题集，并用一张允许的测试图片验证视觉路径；同时检查 `/models` 和路由事件。
发布后通过 `/models`、文本请求和工具调用回归确认实际生效；视觉链路仍需使用允许域名中的真实图片验证。
