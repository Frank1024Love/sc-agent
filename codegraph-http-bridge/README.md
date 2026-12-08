#  CodeGraph HTTP Bridge

将服务器上的 codegraph 索引通过 MCP (Model Context Protocol) 暴露给 Cursor、Claude Desktop 等客户端，支持 140+ 仓库的跨项目代码智能查询。

## 架构

```
Cursor / Claude Desktop / sc-agent
    │
    │ POST /mcp (MCP Streamable HTTP)
    │ Authorization: Bearer <token>
    ▼
┌─────────────────────────────────────────────────┐
│  codegraph-http-bridge (Node.js 24 + Express)   │
│                                                  │
│  ┌──────────────────┐  ┌─────────────────────┐  │
│  │  MCPSession       │  │  Custom Tools       │  │
│  │  (npm package)    │  │  (node:sqlite)      │  │
│  │                   │  │                     │  │
│  │  • context        │  │  • callers          │  │
│  │  • search         │  │  • callees          │  │
│  │  • explore        │  │  • impact           │  │
│  │  • node           │  │                     │  │
│  │  • trace          │  │                     │  │
│  └───────┬───────────┘  └──────────┬──────────┘  │
│          │                         │             │
│          ▼                         ▼             │
│    .codegraph/codegraph.db (SQLite per project)  │
│    ├── project-A/                                │
│    ├── project-B/                                │
│    └── ... (140 projects)                        │
└─────────────────────────────────────────────────┘
```

## 可用工具（8 个）


| 工具                  | 来源        | 延迟       | 用途                      |
| ------------------- | --------- | -------- | ----------------------- |
| `codegraph_context` | npm 包     | 10-60ms  | 为任务/问题构建代码上下文（**首选工具**） |
| `codegraph_search`  | npm 包     | 5-20ms   | 按名称搜索符号                 |
| `codegraph_explore` | npm 包     | 20-80ms  | 批量查看多个符号的源码             |
| `codegraph_node`    | npm 包     | 5-15ms   | 单个符号的签名和位置              |
| `codegraph_trace`   | npm 包     | 20-100ms | 两个符号之间的调用路径             |
| `codegraph_callers` | SQLite 直查 | 10-50ms  | 查找谁调用了某个符号              |
| `codegraph_callees` | SQLite 直查 | 10-50ms  | 查找某个符号调用了什么             |
| `codegraph_impact`  | SQLite 直查 | 20-100ms | 修改影响面分析（BFS）            |


## 接入方式

### Cursor IDE

在 `~/.cursor/mcp.json`（全局）或项目根目录 `.cursor/mcp.json` 中添加：

```json
{
  "mcpServers": {
    "codegraph": {
      "url": "http://vm-sc-mf-util001.lfga.stage.alpha.momo.com:3004/mcp",
      "headers": {
        "Authorization": "Bearer soulchill-team-2026"
      }
    }
  }
}
```

> **保存后需要重启 Cursor（Cmd+Shift+P → Developer: Reload Window）**

### Claude Desktop

在 Claude Desktop 设置 → MCP Servers 中添加相同配置。

### 其他 Agent（REST API）

除 MCP 协议外，bridge 还提供 `/api/call` REST 端点，适合非 MCP 客户端：

```bash
curl -X POST http://vm-sc-mf-util001.lfga.stage.alpha.momo.com:3004/api/call \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer soulchill-team-2026" \
  -d '{
    "tool": "codegraph_callers",
    "arguments": { "repoName": "fproject-api", "symbol": "renderJson", "limit": 10 }
  }'
```

## 多项目使用

### 每次工具调用必须指定仓库

本服务是多仓库 MCP，安装配置中不绑定仓库。所有 codegraph 工具调用都必须传 `repoName` 或 `projectPath`：

```json
{
  "name": "codegraph_callers",
  "arguments": {
    "repoName": "user-web",
    "symbol": "getUserProfile",
    "limit": 20
  }
}
```

如果不确定仓库名，先调用 `codegraph_repos` 搜索：

```json
{ "query": "teamlens", "limit": 10 }
```

也可以使用 `projectPath` 指定已索引仓库的精确绝对路径，`projectPath` 优先于 `repoName`。如果路径没有对应 `.codegraph/codegraph.db`，调用会失败并提示候选仓库；只有显式配置的历史别名会被解析到 canonical 路径。

支持的仓库定位格式：


| 输入                                           | 解析结果                                    |
| -------------------------------------------- | --------------------------------------- |
| `projectPath: "/home/momobot/repos/soulchill/room-web"` | 精确绝对路径直接使用 |
| `repoName: "soulchill/room-web"`             | 按仓库相对路径解析                              |
| `repoName: "fproject-api"`                   | 按短名称搜索（2 级深度）                         |
| `repoName: "room-web"`                       | 按短名称搜索                                  |

内置历史别名：

| 输入 | 解析结果 |
| --- | --- |
| `/home/momobot/repos/live/fproject-api` | `/home/momobot/repos/fproject-api` |
| `live/fproject-api` | `/home/momobot/repos/fproject-api` |

可以用 `CODEGRAPH_PROJECT_ALIASES` 追加别名，支持 JSON 对象或逗号分隔的 `from=to`：

```bash
CODEGRAPH_PROJECT_ALIASES='{"/old/path/repo":"/home/momobot/repos/group/repo","old/repo":"group/repo"}'
```

别名命中时，工具返回头会同时展示 `requestedPath` 和 `resolvedPath`。


## 工具使用示例

### codegraph_context（推荐首选）

```json
{ "repoName": "user-web", "task": "user login flow" }
```

### codegraph_callers

```json
{ "repoName": "fproject-api", "symbol": "sendReward", "limit": 20 }
```

### codegraph_callees

```json
{ "repoName": "room-web", "symbol": "shareRoom" }
```

### codegraph_impact

```json
{ "repoName": "user-web", "symbol": "getUserProfile", "depth": 2 }
```

### codegraph_trace

```json
{ "repoName": "room-web", "from": "handleRequest", "to": "saveToDb" }
```

### codegraph_search

```json
{ "repoName": "user-web", "query": "UserService", "kind": "class" }
```

### codegraph_explore

```json
{ "repoName": "room-web", "query": "AuthService loginUser SessionManager" }
```

## 已索引仓库

当前共 **141 个仓库**已建立 codegraph 索引。查看完整列表：

```bash
curl -s http://vm-sc-mf-util001.lfga.stage.alpha.momo.com:3004/repos \
  -H "Authorization: Bearer soulchill-team-2026" | python3 -m json.tool
```

主要仓库：


| 仓库                       | 技术栈  | 索引大小   |
| ------------------------ | ---- | ------ |
| fproject-api             | PHP  | 150 MB |
| kez/api                  | PHP  | 118 MB |
| liveapi                  | PHP  | 108 MB |
| live-sc-admin            | PHP  | 50 MB  |
| soulchill/im-service     | Java | 43 MB  |
| soulchill/live-sc-salary | Java | 35 MB  |
| soulchill/game-pulse     | Java | 23 MB  |
| soulchill/room-web       | Java | 15 MB  |
| soulchill/user-web       | Java | 12 MB  |


## 注意事项

### PHP 动态调用（已通过 Fork 修复）

PHP 代码中的链式动态属性调用（如 `$this->ctx->im->group->sendGroupMsgSingle()`）原本无法被 AST 解析器识别。

**当前状态：已修复。** 服务器部署的是 [hou3301-byte/codegraph](https://github.com/hou3301-byte/codegraph) fork，包含以下增强：

1. **@property PHPDoc 解析**：自动读取类 docblock 中的 `@property` 注解，生成 `references` 边
2. **属性链 calls 合成**：扫描 `$this->prop->method()` 模式，合成跨类 `calls` 边
3. **接口桥接**：当 `@property` 类型是接口时，自动桥接到具体实现

验证示例：`sendGroupMsgSingle` 修复前 0 个调用者 → 修复后 12 个调用者。

> 限制：每个类最多解析 200 个 `@property` 注解（`MAX_PHP_PROPERTIES_PER_CLASS`）。目前最大的类 `Im_Ctx` 有 62 个，远未触达上限。

### 索引同步

- codegraph 索引通过 file watcher 自动同步，代码变更后约 1 秒更新
- 手动全量重建索引：`codegraph init -i`（在项目目录下执行）

## 管理端点


| 端点          | 方法   | 用途            |
| ----------- | ---- | ------------- |
| `/health`   | GET  | 健康检查 + 引擎统计   |
| `/repos`    | GET  | 列出所有已索引仓库     |
| `/mcp`      | POST | MCP 协议端点      |
| `/api/call` | POST | REST API 直接调用 |


## 部署信息

- **服务器**：`vm-sc-mf-util001.lfga.stage.alpha.momo.com`
- **端口**：3004
- **进程管理**：PM2（momobot 用户）
- **Node 版本**：24（需要 `node:sqlite` 支持）
- **Codegraph 版本**：[hou3301-byte/codegraph](https://github.com/hou3301-byte/codegraph) fork（基于 v0.9.7，含 PHP @property 增强）
- **Fork 路径**：`/home/momobot/repos/codegraph-fork`（通过 symlink 替代全局 npm 包）
- **预热项目**：fproject-api、room-web、user-web

```bash
# 查看状态
sudo -u momobot bash -lc 'pm2 status codegraph-http'

# 查看日志
sudo -u momobot bash -lc 'pm2 logs codegraph-http --lines 50'

# 重启
sudo -u momobot bash -lc 'pm2 restart codegraph-http'
```

### 更新 Codegraph Fork

```bash
# 拉取最新代码
cd /home/momobot/repos/codegraph-fork
git pull && npm run build

# 重启服务生效
pm2 restart codegraph-http

# 重建 PHP 项目索引（如有 resolution 逻辑变更）
NODE=/home/momobot/.local/node24/bin/node
CG=/home/momobot/repos/codegraph-fork/dist/bin/codegraph.js
cd /home/momobot/repos/fproject-api && $NODE $CG index --force
```
