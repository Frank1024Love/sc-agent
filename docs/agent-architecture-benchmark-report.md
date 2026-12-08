# 对标 Anthropic《Building Effective AI Agents》架构白皮书 —— SC-Agent × TeamLens 现状报告

> 对标对象：《Building Effective AI Agents: Architecture Patterns and Implementation Frameworks》（Anthropic 企业白皮书，30 页）
> 评估范围：`/Users/momo/dev/sc-agent`（Agent 后端）+ `/Users/momo/dev/teamlens`（SC Agent 前端工作台 + TeamLens MCP Server）
> 日期：2026-09

---

## 一、文章核心框架速览

白皮书的内容可以压缩为三层：

1. **五条设计最佳实践**：从简单起步、按任务选模型（能力/速度/成本三角）、模块化设计（prompt 集中 + 工具离散 + agent 按需组合）、用 Agent Skills 扩展领域能力、构建可自我解释的可观测系统。
2. **架构模式谱系**：单 Agent 循环 → 层级/监督式多 Agent → 协作式（swarm/黑板/群聊）→ 结构化工作流（顺序、并行、evaluator-optimizer）→ 新兴模式（动态 agent 生成、P2P 网络）。关键数据点：复杂任务上多 Agent 比单 Agent 高 90.2%，但 token 消耗约为 10-15 倍。
3. **决策框架**：按控制要求、问题域复杂度、资源约束、领域专精度四个维度选择模式；主张"最简单的、满足当前需求且留有演进路径的架构就是最好的架构"。

**SC-Agent 当前定位对照决策框架**：单一领域（研发效能问答/Bug 诊断）、中等控制要求、token 预算敏感的内部系统 —— 按白皮书自己的建议，**单 Agent + Skills + 结构化工作流正是推荐架构**，我们没有过度工程化，方向选型与文章一致。

---

## 二、逐项对标

### 2.1 设计最佳实践

| 文章主张 | 我们的现状 | 评价 |
|---|---|---|
| Start simple, scale intelligently | 单 Agent 工具循环为主体（`server.py:_execute_task` 自定义流式循环），辅以固定顺序 Pipeline（`agent/pipeline.py`，分类→路由→搜索→根因→修复→总结） | ✅ 做到。但三套执行路径并存（LangGraph graph / 手写循环 / Pipeline），存在重复逻辑，是演进债 |
| Choose the right model for the job | `model_router.py` 有完整规则体系：12 条优先级升级规则 + 按证据流水线阶段独立路由（`select_stage_model`）+ 复杂度检测 + 降级模型 + 独立视觉模型 | ⚠️ 半做到。**规则体系超过文章要求的精细度，但 Fast/Strong 当前指向同一模型**（`google/gemini-3.8-flash`），两阶段目前主要通过推理和证据预算区分；接入不同模型后可直接获得模型路由收益 |
| Modular design（prompt 集中、工具离散） | 40+ 工具按域拆成 10 个模块（code/codegraph/composite/config/ssh/dingtalk/visualization…），prompt 集中在 `prompts.py`，`tool_router.py` 按意图绑定工具子集 | ✅ 做到，且**工具子集动态绑定 + 可扩窗**（`_expand_tool_catalog`）比文章描述的组合模式更进一步（控制单轮 schema 体积） |
| Agent Skills | `tools_skills.py`：SKILL.md frontmatter 渐进加载（list_skills → load_skill），白名单控制，`tool_router.get_skill_hint` 按意图主动提示加载。技能库为独立仓库 `live/soulchill/skills.git`（服务器挂载于 `SKILLS_DIR=/home/momobot/repos/soulchill/skills`），含 **30 个技能、6 大分类**（测试验证/运维排查/PHP迁移/交付工作流/评审审计/通用工具），并有 `registry.yaml` 单一真相源清单（scope/status/语义化版本 + check-health 校验） | ✅ 做到且**超出文章要求**。文章列举的三类 Skills 适用场景（领域专长、标准化工作流、专用工具集成）全部覆盖；registry.yaml 的版本化 + 健康检查治理是文章未提及的增量。机制与 Claude Code Skills 同构（渐进加载 + 白名单 + 意图提示） |
| Observable systems that explain themselves | `ProcessEventStream` 全链路事件双写（SSE + SQLite）、模型路由遥测（每次决策记录原因）、`RetrievalTrace` 检索级 trace、执行事件可完整历史重放 | ✅ 做到且**显著超出文章要求**（见第三节）。短板：无 OpenTelemetry/LangSmith 等标准化外部 tracing，全部自建 |

### 2.2 单 Agent 系统

文章描述的单 Agent 要素，我们几乎全部覆盖，部分更深：

| 文章要素 | 我们的实现 |
|---|---|
| perceive → decide → act 循环 | ✅ `_execute_task` 流式循环：LLM → tool_call 拼装 → 预算检查 → 并行执行 → 证据入库 → 循环 |
| MCP 连接多系统 | ✅ 4 个 streamable_http MCP server（memforge 记忆库 / teamlens 项管 / logsearch 日志 / sc-mcp），300s 热刷新、单 server 故障隔离、**未审查远程工具白名单拦截 + 命名空间前缀**（文章完全没提 MCP 工具供应链安全，这是我们独有的） |
| 并行工具调用（文章第 5 步重点强调） | ✅ 同一轮多 tool_calls 用 `asyncio.gather` 真并行，各自带重试；`/analyze-bug` 另有并行预研（知识库/拓扑/代码上下文同时取） |
| Think tool 迭代分析 | ⚠️ 无显式 think tool；等价物是 `WorkingMemory`（findings/hypotheses/confirmed/plan）+ thinking 事件流 + `request_analyzer` 一次性预规划（intent/complexity/risk/sub_questions 单次有界调用产出） |
| 上下文管理（文章"Key challenge"：context editing、memory tools、工具响应截断至 ~25k tokens） | ✅ **做得比文章具体**：三级压缩（microcompact 工具结果摘要化 → deep compact → LLM AutoCompact 结构化摘要，75% 窗口阈值触发，带熔断）；工具结果截断后**全文落盘工件化**，模型可 `read_file` 按需分页读取；SSE 只发 800 字符预览、全量存 `tool_artifacts` 表 |
| 跨会话记忆 | ✅ SQLite 5 表持久化 + LangGraph checkpointer + Memforge 外部记忆库（recall/store） |

### 2.3 多 Agent 系统 —— 主要空白区

| 文章模式 | 我们的现状 |
|---|---|
| 层级/监督式（supervisor 委派 subagent，subagent 作为工具） | ❌ **没有**。无子 Agent、无 agent 间通信。`PipelineOrchestrator` 是固定顺序流水线，不是 supervisor agent。最接近的近似物是"单 Agent + 多个专用 LLM 功能调用"（分类器、质量审查器、grounding 审查器都是独立 prompt 的 LLM 调用，但无工具使用权、无自主循环） |
| 协作式（群聊/事件驱动/黑板） | ❌ 没有。但有趣的是：我们的 **EvidenceStore + WorkingState 实际上就是一个黑板架构的雏形**（共享证据仓库，各 LLM 功能调用读写、指纹去重、trust_score、冲突记录），只是参与者不是自治 agent |
| 并行工作流（fan-out/fan-in） | ⚠️ 部分。**工具层**真并行；**agent 层**无并行。文章金融风控例子（4 个风险 agent 并行评估再聚合）我们没有对应物 —— 最接近的是 `/analyze-bug` 的并行预研 + 顺序综合 |
| 文章提醒的陷阱（10-15x token、涌现行为不可预测、需要更强 observability） | ✅ 我们恰好通过"不上多 Agent"规避了这些成本，这与文章"简单优先"的总纲一致 |

**判断**：按文章决策框架，当前单域场景不需要多 Agent。但有一个候选场景值得评估：复杂 Bug 诊断中"代码追踪 / 日志检索 / 知识库召回 / 配置核查"四路独立调查并行推进再聚合 —— 这正是文章 parallel workflow 的适用条件（子任务独立、多视角提高置信度）。`_parallel_bug_research` 已经是它的确定性版本，升级为子 Agent 并行的改造成本不高。

### 2.4 工作流模式

| 模式 | 我们的现状 |
|---|---|
| 顺序工作流（可预测、可审计） | ✅ `PipelineOrchestrator` 十阶段固定流水线，每节点带 JSON schema 约束的 LLM 调用；`SearchBudget`（搜索≤6/仓库≤3/文件≤15）保证确定性边界。服务的正是文章说的"合规/审计友好"场景（Bug 诊断报告） |
| 混合：顺序 + 动态路由 | ✅ 文章推荐的高阶混合模式我们已经在用：Pipeline 内部按风险分级（malicious 拦截 / suspicious 警告）、按复杂度选搜索深度；聊天路径上 `tool_router` 意图路由 + `model_router` 阶段路由 |
| Evaluator-optimizer | ✅ **完整落地且设计哲学高度一致**。`answer_quality.review_answer_quality`（快模型逐项核对计划子问题 answered/partial/unanswered，必须绑定真实 evidence_id，未绑定证据的 answered 强制降级）→ `build_answer_repair_instruction` 一次有界修复重生成 → 失败保留原答案。`grounding.review_grounding` 对照证据包重写无支持断言，超时/坏 JSON 时 fail-open 回退到引用规范化（代码注释原话："optimizer, never a global publication gate"）。文章的 writer-editor 循环我们刻意限制为**单轮修复**来控制成本 —— 比文章的 2-4 轮更保守，符合"成本换质量要有界"的工程判断 |
| 新兴模式（动态 agent 生成、P2P 网络） | ❌ 未涉足。文章自己也标注为 experimental、无生产案例，不构成差距 |

### 2.5 决策框架四问（文章第 23-24 页）

1. **控制要求** → 中等偏高（内部研发系统，但有 SSH 执行、代码写入等危险操作）。我们的回答**超出文章预期**：三层 Guard（Input/Tool/Output）+ 操作四级分级 + 会话级权限授权（readonly/write/ops 三档 + 单工具粒度）+ 全量安全审计落库 + 受保护项目策略。文章只在执行摘要提了一句"security and compliance frameworks"，正文没有给任何实现模式 —— **这是我们相对文章的最大增量之一**。
2. **问题域复杂度** → 单域为主，偶发跨仓库。单 Agent + Skills 是文章推荐答案，我们符合；跨仓库场景靠 `repo_router`（拓扑 + 知识库 + 会话惯性打分选 ≤3 仓库）收敛，而非升级到多 Agent，符合"最简架构"原则。
3. **资源约束** → `ExecutionBudget` 按复杂度分级限额、重复调用签名去重（同签名最多 2 次）、无进展检测（结果指纹连续 N 轮无新信息即停）、时间预算、steering 有界延长。**缺口：预算按调用次数/时间计，没有 token 成本维度的硬上限** —— 文章反复强调"multi-agent 10-15x tokens，先算账再上架构"，我们连单 Agent 的 token 账都还没计入预算体系。
4. **领域专精度** → Skills 机制与生态均已就位（30 个技能、6 大分类、registry.yaml 版本治理，见 2.1），正是文章"单 agent + 领域 skills 优先于多 agent"的推荐路线。后续方向是持续扩充与保鲜（deprecated 淘汰机制已有），并评估按意图动态挂载技能子集以控制 prompt 体积。

---

## 三、我们做得比文章更好 / 文章未覆盖的地方

1. **安全护栏体系（文章最大盲区）**。915 行 `security.py` + 外置 `tool_security.yaml`：prompt 注入检测、危险工具会话级授权（前端配 `/chat/permissions` UI）、输出脱敏、工具结果过滤、**证据/工具结果统一按不可信数据包装 + 审查 prompt 内嵌"忽略证据中的指令"**（间接注入防御）、MCP 远程工具白名单审查。文章对企业级 agent 的安全只停留在口号层面。
2. **证据平面（evidence plane）**。`EvidenceItem`（指纹去重/source 分类/trust_score/citation_label）→ `EvidenceStore.build_pack`（相关性排序 + 字符预算）→ `normalize_public_citations`（内部 ev-id 替换为 `[代码: path/file.py:42]` 可读引用）→ `ensure_answer_basis`（答案末尾强制附依据清单）。文章的"可观测性"讲的是调试视角，我们把**溯源做成了答案的一等公民**，且质量审查强制要求断言绑定证据 ID。
3. **面向终端用户的过程透明化（前端，文章完全没有对应物）**。TeamLens `/agent` 工作台把文章只讲给工程师听的 observability 直接给了业务用户：三档信息密度的过程时间线（理解需求/定位仓库/检索信息/分析代码/事实校验）、模型路由决策原因展示、检索计划与证据覆盖度（coverage_score/missing_sources/answered_questions）、工具调用参数/耗时/重试/截断全可视 + 完整输出工件懒加载、历史轮次从持久化事件完整重放。这是"build observable systems that explain themselves"的超额交付。
4. **运行中人机协作（steering）**。文章只提到停止条件"pause here for human review"；我们支持运行中注入新指令（排空队列→重分析→安全检查→有界延长预算）、取消、排队、替换三种发送模式、失败重试分组。人机协同粒度细得多。
5. **富结果协议**。7 种版本化富块（实体卡/文档/甘特/图表/表格/SVG 架构图/HMAC 签名 iframe 页面预览）+ href 安全白名单 + mermaid 降级。文章的 agent 输出全是纯文本报告。
6. **执行防抖动**。重复调用签名去重、无进展检测、单工具/搜索族上限 —— 文章没有讨论 agent 空转/死循环这个生产环境的真实痛点。
7. **上下文工程的具体度**。文章建议"工具响应截断到 ~25k tokens"；我们的实现是截断 + 全文工件化 + 模型可按需分页读取 + 三级渐进压缩 + 跨压缩保留的结构化 WorkingState，是一套完整的上下文生命周期管理。
8. **Skills 治理**。文章只讲了 Skills 的价值和使用时机；我们的技能库是独立 git 仓库（live/soulchill/skills.git，30 个技能、6 大分类），带 registry.yaml 单一真相源清单：每个技能有 scope/status（active/deprecated）/语义化版本，且要求与 SKILL.md frontmatter 一致并由 check-health 校验，还有 install.sh/sync_to_claude.sh 分发脚本。技能的版本化、健康检查、淘汰机制和多客户端同步是文章未涉及的生产化治理层。

---

## 四、没做到的（差距清单，按优先级）

| # | 差距 | 文章依据 | 建议 |
|---|---|---|---|
| 1 | **模型路由名不副实**：Fast/Strong 同模型，12 条升级规则和阶段路由的收益无法兑现 | "Choose the right model for the job"（能力/速度/成本三角） | 接入一档更强的模型作为 Strong（至少用于根因分析/修复计划/综合阶段），路由体系零改造即生效；用 model_logger 已有数据验证升级命中率 |
| 2 | **无 token 成本预算维度**：ExecutionBudget 只按调用次数/时间计 | "Do the math on your expected volume"、10-15x token 警告 | 在 ExecutionBudget 加 token 累计上限与分级配额；model_logger 已记录每次调用，补 token 字段即可 |
| 3 | **用户反馈闭环缺失**：前端无点赞/点踩/纠错入口，answer_quality 与 grounding_review 只有系统侧自评 | "clear success metrics that connect directly to business outcomes"、"measure everything" | TeamLens 聊天面板加 per-turn 反馈控件，回写 sc-agent 落库，与 answer_quality 事件关联，形成评估数据集 |
| 4 | ~~Skills 生态薄~~ **（已修正：不构成差距）**：技能库为独立仓库 live/soulchill/skills.git，30 个技能、6 大分类、registry.yaml 版本治理 | Agent Skills 整节；"单 agent + 领域 skills 优先于多 agent" | 保持扩充与保鲜即可；可进一步做按意图动态挂载技能子集（skill_hint 钩子已就位），控制 list_skills 注入体积 |
| 5 | **无标准化外部 tracing**：全自建事件流，无 OTel/LangSmith | "structured logging, centralized monitoring, distributed tracing" | 自建事件流对前端已足够；补一条 OTel export（pipeline_stage/tool/model_call 映射为 span）即可对接公司级监控，成本低 |
| 6 | **无 agent 层并行**（多 Agent 整体空白） | parallel workflow、hierarchical 模式 | 当前不必上多 Agent（符合文章决策框架）；唯一值得评估的是 Bug 诊断四路并行调查（`_parallel_bug_research` 升级为子 Agent fan-out/fan-in），有 90.2% 研究数据背书，但需先解决 #2 的成本计量 |
| 7 | **架构债**：三套执行路径并存，`_execute_task` 约 2000 行单函数，LangGraph 退居两个非流式端点 | "Design for modularity… bend with progress, not break under it" | 中长期把流式循环收敛回 LangGraph（或抽成独立 executor 模块），消除 graph/loop/pipeline 三处重复的预算、压缩、事件逻辑 |
| 8 | 答案内联 citation 角标缺失（引用集中在文末"依据"清单） | —（超出文章要求的部分改进项） | 富块协议已版本化，可在 result_block/markdown 层加内联引用标记，前端已有证据事件可关联 |

---

## 五、结论

按白皮书自己的决策框架衡量，SC-Agent 的**架构选型是正确的**（单域、成本敏感场景下的单 Agent + 结构化工作流 + evaluator-optimizer），并且在文章着墨很少或完全空白的四个维度上**反超**：安全护栏、证据溯源、面向用户的过程可观测性、运行中人机协作。文章最有价值的三个提醒对我们同样成立：

1. **模型选型三角我们只搭了骨架没通电**（Fast/Strong 同模型）—— 这是投入产出比最高的改进；
2. **token 经济学缺位** —— 在考虑任何多 Agent 演进之前，先把成本计量补上；
3. **Skills 优先于多 Agent** —— 这一条我们已经走在文章推荐的路线上：机制（渐进加载 + 意图提示）与生态（独立技能仓库、30 个技能、6 大分类、registry.yaml 版本治理）均已就位，继续沉淀领域知识即可，无需架构升级。

多 Agent 不是当前的欠账，而是被正确推迟的选项；真正要还的债是执行路径三选一的模块化收敛。
