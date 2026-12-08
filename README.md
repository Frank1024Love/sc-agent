# SC Agent

基于 LangGraph 的 AI Agent 服务，集成 Memforge 记忆库和 TeamLens 项目管理。

**服务地址**：`http://vm-sc-mf-util001.lfga.stage.alpha.momo.com:8200`  
**仓库地址**：`https://git.wemomo.com/live/soulchill/sc-agent.git`

---

## 项目结构

```
sc-agent/
├── agent/                         # 核心 Agent 逻辑（33 个模块）
│   ├── __init__.py                # 导出 create_agent
│   ├── graph.py                   # LangGraph 状态图（Agent ↔ 工具循环）
│   ├── state.py                   # AgentState + WorkingMemory
│   ├── prompts.py                 # 系统提示词
│   ├── tools.py                   # 核心工具 + ALL_TOOLS 聚合
│   ├── tools_code.py              # 本地仓库操作（pull/search/read/blame）
│   ├── tools_codegraph.py         # CodeGraph CLI/Bridge 工具
│   ├── tools_composite.py         # 高级复合分析工具
│   ├── tools_config.py            # 盘古配置查询
│   ├── tools_dingtalk.py          # 钉钉通知
│   ├── tools_ssh.py               # SSH 执行 + 日志搜索
│   ├── tools_skills.py            # 技能加载
│   ├── mcp_tools.py               # Memforge / TeamLens / logsearch / sc-mcp 连接管理
│   ├── internal_mcp.py            # 内部 MCP 能力清单、场景路由与使用指引
│   ├── tool_router.py             # 基于意图的工具选择
│   ├── repo_router.py             # 动态仓库路由（拓扑 + 知识库）
│   ├── request_analyzer.py        # 统一请求分析
│   ├── retrieval.py               # 证据驱动检索编排
│   ├── evidence.py                # EvidenceItem / WorkingState / EvidenceStore
│   ├── grounding.py               # 引用规范化 + 可选校验
│   ├── context_manager.py         # 消息压缩、历史选择
│   ├── model_router.py            # Fast/Strong 模型路由
│   ├── model_logger.py            # 模型调用遥测
│   ├── execution_budget.py        # 执行预算 / 无进展保护
│   ├── security.py                # InputGuard / ToolGuard / OutputGuard / 审计
│   ├── chat_history.py            # 对话持久化（SQLite）
│   ├── config_followup.py         # 盘古配置自动追查
│   ├── output_utils.py            # 输出截断辅助
│   ├── vision.py                  # 多模态图片分析
│   ├── pipeline.py                # 多阶段 PipelineOrchestrator
│   ├── pipeline_state.py          # PipelineContext / TaskType / SafetyLevel
│   └── nodes/                     # 流水线节点
│       ├── classifiers.py         # 任务/风险分类、仓库路由
│       ├── search.py              # 搜索查询构建、排序、上下文
│       ├── analysis.py            # 根因分析、修复计划、补丁生成
│       └── output.py              # 最终摘要生成
├── codegraph-http-bridge/         # Node.js CodeGraph HTTP 桥接
├── codegraph_service/             # Python CodeGraph 服务存根
├── config/
│   ├── repos.json                 # 仓库注册、分支覆盖
│   └── tool_security.yaml         # ToolGuard 规则（命令黑名单、路径限制）
├── scripts/
│   ├── cleanup_old_threads.py     # 定时清理 90 天以上对话
│   ├── analyze_repos.py           # 仓库分析
│   ├── batch_readme_and_mr.py     # 批量 README + MR
│   ├── deep_analyze_repos.py      # 深度仓库分析
│   ├── extract_business_context.py
│   ├── generate_quality_readmes.py
│   └── eden_data_ops/             # 数据运营巡检子系统
│       ├── main.py                # 每日 Eden 报表异常检测
│       ├── agent_analyzer.py      # Agent 驱动的综合分析
│       ├── alert_builder.py       # 钉钉告警消息构建
│       ├── anomaly_detector.py    # 规则检测（fallback）
│       ├── code_tracer.py         # 代码追踪（grep + git log）
│       ├── context_collector.py   # 变更上下文收集
│       ├── eden_client.py         # Eden MCP JSON-RPC 客户端
│       ├── llm_analyzer.py        # LLM 单报表分析引擎
│       ├── config.yaml            # 本地配置
│       └── ecosystem.config.js    # 独立 PM2 配置
├── skills/
│   └── prototype-engineer/        # 内置原型工程师技能
├── static/
│   ├── index.html                 # Web 聊天界面
│   └── logo.png
├── tests/                         # 16 个测试文件
├── docs/                          # 功能文档
├── .env.example                   # 环境变量模板
├── ecosystem.config.cjs           # PM2 配置
├── requirements.txt               # Python 依赖
├── server.py                      # FastAPI 主入口（3866 行）
└── README.md
```

---

## 本地开发

### 环境准备

```bash
# 要求 Python >= 3.11
python3 --version  # 确认版本

# 创建虚拟环境
python3 -m venv .venv
source .venv/bin/activate

# 安装依赖
pip install -r requirements.txt

# 配置环境变量
cp .env.example .env
# 编辑 .env，填入 OPENAI_API_KEY 等必要配置
```

### 启动开发服务

```bash
uvicorn server:app --reload --port 8200
```

访问 `http://localhost:8200` 打开 Web 聊天界面。

### .env 配置说明

| 变量 | 必填 | 说明 |
|---|---|---|
| `OPENAI_API_KEY` | ✅ | MOAI API Key |
| `LLM_MODEL` | | 深度阶段文本模型，默认 `google/gemini-3.8-flash` |
| `LLM_MODEL_FAST` | | 快速阶段文本模型，默认 `google/gemini-3.8-flash` |
| `LLM_MODEL_FALLBACK` | | 文本模型失败时的兜底模型，生产默认 `alibaba_alt_1/deepseek-v4-flash-0731` |
| `LLM_BASE_URL` / `LLM_BASE_URL_STRONG` | | MOAI 文本模型接口 `/api/v1` |
| `VISION_MODEL` | | 视觉事实提取模型，默认 `google/gemini-3.8-flash` |
| `DIRECT_VISION_MODEL` | | 纯视觉问答模型，默认 `google/gemini-3.8-flash` |
| `VISION_MODEL_FALLBACK` | | 视觉模型失败时的降级模型，默认 `google/gemini-3.8-flash` |
| `VISION_BASE_URL` | | MOAI 多模态接口，默认非海外 `/api/v1` |
| `VISION_API_KEY` | ✅ | MOAI 多模态接口的 Authorization Key |
| `VISION_X_API_KEY` | | MOAI 多模态接口的 x-api-key，留空时复用 `OPENAI_API_KEY` |
| `VISION_ALLOWED_IMAGE_HOSTS` | | 允许视觉网关读取的图片 CDN 域名，逗号分隔 |
| `AUTH_TOKEN` | | 接口认证 Token，留空不启用认证 |
| `DATA_DIR` | | 数据目录，默认 `./data` |
| `RECURSION_LIMIT` | | Agent 外层灾难性递归保护，默认 `100`；仅用于防止无限循环 |
| `TEAM_LENS_TOOL_PROFILE` | | TeamLens 工具能力配置，默认 `teamlens_analysis`：开放全部分析工具，隔离业务写入、通知、部署和远程执行 |
| `AGENT_MAX_BOUND_TOOLS` | | 单次任务绑定工具上限，默认 `0` 表示不裁剪分析工具目录；正数仅用于受限部署 |
| `AGENT_MAX_ITERATIONS_*` / `AGENT_MAX_TOOL_CALLS_*` / `AGENT_MAX_EXECUTION_SECONDS_*` | | simple/moderate/complex 分析预算，默认 `0` 表示不设固定上限，由模型完成判断、重复调用和无进展保护决定停止 |
| `AGENT_MAX_NO_PROGRESS_ROUNDS_*` | | simple/moderate/complex 连续无有效证据的防循环阈值，默认 `4/5/6` 轮 |
| `AGENT_MAX_CALLS_PER_TOOL` | | 单个工具每轮任务的兜底保护上限，默认 `48`；用户追加要求会获得小幅额外预算 |
| `AGENT_MAX_SEARCH_CALLS` | | 搜索类工具合计保护上限，默认 `24`，避免换关键词形成无效循环 |
| `REQUEST_ANALYZER_TIMEOUT_S` | | 动态请求分析超时，默认 `8` 秒；失败自动退回规则计划 |
| `ENABLE_GROUNDING_REVIEW` | | 是否对工具型回答执行可选的引用校验，默认 `false`；关闭时直接返回 Agent 的正常答案 |
| `GROUNDING_REVIEW_TIMEOUT_S` | | 最终证据校验超时，默认 `20` 秒；超时只跳过优化，不抹掉已有回答 |
| `EVIDENCE_CONTEXT_MAX_CHARS` | | 执行模型的证据上下文上限，默认 `64000` 字符 |
| `GROUNDING_EVIDENCE_MAX_CHARS` | | 发布前事实校验的证据上限，默认 `64000` 字符 |
| `SYNTHESIS_EVIDENCE_MAX_CHARS` | | 最终综合阶段的相关证据上限，默认 `56000` 字符；不再重复携带完整工具调用历史 |
| `CONFIG_FOLLOWUP_MAX_QUERIES` | | 单轮从代码证据自动补查盘古配置的上限，默认 `6`；实际值必须代入代码后才能形成配置相关结论，确认未配置时使用代码默认值 |
| `HISTORY_CONTEXT_LIMIT` | | 注入模型的历史消息上限，默认 `12` |
| `HISTORY_CONTEXT_MAX_CHARS` | | 历史消息字符预算，默认 `24000` |
| `MEMFORGE_MCP_URL` | | Memforge MCP 端点 URL |
| `MEMFORGE_TOKEN` | | Memforge API Key |
| `TEAMLENS_MCP_URL` | | TeamLens MCP 端点 URL |
| `TEAMLENS_TOKEN` | | TeamLens API Key |
| `DINGTALK_DOCS_MCP_URL` | | 钉钉文档 MCP 端点（key 内嵌在 URL 查询参数，仅 URL 即可启用） |
| `DINGTALK_SHEETS_MCP_URL` | | 钉钉表格 MCP 端点（key 内嵌在 URL 查询参数，仅 URL 即可启用） |

---

## 架构概览

服务提供三条执行路径，共享同一套工具目录和安全层，但编排方式不同：

```
用户请求
  ↓
FastAPI (server.py)
  ├── /chat ──────────────────→ LangGraph Agent 循环（基础路径）
  │                               LLM ↔ 内置工具 + MCP 工具
  │
  ├── /chat/stream ───────────→ RequestAnalyzer
  │                               → 证据检索（≤2 轮）
  │                               → WorkingState / Evidence Pack
  │                               → 可选 grounding
  │                               → SSE 事件流
  │
  └── /pipeline/stream ───────→ 多阶段 PipelineOrchestrator
                                  分类 → 仓库路由 → 搜索 → 分析 → 总结
```

**组件关系**：

| 层级 | 模块 | 职责 |
|---|---|---|
| 入口 | `server.py` | HTTP 路由、认证、SSE 推送 |
| 编排 | `graph.py` / `pipeline.py` / `retrieval.py` | 三条路径的状态机与阶段调度 |
| 分析 | `request_analyzer.py` / `repo_router.py` | 请求意图分析、动态仓库路由 |
| 证据 | `evidence.py` / `grounding.py` | EvidenceItem 收集、覆盖度判断、引用校验 |
| 工具 | `tools*.py` / `mcp_tools.py` | 28 个内置工具 + MCP 远程工具 |
| 安全 | `security.py` / `config/tool_security.yaml` | InputGuard / ToolGuard / OutputGuard |
| 持久化 | `chat_history.py` | SQLite 对话历史 |

**MCP 工具**（运行时依赖连接状态）：

- Memforge：记忆、规则、拓扑、知识库（~50+ 工具）
- TeamLens：需求、Bug、版本、排期（~40+ 工具）
- 两者均连接时合计约 90+ 远程工具

---

## 核心特性

### 证据驱动检索（Evidence-driven Retrieval）

`/chat/stream` 路径采用有界检索架构：

1. `RequestAnalyzer` 解析用户意图，生成检索计划
2. 执行工具调查，保留经权限过滤的原文；`read_evidence` 可按 ID 分页补读
3. 证据预算够时保留全文，不够时按问题选原文片段；`discover_tools` 按需加载授权目录中的工具
4. 完整性复核区分表达缺口和证据缺口；证据不足可定向只读补查后重写，仍遵守原调用预算和权限
5. 显式用户约束独立持久化，避免被长回答挤出历史窗口；可选 `grounding` 校验事实引用

相关模块：`retrieval.py`、`evidence.py`、`grounding.py`、`request_analyzer.py`

### 动态仓库路由（Dynamic Repository Routing）

基于 Memforge 拓扑和知识库语义召回目标仓库，正则关键词仅作低权重兜底：

- `repo_router.py`：统一路由入口
- `config/repos.json`：仓库注册与分支覆盖
- 三条路径（`/chat`、`/chat/stream`、`/pipeline/stream`）共用同一套路由逻辑

### 三层安全防护

| 层级 | 模块 | 说明 |
|---|---|---|
| InputGuard | `security.py` | 输入过滤与敏感信息检测 |
| ToolGuard | `security.py` + `config/tool_security.yaml` | 命令黑名单、路径限制、工具级权限 |
| OutputGuard | `security.py` | 输出审计与敏感内容拦截 |

审计日志可通过 `GET /diagnostics/security-audit` 查看。

### 多模态支持

- `vision.py`：图片分析，默认使用 Gemini；视觉网关的实际可用性需在部署环境验证
- 配置项：`VISION_MODEL`、`DIRECT_VISION_MODEL`、`VISION_ALLOWED_IMAGE_HOSTS`

### 执行预算与无进展保护

- `execution_budget.py`：保留完整分析能力，同时按任务复杂度检测无有效证据的轮次
- `AGENT_MAX_NO_PROGRESS_ROUNDS_*`：连续无有效证据时提前收敛
- `AGENT_MAX_CALLS_PER_TOOL` / `AGENT_MAX_SEARCH_CALLS`：限制单工具和搜索族反复换参调用

### Fast/Strong 模型路由

- `model_router.py`：按阶段和运行时信号选择 Fast 或 Strong 模型
- Strong/Fast 默认均为 `google/gemini-3.8-flash`，文本失败时降级到 `alibaba_alt_1/deepseek-v4-flash-0731`；视觉模型默认使用 Gemini。
- 深入模式启用 `enable_thinking`，输出预算为 16,384 tokens，证据预算默认 96,000 字符，定向补查最多 3 轮；标准模式为 8,000 tokens / 56,000 字符 / 2 轮，复杂任务同样启用推理。
- 路由事件记录请求模型、绑定后实际模型、推理开关和输出预算。参数是否由网关执行需通过实际请求验证。
- 进程/PM2 环境变量优先于 `.env`，防止部署配置被旧 `.env` 覆盖。

---

## 内置工具（28 个）

工具分布在 8 个模块中，由 `agent/tools.py` 的 `ALL_TOOLS` 聚合：

| 类别 | 数量 | 工具 |
|---|---|---|
| 复合分析 | 3 | `deep_code_analyze`, `cross_repo_trace`, `smart_code_read` |
| 通用工具 | 7 | `get_current_time`, `calculator`, `http_request`, `run_shell`, `read_file`, `write_file`, `web_search` |
| 配置查询 | 1 | `query_pangu_config` |
| CodeGraph | 7 | `cg_search`, `cg_callers`, `cg_callees`, `cg_impact`, `cg_context`, `cg_trace`, `cg_explore` |
| 代码仓库 | 5 | `list_repos`, `repo_pull`, `code_search`, `code_read`, `code_blame` |
| 钉钉 | 1 | `dingtalk_notify` |
| SSH | 2 | `ssh_exec`, `ssh_search_log` |
| 技能 | 2 | `list_skills`, `load_skill` |

查看运行时完整工具列表：

```bash
curl -H "Authorization: Bearer <your-token>" http://localhost:8200/tools
```

MCP 工具通过 `GET /mcp/status` 查看连接状态，通过 `POST /mcp/refresh` 手动刷新。

---

## 添加自定义工具

### 步骤

1. 在对应模块中定义新工具（通用工具放 `agent/tools.py`，领域工具放 `tools_*.py`）：

```python
@tool
def my_new_tool(param1: str, param2: int = 10) -> str:
    """工具用途描述（Agent 根据此描述决定何时调用，写清楚）。

    Args:
        param1: 参数说明
        param2: 参数说明，默认值 10
    """
    # 实现逻辑...
    return "结果"
```

2. 将工具加入 `agent/tools.py` 的 `ALL_TOOLS` 列表

3. 如涉及系统操作，在 `config/tool_security.yaml` 中添加 ToolGuard 规则

4. 提交 → 推送 → 服务器拉取重启（见下方部署流程）

### 工具编写要点

- **docstring 是关键**：Agent 靠工具描述决定何时调用，写得越清晰越好
- **参数类型提示**：必须有类型标注，Agent 需要知道参数结构
- **错误处理**：工具内部要 try/catch，返回错误信息而非抛异常
- **输出长度**：返回结果建议控制在 3000 字符以内
- **安全性**：涉及系统操作的工具要加 ToolGuard 规则

### 异步工具

如果工具需要异步 I/O：

```python
@tool
async def async_tool(url: str) -> str:
    """异步请求工具示例。"""
    async with httpx.AsyncClient() as client:
        resp = await client.get(url)
        return resp.text[:2000]
```

---

## 添加 MCP Server

已接入的内部查询服务：

| 服务 | 配置 | Agent 工具前缀 | 优先使用场景 |
|---|---|---|---|
| logsearch | `LOGSEARCH_MCP_URL` + `LOGSEARCH_TOKEN` | `logsearch__` | 通用/Java 日志、按 appkey 定位集群和索引、tunnel |
| sc-mcp | `SC_MCP_URL` + `LOGSEARCH_TOKEN` | `sc_mcp__` | PHP 错误与业务日志、IM TCP、用户/房间信息、黑名单、风控拦截、盘古配置变更历史 |
| dingtalk_docs | `DINGTALK_DOCS_MCP_URL`（key 在 URL 内） | `dingtalk_docs__` | 钉钉在线文档/知识库原文读取：搜索、元信息、Markdown 内容、版本、权限、附件下载 |
| dingtalk_sheets | `DINGTALK_SHEETS_MCP_URL`（key 在 URL 内） | `dingtalk_sheets__` | 钉钉表格只读：工作表列表、CSV/结构化读数、单元格查找、修订追溯 |

地址模板见 `.env.example`。实际凭证只写入被 Git 忽略的 `.env` 或部署环境变量。
logsearch 和 sc-mcp 共用 `LOGSEARCH_TOKEN`，通过 `AI-Task-LLM-User-Token` 请求头发送。
环境变量在进程启动时读取，首次启用或更换凭证需重启；`POST /mcp/refresh` 只刷新工具目录。

logsearch 按 `resolve_cluster_index → get_index_mapping → query_logs` 使用，多个索引候选必须由用户选择。
sc-mcp 专用日志没有环境参数，不能把默认数据当作 alpha；未确认环境时用 logsearch 定位。
PHP 错误日志使用 PRC 时间，IM TCP 使用 UTC 或带时区的 ISO8601。
配置历史用 `search_pangu_config_history`，当前生效值仍用 `query_pangu_config`。

`agent/internal_mcp.py` 维护已核对的 18 个查询工具白名单、证据来源及场景优先级。
远端当前统一返回默认的 `readOnlyHint=false/destructiveHint=true`；这里按已核对的查询契约显式登记只读能力，不批量信任整个服务。新增能力需核对契约后加入白名单。
工具保留原始参数 schema 和远端调用名，对模型暴露带前缀名称，避免 ES `get_document` 与产品文档工具混淆。
场景优先级同时作用于请求分析器和执行工具窗口，分析器超时也保留对应工具。
各 MCP 独立加载/刷新；某个服务失败时保留它的上次目录，其他服务照常更新。
`GET /mcp/status` 的 `server_status` 区分 `connected/error/stale`；`stale` 仅表示目录缓存可用，不保证远端调用成功。

如果要接入新的 MCP Server：

1. 在 `.env` 中添加新 Server 的 URL 和 Token：

```
NEW_SERVER_MCP_URL=http://host:port/mcp
NEW_SERVER_TOKEN=your_token
```

2. 在 `agent/mcp_tools.py` 中添加配置读取：

```python
_new_server_url = os.getenv("NEW_SERVER_MCP_URL", "")
_new_server_token = os.getenv("NEW_SERVER_TOKEN", "")
if _new_server_url and _new_server_token:
    MCP_SERVERS_CONFIG["new_server"] = {
        "url": _new_server_url,
        "transport": "streamable_http",
        "headers": {"Authorization": f"Bearer {_new_server_token}"},
    }
```

3. 在 `.env.example` 中添加模板项（不含实际密钥）

4. 重启服务即可自动加载新 Server 的工具

---

## API 接口

共 29 个端点，按功能分组如下。

### 对话与流式

| 方法 | 路径 | 认证 | 说明 |
|---|---|---|---|
| POST | `/chat` | ✅ | 非流式对话 |
| POST | `/chat/stream` | ✅ | SSE 流式对话（证据驱动） |
| GET | `/chat/status/{thread_id}` | ✅ | 运行状态查询 |
| POST | `/chat/cancel/{thread_id}` | ✅ | 取消运行中任务 |
| POST | `/chat/steer/{thread_id}` | ✅ | 运行中用户纠偏 |
| POST | `/chat/permissions/{thread_id}` | ✅ | 授予会话权限 |
| DELETE | `/chat/permissions/{thread_id}` | ✅ | 撤销权限 |
| GET | `/chat/permissions/{thread_id}` | ✅ | 查看权限 |

### Bug / 工单 / Webhook

| 方法 | 路径 | 认证 | 说明 |
|---|---|---|---|
| POST | `/analyze-bug` | ✅ | Bug 分析 |
| POST | `/webhook/bug-created` | ✅ | Bug 创建 Webhook |
| POST | `/webhook/bug-analyze` | ✅ | Bug 分析 Webhook |
| POST | `/analyze-ticket` | ✅ | 工单分类 |
| POST | `/webhook/solution-analyze` | ✅ | 方案分析 Webhook |
| POST | `/complete` | ✅ | 原始 LLM 补全（无 Agent 循环） |

### 流水线

| 方法 | 路径 | 认证 | 说明 |
|---|---|---|---|
| POST | `/pipeline/stream` | ✅ | 多阶段 SSE 流水线 |

### 任务

| 方法 | 路径 | 认证 | 说明 |
|---|---|---|---|
| GET | `/tasks/{task_id}` | ✅ | 异步任务状态 |
| GET | `/tasks` | ✅ | 任务列表 |

### 对话管理与分享

| 方法 | 路径 | 认证 | 说明 |
|---|---|---|---|
| GET | `/conversations` | ✅ | 对话列表 |
| GET | `/conversations/{thread_id}` | ✅ | 完整对话 |
| POST | `/conversations/{thread_id}/share` | ✅ | 分享整个对话 |
| POST | `/conversations/{thread_id}/turns/{run_id}/share` | ✅ | 分享单轮 |
| GET | `/share/{thread_id}` | ❌ | 公开分享查看 |
| GET | `/share/turn/{share_id}` | ❌ | 公开单轮分享 |

### 运维诊断

| 方法 | 路径 | 认证 | 说明 |
|---|---|---|---|
| GET | `/health` | ❌ | 健康检查 |
| GET | `/models` | ✅ | 模型路由信息 |
| GET | `/tools` | ✅ | 工具清单 |
| POST | `/mcp/refresh` | ✅ | 手动刷新 MCP 工具 |
| GET | `/mcp/status` | ✅ | MCP 连接状态 |
| GET | `/diagnostics/storage` | ✅ | 存储诊断 |
| GET | `/diagnostics/security-audit` | ✅ | 安全审计日志 |

### 请求示例

```bash
# 流式对话（证据驱动路径）
curl -N -X POST http://localhost:8200/chat/stream \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer <your-token>" \
  -d '{"message": "帮我查一下最近的 bug", "thread_id": "optional-thread-id"}'

# 多阶段流水线
curl -N -X POST http://localhost:8200/pipeline/stream \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer <your-token>" \
  -d '{"message": "分析 fproject-api 中 user/login 接口的调用链"}'

# 查看工具列表
curl -H "Authorization: Bearer <your-token>" http://localhost:8200/tools

# MCP 连接状态
curl -H "Authorization: Bearer <your-token>" http://localhost:8200/mcp/status
```

### SSE 事件格式

```
data: {"type": "meta", "thread_id": "uuid"}
data: {"type": "token", "content": "逐字"}
data: {"type": "tool_start", "name": "recall_memory"}
data: {"type": "tool_end", "output": "工具返回结果片段"}
data: {"type": "evidence_item", "id": "ev-...", "source": "knowledge"}
data: {"type": "done"}
```

---

## Eden 数据运营巡检（eden_data_ops）

独立子系统，位于 `scripts/eden_data_ops/`，通过独立 PM2 进程运行（`ecosystem.config.js`）。

### 功能

- 每日自动拉取 Eden 平台 20 份运营报表
- LLM 驱动的异常检测（`llm_analyzer.py`），规则检测作为 fallback（`anomaly_detector.py`）
- 异常时通过钉钉发送告警（`alert_builder.py` + `dingtalk_notify`）
- Agent 驱动的综合分析（`agent_analyzer.py`）
- 代码变更追踪（`code_tracer.py`：grep + git log）

### 模块说明

| 文件 | 职责 |
|---|---|
| `main.py` | 入口，调度每日检测流程 |
| `eden_client.py` | Eden MCP JSON-RPC 客户端 |
| `llm_analyzer.py` | 单报表 LLM 分析引擎 |
| `anomaly_detector.py` | 规则-based 异常检测（fallback） |
| `agent_analyzer.py` | Agent 驱动的多报表综合分析 |
| `alert_builder.py` | 钉钉告警消息构建 |
| `code_tracer.py` | 异常指标关联的代码变更追踪 |
| `context_collector.py` | 变更上下文收集 |
| `config.yaml` | 本地配置（报表列表、阈值等） |

### 部署

Eden 巡检使用独立 PM2 配置，与主服务 `sc-agent` 分开管理：

```bash
# 在服务器上
sudo -u momobot bash -c '
  cd /home/deploy/sc-agent/scripts/eden_data_ops
  pm2 start ecosystem.config.js
'
```

---

## 部署流程

### 日常部署（代码更新）

```bash
# 1. 本地：从最新 main 创建功能分支，测试后提交
git switch main
git pull --ff-only origin main
git switch -c codex/your-change
git add <本次相关文件>
git commit -m "feat: 你的改动描述"
git push -u origin HEAD

# 2. 在 GitLab 创建 MR，由维护者审核并合入 main；禁止直接推送 main

# 3. MR 合并后，服务器拉取并平滑重启
ssh vm-sc-mf-util001.lfga.stage.alpha.momo.com
sudo -u momobot bash -c '
  export HOME=/home/momobot && export PATH=/usr/local/bin:$PATH
  cd /home/deploy/sc-agent
  git switch main
  git pull --ff-only origin main
  pm2 restart ecosystem.config.cjs --only sc-agent --update-env
'
```

### 依赖更新（新增 pip 包时）

在服务器上额外执行：

```bash
sudo -u momobot bash -c '
  cd /home/deploy/sc-agent
  .venv/bin/pip install -r requirements.txt
'
```

### 密钥管理

- 所有密钥在服务器 `/home/deploy/sc-agent/.env` 中维护
- `.env` 被 `.gitignore` 忽略，不会提交到仓库
- 需要新增密钥时：SSH 到服务器编辑 `.env` → 重启

### 查看日志

```bash
# SSH 到服务器后
sudo -u momobot bash -c 'export HOME=/home/momobot && export PATH=/usr/local/bin:$PATH && pm2 logs sc-agent --lines 50'
```

---

## 服务器信息

| 项目 | 值 |
|---|---|
| 主机 | `vm-sc-mf-util001.lfga.stage.alpha.momo.com` |
| 端口 | `8200` |
| 运行用户 | `momobot` |
| 项目路径 | `/home/deploy/sc-agent` |
| Python | `/opt/python311/bin/python3.11` |
| venv | `/home/deploy/sc-agent/.venv` |
| 进程管理 | PM2 |
| PM2 进程 | `sc-agent`（port 8200）+ `sc-agent-cleanup`（weekly cron，清理 90 天以上对话） |
| 数据存储 | SQLite（`data/chat_history.db`） |
| 日志 | `~momobot/.pm2/logs/sc-agent-*.log` |
