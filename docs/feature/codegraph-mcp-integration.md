# CodeGraph MCP 接入文档

## 背景

CodeGraph MCP 将服务器上的 CodeGraph 索引通过 MCP Streamable HTTP 暴露给 Cursor、Codex、Claude Desktop、sc-agent 等客户端。当前服务部署在 `vm-sc-mf-util001.lfga.stage.alpha.momo.com`，已索引约 140+ 个 SoulChill 相关仓库。

这个 MCP 是多仓服务：一个 MCP Server 同时服务多个仓库，客户端安装一次即可查询不同仓库。

## 服务信息

| 项目 | 值 |
| --- | --- |
| MCP 地址 | `http://vm-sc-mf-util001.lfga.stage.alpha.momo.com:3004/mcp` |
| REST 地址 | `http://vm-sc-mf-util001.lfga.stage.alpha.momo.com:3004/api/call` |
| 仓库列表 | `http://vm-sc-mf-util001.lfga.stage.alpha.momo.com:3004/repos` |
| 健康检查 | `http://vm-sc-mf-util001.lfga.stage.alpha.momo.com:3004/health` |
| 认证方式 | `Authorization: Bearer <token>` |
| PM2 进程 | `codegraph-http` |
| 部署路径 | `/home/deploy/sc-agent` |

Token 请使用团队分发的值，不要写入代码仓库。

## 客户端接入

### Cursor

在 `~/.cursor/mcp.json` 或项目根目录 `.cursor/mcp.json` 中添加：

```json
{
  "mcpServers": {
    "codegraph": {
      "url": "http://vm-sc-mf-util001.lfga.stage.alpha.momo.com:3004/mcp",
      "headers": {
        "Authorization": "Bearer <token>"
      }
    }
  }
}
```

保存后执行 `Developer: Reload Window`，让 Cursor 重新拉取工具 schema。

### Codex 或其他 MCP 客户端

按客户端的 MCP Server 配置入口添加 Streamable HTTP 服务：

```json
{
  "codegraph": {
    "url": "http://vm-sc-mf-util001.lfga.stage.alpha.momo.com:3004/mcp",
    "transport": "streamable_http",
    "headers": {
      "Authorization": "Bearer <token>"
    }
  }
}
```

如果客户端已经安装过旧版本配置，通常不需要重新安装，只需要重连 MCP 会话或刷新窗口，使客户端重新获取最新工具 schema。

### sc-agent 后端

sc-agent 作为非 MCP 客户端时，可以走 `/api/call` REST 端点。请求格式：

```bash
curl -X POST http://vm-sc-mf-util001.lfga.stage.alpha.momo.com:3004/api/call \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer <token>" \
  -d '{
    "tool": "codegraph_context",
    "arguments": {
      "repoName": "teamlens",
      "task": "current team logic",
      "maxNodes": 3,
      "includeCode": false
    }
  }'
```

## 可用工具

| 工具 | 用途 | 备注 |
| --- | --- | --- |
| `codegraph_repos` | 搜索已索引仓库 | 不需要传 `repoName` / `projectPath` |
| `codegraph_context` | 根据任务描述获取相关代码上下文 | 推荐优先使用 |
| `codegraph_search` | 按符号名搜索函数、类、方法 | 适合已知关键词 |
| `codegraph_node` | 查看单个符号详情 | 适合精读一个符号 |
| `codegraph_explore` | 批量查看多个相关符号源码 | 适合小范围扩展阅读 |
| `codegraph_trace` | 追踪两个符号之间的调用路径 | 适合分析链路 |
| `codegraph_callers` | 查看谁调用了某个符号 | bridge 直读 SQLite |
| `codegraph_callees` | 查看某个符号调用了什么 | bridge 直读 SQLite |
| `codegraph_impact` | 分析修改某符号的影响面 | bridge 直读 SQLite |

## 多仓调用规范

除 `codegraph_repos` 外，所有 `codegraph_*` 工具调用都必须传 `repoName` 或 `projectPath`。

推荐优先使用 `repoName`：

```json
{
  "name": "codegraph_context",
  "arguments": {
    "repoName": "teamlens",
    "task": "team-specific configuration",
    "maxNodes": 5
  }
}
```

也可以使用 `group/repo`：

```json
{
  "name": "codegraph_search",
  "arguments": {
    "repoName": "soulchill/room-web",
    "query": "RoomController"
  }
}
```

`projectPath` 仅用于明确指定已索引仓库的精确路径：

```json
{
  "name": "codegraph_context",
  "arguments": {
    "projectPath": "/home/momobot/repos/soulchill/teamlens",
    "task": "current team logic"
  }
}
```

不再支持通过安装配置里的 `X-Project-Path` 固定仓库。仓库选择必须跟随每次工具调用传入，避免一个 MCP 在多仓场景下查错仓库。

## 仓库发现

不确定仓库名时，先调用 `codegraph_repos`：

```json
{
  "name": "codegraph_repos",
  "arguments": {
    "query": "teamlens",
    "limit": 10
  }
}
```

REST 验证：

```bash
curl -s http://vm-sc-mf-util001.lfga.stage.alpha.momo.com:3004/api/call \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer <token>" \
  -d '{
    "tool": "codegraph_repos",
    "arguments": { "query": "teamlens", "limit": 10 }
  }'
```

也可以查看完整仓库列表：

```bash
curl -s http://vm-sc-mf-util001.lfga.stage.alpha.momo.com:3004/repos \
  -H "Authorization: Bearer <token>" | python3 -m json.tool
```

## 路径与别名规则

### repoName

`repoName` 支持：

| 输入 | 说明 |
| --- | --- |
| `teamlens` | 按短仓库名搜索 |
| `room-web` | 按短仓库名搜索 |
| `soulchill/teamlens` | 按 group/repo 搜索 |

### projectPath

`projectPath` 必须精确命中一个包含 `.codegraph/codegraph.db` 的已索引仓库目录。

如果传入错误路径，bridge 不会按 basename 自动猜测仓库，而是返回错误和候选建议。例如：

```json
{
  "error": "Cannot resolve indexed repository \"/home/momobot/repos/soulchill/fproject-api\". Did you mean: fproject-api?"
}
```

### 显式历史别名

为兼容历史路径，bridge 支持受控 alias。当前内置：

| 输入 | 解析到 |
| --- | --- |
| `/home/momobot/repos/live/fproject-api` | `/home/momobot/repos/fproject-api` |
| `live/fproject-api` | `/home/momobot/repos/fproject-api` |

别名命中时，返回头会同时展示请求路径和实际路径：

```markdown
## CodeGraph Project
- requestedPath: /home/momobot/repos/live/fproject-api
- resolvedPath: /home/momobot/repos/fproject-api
- branch: master
- commit: 3a50be28d7fe
```

如果需要新增别名，由服务维护者在 `CODEGRAPH_PROJECT_ALIASES` 中配置，支持 JSON 对象或逗号分隔的 `from=to`：

```bash
CODEGRAPH_PROJECT_ALIASES='{"/old/path/repo":"/home/momobot/repos/group/repo","old/repo":"group/repo"}'
```

## 结果自检

每次 codegraph 返回都会带项目头：

```markdown
## CodeGraph Project
- path: /home/momobot/repos/soulchill/teamlens
- branch: main
- commit: 86eacb7d610d
```

接入方必须检查：

1. `path` 或 `resolvedPath` 是否是目标仓库。
2. `branch` 是否符合本次分析环境。
3. `commit` 是否符合预期版本。
4. 如果出现 `requestedPath` / `resolvedPath`，确认 alias 是否符合预期。

如果目标是线上代码分析，通常应确认返回分支是 `master` 或对应线上分支；如果目标是测试环境分析，应确认分支是测试分支。

## 常见调用示例

### 查任务相关代码

```json
{
  "name": "codegraph_context",
  "arguments": {
    "repoName": "teamlens",
    "task": "Find team-specific business logic",
    "maxNodes": 5,
    "includeCode": true
  }
}
```

### 搜索符号

```json
{
  "name": "codegraph_search",
  "arguments": {
    "repoName": "room-web",
    "query": "RoomController",
    "kind": "class",
    "limit": 10
  }
}
```

### 查看调用方

```json
{
  "name": "codegraph_callers",
  "arguments": {
    "repoName": "fproject-api",
    "symbol": "renderJson",
    "limit": 20
  }
}
```

### 查看影响面

```json
{
  "name": "codegraph_impact",
  "arguments": {
    "repoName": "user-web",
    "symbol": "getUserProfile",
    "depth": 2
  }
}
```

### 追踪调用链

```json
{
  "name": "codegraph_trace",
  "arguments": {
    "repoName": "room-web",
    "from": "handleRequest",
    "to": "saveToDb"
  }
}
```

## 验证接入

### 1. 检查服务健康

```bash
curl -s http://vm-sc-mf-util001.lfga.stage.alpha.momo.com:3004/health
```

预期返回：

```json
{
  "status": "ok"
}
```

### 2. 搜索仓库

```bash
curl -s http://vm-sc-mf-util001.lfga.stage.alpha.momo.com:3004/api/call \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer <token>" \
  -d '{
    "tool": "codegraph_repos",
    "arguments": { "query": "teamlens", "limit": 5 }
  }'
```

预期包含：

```markdown
- **soulchill/teamlens**
  path: `/home/momobot/repos/soulchill/teamlens`
```

### 3. 查询代码上下文

```bash
curl -s http://vm-sc-mf-util001.lfga.stage.alpha.momo.com:3004/api/call \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer <token>" \
  -d '{
    "tool": "codegraph_context",
    "arguments": {
      "repoName": "teamlens",
      "task": "current team logic",
      "maxNodes": 1,
      "includeCode": false
    }
  }'
```

预期返回头包含：

```markdown
## CodeGraph Project
- path: /home/momobot/repos/soulchill/teamlens
- branch: main
```

### 4. 验证漏传仓库会失败

```bash
curl -s http://vm-sc-mf-util001.lfga.stage.alpha.momo.com:3004/api/call \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer <token>" \
  -d '{
    "tool": "codegraph_context",
    "arguments": {
      "task": "current team logic"
    }
  }'
```

预期返回：

```json
{
  "error": "Missing repoName/projectPath..."
}
```

## 排障

### 客户端看不到 repoName / projectPath 参数

客户端可能仍缓存旧 schema。处理方式：

1. 重连 MCP Server。
2. Reload Window 或重启客户端。
3. 再次查看 `tools/list`。

### 返回 Missing repoName/projectPath

说明调用时没有传仓库。除 `codegraph_repos` 外，所有 codegraph 工具都必须传 `repoName` 或 `projectPath`。

### 返回 Cannot resolve indexed repository

常见原因：

1. 仓库名拼错。
2. 仓库尚未在服务器索引。
3. `projectPath` 不是精确路径。
4. 历史路径没有配置 alias。

先调用 `codegraph_repos` 搜索候选仓库；如果确实没有索引，需要在目标仓库执行 `codegraph init -i` 后重启或等待 bridge 发现。

### 返回内容来自错误仓库

先看返回头中的 `path` / `resolvedPath`。如果不符合预期：

1. 停止使用该结果。
2. 改用更明确的 `repoName: "group/repo"` 或精确 `projectPath`。
3. 如涉及历史路径，确认 alias 是否配置正确。

### 分支不符合预期

CodeGraph 读取的是服务器本地仓库当前分支和索引。如果返回头中的 `branch` 不符合分析目标，需要先在服务器切换目标仓库分支并确保索引同步。

## 维护说明

### 部署更新

```bash
ssh vm-sc-mf-util001.lfga.stage.alpha.momo.com
sudo -u momobot bash -lc '
  cd /home/deploy/sc-agent &&
  git pull origin main &&
  node --check codegraph-http-bridge/server.js &&
  pm2 restart codegraph-http
'
```

### 查看状态

```bash
sudo -u momobot bash -lc 'pm2 status codegraph-http'
sudo -u momobot bash -lc 'pm2 logs codegraph-http --lines 50'
```

### 新增仓库索引

在目标仓库目录执行：

```bash
cd /home/momobot/repos/<group>/<repo>
node /home/momobot/repos/codegraph-fork/dist/bin/codegraph.js init -i .
```

完成后可以通过 `codegraph_repos` 或 `/repos` 验证是否已发现。

## 接入原则

1. MCP 安装配置不绑定仓库。
2. 每次工具调用显式传 `repoName` 或 `projectPath`。
3. 优先用 `repoName`；需要消除歧义时用 `group/repo`。
4. `projectPath` 必须精确，只有显式 alias 可以转换。
5. 每次使用结果前检查 `path / branch / commit`。
6. 不要恢复静默 basename fallback。
