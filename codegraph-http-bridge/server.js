'use strict';

/**
 * CodeGraph HTTP Bridge
 *
 * Exposes the codegraph MCP server over Streamable HTTP so team members can
 * connect from Cursor/agents via a simple URL. Reuses the existing MCPEngine
 * and MCPSession from the installed codegraph package — zero source modification.
 *
 * Protocol: MCP Streamable HTTP (POST /mcp)
 * Auth: Bearer token via Authorization header
 * Multi-project: every tool call must pass repoName or projectPath.
 *
 * Engine management: LRU cache of MCPEngine instances. Engines are loaded
 * on-demand when a project is first accessed and evicted when the cache
 * exceeds MAX_ENGINES. This keeps memory bounded while supporting 100+ repos.
 *
 * Custom tools: callers/callees/impact are implemented via direct SQLite reads
 * (node:sqlite) since the upstream npm package only registers 5 MCP tools.
 */

const express = require('express');
const { randomUUID } = require('crypto');
const path = require('path');
const fs = require('fs');
const { DatabaseSync } = require('node:sqlite');
const { execFileSync } = require('child_process');

// ─── Configuration ──────────────────────────────────────────────────────────

function normalizeProjectAliasKey(value) {
  return String(value || '').trim().replace(/\/+$/, '');
}

function parseProjectAliases(raw = '') {
  const aliases = new Map([
    ['/home/momobot/repos/live/fproject-api', '/home/momobot/repos/fproject-api'],
    ['live/fproject-api', '/home/momobot/repos/fproject-api'],
  ]);

  const text = String(raw || '').trim();
  if (!text) return aliases;

  try {
    const parsed = JSON.parse(text);
    if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) {
      for (const [from, to] of Object.entries(parsed)) {
        aliases.set(normalizeProjectAliasKey(from), String(to).trim());
      }
      return aliases;
    }
  } catch (_err) {
    // Fall through to comma-separated from=to parsing.
  }

  for (const pair of text.split(',')) {
    const idx = pair.indexOf('=');
    if (idx <= 0) continue;
    const from = normalizeProjectAliasKey(pair.slice(0, idx));
    const to = pair.slice(idx + 1).trim();
    if (from && to) aliases.set(from, to);
  }
  return aliases;
}

const CONFIG = {
  port: parseInt(process.env.CODEGRAPH_HTTP_PORT || '3004', 10),
  token: process.env.CODEGRAPH_HTTP_TOKEN || '',
  // Base directory for repo discovery
  reposRoot: process.env.CODEGRAPH_REPOS_ROOT || '/home/momobot/repos',
  // Max number of engines kept in memory (LRU eviction beyond this)
  maxEngines: parseInt(process.env.CODEGRAPH_MAX_ENGINES || '10', 10),
  // Session idle timeout (ms)
  sessionTtlMs: parseInt(process.env.CODEGRAPH_SESSION_TTL_MS || '600000', 10),
  // Codegraph package path (auto-detected if globally installed)
  codegraphPath: process.env.CODEGRAPH_PKG_PATH || '',
  // Optional: comma-separated project paths to pre-warm on startup
  preWarmProjects: (process.env.CODEGRAPH_PREWARM || '').split(',').filter(Boolean),
  // Optional aliases, JSON object or comma-separated from=to pairs.
  projectAliases: parseProjectAliases(process.env.CODEGRAPH_PROJECT_ALIASES || ''),
};

// ─── Custom Tools (Direct SQLite) ───────────────────────────────────────────

const PROJECT_INPUT_PROPERTIES = {
  repoName: {
    type: 'string',
    description: 'Repository name or relative repo id to query (e.g. "teamlens", "soulchill/room-web"). Required unless projectPath is provided.',
  },
  projectPath: {
    type: 'string',
    description: 'Exact absolute indexed repository path. Takes precedence over repoName. Known legacy aliases may resolve to a canonical indexed path.',
  },
};

const PROJECT_INPUT_ANY_OF = [
  { required: ['repoName'] },
  { required: ['projectPath'] },
];

const CUSTOM_TOOLS_SCHEMA = [
  {
    name: 'codegraph_repos',
    description: 'Search indexed repositories available through this multi-repo CodeGraph MCP. Use this first when you are unsure which repoName to pass.',
    inputSchema: {
      type: 'object',
      properties: {
        query: { type: 'string', description: 'Optional repository name/path filter, e.g. "teamlens" or "room".' },
        limit: { type: 'number', description: 'Maximum results (default: 20)', default: 20 },
      },
    },
  },
  {
    name: 'codegraph_callers',
    description: 'Find all callers of a symbol in the specified repository — "who calls this function/method?"',
    inputSchema: {
      type: 'object',
      properties: {
        ...PROJECT_INPUT_PROPERTIES,
        symbol: { type: 'string', description: 'Symbol name to find callers of (e.g., "sendGroupMsg", "getUserProfile")' },
        limit: { type: 'number', description: 'Maximum results (default: 20)', default: 20 },
      },
      required: ['symbol'],
      anyOf: PROJECT_INPUT_ANY_OF,
    },
  },
  {
    name: 'codegraph_callees',
    description: 'Find what a symbol calls in the specified repository — "what does this function call?"',
    inputSchema: {
      type: 'object',
      properties: {
        ...PROJECT_INPUT_PROPERTIES,
        symbol: { type: 'string', description: 'Symbol name to find callees of' },
        limit: { type: 'number', description: 'Maximum results (default: 20)', default: 20 },
      },
      required: ['symbol'],
      anyOf: PROJECT_INPUT_ANY_OF,
    },
  },
  {
    name: 'codegraph_impact',
    description: 'Analyze impact of changing a symbol in the specified repository — BFS traversal of callers graph to find what would break.',
    inputSchema: {
      type: 'object',
      properties: {
        ...PROJECT_INPUT_PROPERTIES,
        symbol: { type: 'string', description: 'Symbol name to analyze impact for' },
        depth: { type: 'number', description: 'Max traversal depth (default: 2)', default: 2 },
      },
      required: ['symbol'],
      anyOf: PROJECT_INPUT_ANY_OF,
    },
  },
];

const CUSTOM_TOOL_NAMES = new Set(CUSTOM_TOOLS_SCHEMA.map(t => t.name));

// Tools implemented by the upstream codegraph engine itself. The installed
// engine handles these via tools/call but older engine versions omit them
// from tools/list, so we advertise the schemas here and let calls pass
// through to the engine session (do NOT add these to CUSTOM_TOOL_NAMES).
const ENGINE_PASSTHROUGH_TOOLS_SCHEMA = [
  {
    name: 'codegraph_search',
    description: 'Search code symbols (functions, classes, methods, interfaces, variables) by name or signature fragment in the specified repository.',
    inputSchema: {
      type: 'object',
      properties: {
        ...PROJECT_INPUT_PROPERTIES,
        query: { type: 'string', description: 'Search keyword (symbol name or signature fragment)' },
        kind: { type: 'string', description: 'Filter by symbol kind: function, class, method, interface, variable' },
        limit: { type: 'number', description: 'Maximum results (default: 10)', default: 10 },
      },
      required: ['query'],
      anyOf: PROJECT_INPUT_ANY_OF,
    },
  },
  {
    name: 'codegraph_node',
    description: 'Get detailed information about a single symbol (signature, location, docstring, source) in the specified repository.',
    inputSchema: {
      type: 'object',
      properties: {
        ...PROJECT_INPUT_PROPERTIES,
        symbol: { type: 'string', description: 'Fully qualified or unique short name of the symbol' },
      },
      required: ['symbol'],
      anyOf: PROJECT_INPUT_ANY_OF,
    },
  },
  {
    name: 'codegraph_files',
    description: 'Show the file structure of the project (directory tree + symbol count per file).',
    inputSchema: {
      type: 'object',
      properties: {
        ...PROJECT_INPUT_PROPERTIES,
      },
      anyOf: PROJECT_INPUT_ANY_OF,
    },
  },
  {
    name: 'codegraph_status',
    description: 'Show CodeGraph index status (file count, node count, edge count, database size).',
    inputSchema: {
      type: 'object',
      properties: {
        ...PROJECT_INPUT_PROPERTIES,
      },
      anyOf: PROJECT_INPUT_ANY_OF,
    },
  },
];

function getProjectGitState(projectPath) {
  try {
    const branch = execFileSync('git', ['rev-parse', '--abbrev-ref', 'HEAD'], {
      cwd: projectPath,
      encoding: 'utf8',
      stdio: ['ignore', 'pipe', 'ignore'],
      timeout: 3000,
    }).trim();
    const head = execFileSync('git', ['rev-parse', 'HEAD'], {
      cwd: projectPath,
      encoding: 'utf8',
      stdio: ['ignore', 'pipe', 'ignore'],
      timeout: 3000,
    }).trim();
    return { branch, head, key: `${branch}:${head}` };
  } catch (_err) {
    const dbPath = path.join(projectPath, '.codegraph', 'codegraph.db');
    const mtime = fs.existsSync(dbPath) ? fs.statSync(dbPath).mtimeMs : 0;
    return { branch: 'unknown', head: 'unknown', key: `nogit:${mtime}` };
  }
}

function sameProjectState(a, b) {
  return a?.key === b?.key;
}

function formatProjectHeader(projectPath, resolution = {}) {
  const state = getProjectGitState(projectPath);
  const lines = ['## CodeGraph Project'];
  if (resolution.requestedPath && resolution.requestedPath !== projectPath) {
    lines.push(`- requestedPath: ${resolution.requestedPath}`);
    lines.push(`- resolvedPath: ${projectPath}`);
    if (resolution.aliasTarget && resolution.aliasTarget !== projectPath) {
      lines.push(`- aliasTarget: ${resolution.aliasTarget}`);
    }
  } else {
    lines.push(`- path: ${projectPath}`);
  }
  lines.push(
    `- branch: ${state.branch}`,
    `- commit: ${state.head === 'unknown' ? 'unknown' : state.head.slice(0, 12)}`,
    '',
    '---',
    '',
  );
  return lines.join('\n');
}

function withProjectHeader(text, projectPath, resolution = {}) {
  return `${formatProjectHeader(projectPath, resolution)}${text || ''}`;
}

const MULTI_REPO_SUFFIX = 'Requires repoName or projectPath because this MCP serves multiple repositories.';

function addProjectInputsToTool(tool) {
  if (!tool || tool.name === 'codegraph_repos' || !tool.name?.startsWith('codegraph_')) {
    return tool;
  }
  const inputSchema = tool.inputSchema || { type: 'object', properties: {} };
  inputSchema.type ||= 'object';
  inputSchema.properties ||= {};
  inputSchema.properties = {
    ...inputSchema.properties,
    ...PROJECT_INPUT_PROPERTIES,
  };
  inputSchema.anyOf = PROJECT_INPUT_ANY_OF;
  tool.inputSchema = inputSchema;
  if (!tool.description?.includes(MULTI_REPO_SUFFIX)) {
    tool.description = `${tool.description || ''} ${MULTI_REPO_SUFFIX}`.trim();
  }
  return tool;
}

class CodeGraphSQLite {
  constructor() {
    this._dbCache = new Map();
  }

  _getDb(projectPath) {
    const dbPath = path.join(projectPath, '.codegraph', 'codegraph.db');
    if (!fs.existsSync(dbPath)) return null;

    const state = getProjectGitState(projectPath);
    const cached = this._dbCache.get(projectPath);
    if (cached && sameProjectState(cached.state, state)) return cached.db;
    if (cached) {
      try { cached.db.close(); } catch (_err) {}
      this._dbCache.delete(projectPath);
    }

    const db = new DatabaseSync(dbPath, { readOnly: true });
    db.exec('PRAGMA journal_mode=WAL');
    this._dbCache.set(projectPath, { db, state });
    return db;
  }

  _findNode(db, symbol) {
    let row = db.prepare('SELECT id, name, kind, file_path, start_line FROM nodes WHERE name = ? LIMIT 1').get(symbol);
    if (!row) {
      row = db.prepare('SELECT id, name, kind, file_path, start_line FROM nodes WHERE name LIKE ? ORDER BY length(name) LIMIT 1').get(`${symbol}%`);
    }
    return row || null;
  }

  callers(projectPath, symbol, limit = 20) {
    const db = this._getDb(projectPath);
    if (!db) return { error: `No codegraph index at: ${projectPath}` };

    const node = this._findNode(db, symbol);
    if (!node) return { callers: [], symbol, error: 'Symbol not found' };

    const rows = db.prepare(`
      SELECT n.name, n.kind, n.file_path, n.start_line, n.signature
      FROM edges e
      JOIN nodes n ON n.id = e.source
      WHERE e.target = ? AND e.kind = 'calls'
      LIMIT ?
    `).all(node.id, limit);

    return { callers: rows, symbol, file: node.file_path, line: node.start_line, count: rows.length };
  }

  callees(projectPath, symbol, limit = 20) {
    const db = this._getDb(projectPath);
    if (!db) return { error: `No codegraph index at: ${projectPath}` };

    const node = this._findNode(db, symbol);
    if (!node) return { callees: [], symbol, error: 'Symbol not found' };

    const rows = db.prepare(`
      SELECT n.name, n.kind, n.file_path, n.start_line, n.signature
      FROM edges e
      JOIN nodes n ON n.id = e.target
      WHERE e.source = ? AND e.kind = 'calls'
      LIMIT ?
    `).all(node.id, limit);

    return { callees: rows, symbol, file: node.file_path, line: node.start_line, count: rows.length };
  }

  impact(projectPath, symbol, maxDepth = 2) {
    const db = this._getDb(projectPath);
    if (!db) return { error: `No codegraph index at: ${projectPath}` };

    const node = this._findNode(db, symbol);
    if (!node) return { impacted: [], symbol, error: 'Symbol not found' };

    const visited = new Set();
    const result = [];
    const queue = [{ id: node.id, depth: 0 }];
    const stmt = db.prepare(`
      SELECT n.id, n.name, n.kind, n.file_path, n.start_line, n.signature
      FROM edges e JOIN nodes n ON n.id = e.source
      WHERE e.target = ? AND e.kind = 'calls'
    `);

    while (queue.length > 0) {
      const { id, depth } = queue.shift();
      if (visited.has(id) || depth > maxDepth) continue;
      visited.add(id);

      const callers = stmt.all(id);
      for (const caller of callers) {
        if (!visited.has(caller.id)) {
          result.push({ name: caller.name, kind: caller.kind, file: caller.file_path, line: caller.start_line, depth: depth + 1 });
          queue.push({ id: caller.id, depth: depth + 1 });
        }
      }
    }

    return { impacted: result, symbol, file: node.file_path, line: node.start_line, count: result.length, depth: maxDepth };
  }

  handleTool(toolName, args, projectResolution = null) {
    const projectPath = args.projectPath ? resolveProjectPath(args.projectPath) : null;
    if (!projectPath) {
      return { error: 'Missing repoName/projectPath. This CodeGraph MCP serves multiple repositories; specify one for every tool call.' };
    }
    projectResolution ||= { projectPath };

    switch (toolName) {
      case 'codegraph_callers':
        return { ...this.callers(projectPath, args.symbol, args.limit || 20), projectPath, projectResolution };
      case 'codegraph_callees':
        return { ...this.callees(projectPath, args.symbol, args.limit || 20), projectPath, projectResolution };
      case 'codegraph_impact':
        return { ...this.impact(projectPath, args.symbol, args.depth || 2), projectPath, projectResolution };
      default:
        return { error: `Unknown custom tool: ${toolName}` };
    }
  }

  formatResult(data) {
    if (data.error && !data.callers && !data.callees && !data.impacted) {
      return data.error;
    }

    const lines = [];
    if (data.projectPath) {
      lines.push(formatProjectHeader(data.projectPath, data.projectResolution));
    }
    if (data.callers) {
      lines.push(`## Callers of ${data.symbol} (${data.file}:${data.line})\n`);
      if (data.callers.length === 0) {
        lines.push('No callers found (may be called via dynamic dispatch).');
      } else {
        lines.push(`Found ${data.count} caller(s):\n`);
        for (const c of data.callers) {
          lines.push(`- **${c.name}** (${c.kind}) — ${c.file_path}:${c.start_line}`);
          if (c.signature) lines.push(`  \`${c.signature}\``);
        }
      }
    } else if (data.callees) {
      lines.push(`## Callees of ${data.symbol} (${data.file}:${data.line})\n`);
      if (data.callees.length === 0) {
        lines.push('No callees found.');
      } else {
        lines.push(`Found ${data.count} callee(s):\n`);
        for (const c of data.callees) {
          lines.push(`- **${c.name}** (${c.kind}) — ${c.file_path}:${c.start_line}`);
          if (c.signature) lines.push(`  \`${c.signature}\``);
        }
      }
    } else if (data.impacted) {
      lines.push(`## Impact Analysis: ${data.symbol} (${data.file}:${data.line})\n`);
      lines.push(`Depth: ${data.depth} | Impacted: ${data.count} symbol(s)\n`);
      if (data.impacted.length === 0) {
        lines.push('No upstream callers found.');
      } else {
        const byDepth = {};
        for (const item of data.impacted) {
          (byDepth[item.depth] ||= []).push(item);
        }
        for (const [d, items] of Object.entries(byDepth)) {
          lines.push(`\n### Depth ${d}:`);
          for (const item of items) {
            lines.push(`- **${item.name}** (${item.kind}) — ${item.file}:${item.line}`);
          }
        }
      }
    }
    return lines.join('\n');
  }
}

const cgSqlite = new CodeGraphSQLite();

// ─── Resolve codegraph package ──────────────────────────────────────────────

function resolveCodegraph() {
  const tryPaths = [
    CONFIG.codegraphPath,
    '/home/momobot/.npm-global/lib/node_modules/@colbymchenry/codegraph',
    path.join(__dirname, 'node_modules', '@colbymchenry', 'codegraph'),
  ].filter(Boolean);

  for (const p of tryPaths) {
    try {
      const pkg = require(path.join(p, 'dist', 'mcp', 'engine'));
      const session = require(path.join(p, 'dist', 'mcp', 'session'));
      const tools = require(path.join(p, 'dist', 'mcp', 'tools'));
      console.log(`[bridge] Loaded codegraph from: ${p}`);
      return { MCPEngine: pkg.MCPEngine, MCPSession: session.MCPSession, tools: tools.tools };
    } catch (e) {
      continue;
    }
  }
  throw new Error(
    `Cannot find codegraph package. Tried: ${tryPaths.join(', ')}\n` +
    'Set CODEGRAPH_PKG_PATH env var to the codegraph installation directory.'
  );
}

const { MCPEngine, MCPSession } = resolveCodegraph();

// ─── Project Discovery ──────────────────────────────────────────────────────

/**
 * Find all projects with a .codegraph index under reposRoot.
 * Caches result for 60s to avoid repeated filesystem walks.
 */
let _indexedProjectsCache = null;
let _indexedProjectsCacheTime = 0;

function discoverIndexedProjects() {
  const now = Date.now();
  if (_indexedProjectsCache && now - _indexedProjectsCacheTime < 60000) {
    return _indexedProjectsCache;
  }

  const projects = [];
  function walk(dir, depth) {
    if (depth > 4) return;
    try {
      const entries = fs.readdirSync(dir, { withFileTypes: true });
      for (const entry of entries) {
        if (!entry.isDirectory()) continue;
        if (entry.name === '.git' || entry.name === 'node_modules' || entry.name === '.codegraph') continue;
        const full = path.join(dir, entry.name);
        const cgDir = path.join(full, '.codegraph');
        const dbFile = path.join(cgDir, 'codegraph.db');
        if (fs.existsSync(dbFile)) {
          const stat = fs.statSync(dbFile);
          projects.push({
            path: full,
            repo: path.relative(CONFIG.reposRoot, full),
            dbSizeMb: Math.round(stat.size / 1024 / 1024 * 10) / 10,
          });
        } else {
          walk(full, depth + 1);
        }
      }
    } catch (e) {
      // Permission denied or similar — skip
    }
  }

  walk(CONFIG.reposRoot, 0);
  _indexedProjectsCache = projects;
  _indexedProjectsCacheTime = now;
  return projects;
}

function searchIndexedProjects(query = '', limit = 20) {
  const normalized = String(query || '').trim().toLowerCase();
  const max = Math.max(1, Math.min(parseInt(limit || 20, 10) || 20, 100));
  let projects = discoverIndexedProjects();
  if (normalized) {
    projects = projects.filter((p) =>
      p.repo.toLowerCase().includes(normalized) ||
      p.path.toLowerCase().includes(normalized)
    );
  }
  return projects
    .sort((a, b) => a.repo.localeCompare(b.repo))
    .slice(0, max);
}

function formatReposResult(query, projects) {
  const label = query ? ` matching "${query}"` : '';
  const lines = [`## Indexed CodeGraph Repositories${label}`, ''];
  if (projects.length === 0) {
    lines.push('No indexed repositories found. The target repo may need `codegraph init -i` first.');
    return lines.join('\n');
  }
  for (const p of projects) {
    lines.push(`- **${p.repo}**`);
    lines.push(`  path: \`${p.path}\``);
    lines.push(`  size: ${p.dbSizeMb} MB`);
  }
  return lines.join('\n');
}

function resolveProjectFromArgs(args = {}, fallbackProject = '') {
  const spec = args.projectPath || args.repoName || fallbackProject || '';
  if (!spec) {
    return {
      error: 'Missing repoName/projectPath. This CodeGraph MCP serves multiple repositories; specify repoName (e.g. "teamlens") or projectPath for every codegraph tool call.',
    };
  }

  let resolution;
  if (args.projectPath) {
    resolution = resolveProjectSpec(args.projectPath, 'projectPath');
  } else if (args.repoName) {
    resolution = resolveProjectSpec(args.repoName, 'repoName');
  } else {
    const mode = String(fallbackProject).startsWith('/') ? 'projectPath' : 'repoName';
    resolution = resolveProjectSpec(fallbackProject, mode);
  }

  if (resolution?.error) {
    return { error: resolution.error };
  }

  if (!resolution?.projectPath) {
    const query = path.basename(String(spec));
    const suggestions = searchIndexedProjects(query, 10).map((p) => p.repo);
    const suffix = suggestions.length
      ? ` Did you mean: ${suggestions.join(', ')}?`
      : ' Use codegraph_repos to search indexed repositories, or initialize the target repo with codegraph init -i.';
    return {
      error: `Cannot resolve indexed repository "${spec}".${suffix}`,
    };
  }

  return resolution;
}

function jsonRpcToolError(id, message) {
  return {
    jsonrpc: '2.0',
    id,
    error: { code: -32000, message },
  };
}

// Engine-internal SQLite lifecycle errors that indicate a session is holding a
// stopped engine (e.g. evicted by the LRU between checks). Retrying with a
// freshly created session recovers from these.
const INTERNAL_DB_ERROR_MARKERS = ['database is not open', 'statement has been finalized'];

function hasInternalDbError(responses) {
  const content = responses?.[0]?.result?.content;
  if (!Array.isArray(content)) return false;
  return content.some((item) =>
    item.type === 'text' && typeof item.text === 'string' &&
    INTERNAL_DB_ERROR_MARKERS.some((marker) => item.text.includes(marker)));
}

function bootstrapProjectPath(allProjects) {
  for (const candidate of CONFIG.preWarmProjects) {
    const mode = String(candidate).startsWith('/') ? 'projectPath' : 'repoName';
    const resolved = resolveProjectSpec(candidate, mode);
    if (resolved?.projectPath) return resolved.projectPath;
  }
  return allProjects[0]?.path || null;
}

function resolveProjectSpec(input, mode) {
  const spec = String(input || '').trim();
  if (!spec) return null;

  if (mode === 'projectPath') {
    const direct = resolveProjectPath(spec, { exactPathOnly: true });
    if (direct) return { projectPath: direct };
    return resolveProjectAlias(spec);
  }

  const aliased = resolveProjectAlias(spec);
  if (aliased) return aliased;

  const projectPath = resolveRepoName(spec);
  return projectPath ? { projectPath } : null;
}

/**
 * Resolve a project path from user input. Accepts:
 * - Full absolute path: /home/momobot/repos/live/fproject-api
 * - Relative repo name: live/fproject-api
 * - Short name: fproject-api
 *
 * projectPath inputs must match an indexed path exactly. repoName inputs may
 * resolve by repo id or short name within reposRoot.
 */
function resolveProjectPath(input, options = {}) {
  if (!input) return null;
  const exactPathOnly = Boolean(options.exactPathOnly);

  // Absolute path — check if it exists directly.
  if (input.startsWith('/')) {
    const dbFile = path.join(input, '.codegraph', 'codegraph.db');
    if (fs.existsSync(dbFile)) return input;
    return null;
  }

  if (exactPathOnly) return null;

  // Relative path under reposRoot
  const full = path.join(CONFIG.reposRoot, input);
  const dbFile = path.join(full, '.codegraph', 'codegraph.db');
  if (fs.existsSync(dbFile)) return full;

  // Short name search (max 2 levels)
  const found = _findProjectInReposRoot(input);
  if (found) return found;

  return null;
}

function resolveRepoName(input) {
  if (!input || String(input).startsWith('/')) return null;
  return resolveProjectPath(input);
}

function resolveProjectAlias(input) {
  const requestedPath = normalizeProjectAliasKey(input);
  const aliasTarget = CONFIG.projectAliases.get(requestedPath);
  if (!aliasTarget) return null;

  const projectPath = String(aliasTarget).startsWith('/')
    ? resolveProjectPath(aliasTarget, { exactPathOnly: true })
    : resolveRepoName(aliasTarget);

  if (!projectPath) {
    return {
      error: `Project alias "${requestedPath}" points to "${aliasTarget}", but the target is not indexed.`,
    };
  }

  console.log(`[bridge] Project alias matched "${requestedPath}" → "${projectPath}"`);
  return { projectPath, requestedPath, aliasTarget };
}

// Search for a project by name within reposRoot, max 2 levels deep.
// Level 1: reposRoot/{name}
// Level 2: reposRoot/{group}/{name}
function _findProjectInReposRoot(name) {
  // Level 1: direct child
  const level1 = path.join(CONFIG.reposRoot, name);
  if (fs.existsSync(path.join(level1, '.codegraph', 'codegraph.db'))) {
    return level1;
  }

  // Level 2: search in subdirectories
  try {
    const entries = fs.readdirSync(CONFIG.reposRoot, { withFileTypes: true });
    for (const entry of entries) {
      if (!entry.isDirectory() || entry.name === '.git' || entry.name === 'node_modules') continue;
      const level2 = path.join(CONFIG.reposRoot, entry.name, name);
      if (fs.existsSync(path.join(level2, '.codegraph', 'codegraph.db'))) {
        return level2;
      }
    }
  } catch (e) {
    // Permission denied or similar
  }

  return null;
}

// ─── LRU Engine Manager ─────────────────────────────────────────────────────

class EngineManager {
  constructor(maxSize) {
    this._cache = new Map(); // Map<projectPath, { engine, lastAccess }>
    this._maxSize = maxSize;
    this._initPromises = new Map(); // Prevent concurrent init of same project
  }

  async getOrCreate(projectPath) {
    const state = getProjectGitState(projectPath);
    if (this._cache.has(projectPath)) {
      const entry = this._cache.get(projectPath);
      if (!sameProjectState(entry.state, state)) {
        console.log(
          `[bridge] Git state changed, reloading engine: ${projectPath} ` +
          `(${entry.state?.key || 'unknown'} -> ${state.key})`,
        );
        try { entry.engine.stop(); } catch (_err) {}
        this._cache.delete(projectPath);
      } else {
        entry.lastAccess = Date.now();
        // Move to end (most recently used)
        this._cache.delete(projectPath);
        this._cache.set(projectPath, entry);
        return entry.engine;
      }
    }

    // Prevent concurrent initialization of the same project
    if (this._initPromises.has(projectPath)) {
      await this._initPromises.get(projectPath);
      return this._cache.get(projectPath)?.engine || null;
    }

    const initPromise = this._doInit(projectPath, state);
    this._initPromises.set(projectPath, initPromise);
    try {
      await initPromise;
    } finally {
      this._initPromises.delete(projectPath);
    }

    return this._cache.get(projectPath)?.engine || null;
  }

  async _doInit(projectPath, state) {
    // Evict LRU if at capacity
    while (this._cache.size >= this._maxSize) {
      const [oldestKey, oldestEntry] = this._cache.entries().next().value;
      console.log(`[bridge] Evicting engine: ${oldestKey}`);
      oldestEntry.engine.stop();
      this._cache.delete(oldestKey);
    }

    const engine = new MCPEngine();
    await engine.ensureInitialized(projectPath);
    const currentState = state || getProjectGitState(projectPath);
    this._cache.set(projectPath, { engine, state: currentState, lastAccess: Date.now() });
    console.log(
      `[bridge] Engine loaded: ${projectPath} @ ${currentState.branch}:${currentState.head.slice(0, 8)} ` +
      `(${this._cache.size}/${this._maxSize})`,
    );
  }

  get(projectPath) {
    const entry = this._cache.get(projectPath);
    if (entry) {
      entry.lastAccess = Date.now();
      return entry.engine;
    }
    return null;
  }

  getStats() {
    return {
      loaded: this._cache.size,
      maxSize: this._maxSize,
      engines: [...this._cache.entries()].map(([p, e]) => ({
        project: p,
        lastAccess: new Date(e.lastAccess).toISOString(),
      })),
    };
  }
}

// ─── HTTP Transport (implements JsonRpcTransport interface) ──────────────────

class HttpTransport {
  constructor() {
    this._handler = null;
    this._responses = [];
    this._resolve = null;
    this._responsePromise = null;
  }

  start(handler) {
    this._handler = handler;
  }

  stop() {
    this._handler = null;
  }

  send(response) {
    this._responses.push(response);
    if (this._resolve) {
      this._resolve(this._responses);
      this._resolve = null;
    }
  }

  sendResult(id, result) {
    this.send({ jsonrpc: '2.0', id, result });
  }

  sendError(id, code, message, data) {
    this.send({ jsonrpc: '2.0', id, error: { code, message, ...(data !== undefined && { data }) } });
  }

  notify(_method, _params) {}

  request(_method, _params, _timeoutMs) {
    return Promise.reject(new Error('Server-initiated requests not supported in HTTP transport'));
  }

  async handleIncoming(message) {
    this._responses = [];
    if (!this._handler) {
      this.sendError(message.id || null, -32603, 'Transport not initialized');
      return this._responses;
    }

    const hasId = 'id' in message;
    if (hasId) {
      this._responsePromise = new Promise((resolve) => { this._resolve = resolve; });
    }

    try {
      await this._handler(message);
    } catch (err) {
      if (hasId && this._responses.length === 0) {
        this.sendError(message.id, -32603, `Internal error: ${err.message || err}`);
      }
    }

    if (hasId && this._responses.length === 0 && this._responsePromise) {
      await Promise.race([
        this._responsePromise,
        new Promise((resolve) => setTimeout(resolve, 30000)),
      ]);
    }

    return this._responses;
  }
}

// ─── Session Manager ────────────────────────────────────────────────────────

class SessionManager {
  constructor(lookupEngine) {
    this._sessions = new Map();
    this._lookupEngine = lookupEngine;
    this._reapInterval = setInterval(() => this._reapSessions(), 60000);
    this._reapInterval.unref();
  }

  createSession(projectPath, engine) {
    const sessionId = randomUUID();
    const transport = new HttpTransport();
    const state = getProjectGitState(projectPath);
    const session = new MCPSession(transport, engine, {
      explicitProjectPath: projectPath,
    });
    session.start();

    this._sessions.set(sessionId, {
      session,
      transport,
      engine,
      projectPath,
      state,
      lastAccess: Date.now(),
    });

    return { sessionId, transport };
  }

  getSession(sessionId) {
    const entry = this._sessions.get(sessionId);
    if (entry) {
      const state = getProjectGitState(entry.projectPath);
      if (!sameProjectState(entry.state, state)) {
        try { entry.session.stop(); } catch (_err) {}
        this._sessions.delete(sessionId);
        console.log(`[bridge] Reaped stale session after git state change: ${sessionId.slice(0, 8)}...`);
        return null;
      }
      // LRU eviction or a git-state reload stops the engine and closes its DB;
      // a session still holding that engine would fail with "database is not
      // open". Reap it so the client re-initializes against a fresh engine.
      if (this._lookupEngine && this._lookupEngine(entry.projectPath) !== entry.engine) {
        try { entry.session.stop(); } catch (_err) {}
        this._sessions.delete(sessionId);
        console.log(`[bridge] Reaped session after engine eviction/reload: ${sessionId.slice(0, 8)}...`);
        return null;
      }
      entry.lastAccess = Date.now();
    }
    return entry || null;
  }

  _reapSessions() {
    const now = Date.now();
    for (const [id, entry] of this._sessions) {
      if (now - entry.lastAccess > CONFIG.sessionTtlMs) {
        entry.session.stop();
        this._sessions.delete(id);
        console.log(`[bridge] Reaped idle session: ${id.slice(0, 8)}...`);
      }
    }
  }

  get size() { return this._sessions.size; }
}

// ─── Express App ────────────────────────────────────────────────────────────

async function main() {
  const app = express();
  app.use(express.json({ limit: '1mb' }));

  const engineManager = new EngineManager(CONFIG.maxEngines);
  const sessionManager = new SessionManager((projectPath) => engineManager.get(projectPath));

  // Pre-warm specified projects
  for (const projectSpec of CONFIG.preWarmProjects) {
    try {
      const mode = String(projectSpec).startsWith('/') ? 'projectPath' : 'repoName';
      const resolved = resolveProjectSpec(projectSpec, mode);
      if (!resolved?.projectPath) {
        const reason = resolved?.error || 'not indexed';
        console.error(`[bridge] Pre-warm skipped for ${projectSpec}: ${reason}`);
        continue;
      }
      await engineManager.getOrCreate(resolved.projectPath);
    } catch (err) {
      console.error(`[bridge] Pre-warm failed for ${projectSpec}: ${err.message}`);
    }
  }

  // Discover and log available projects
  const allProjects = discoverIndexedProjects();
  console.log(`[bridge] Discovered ${allProjects.length} indexed projects under ${CONFIG.reposRoot}`);

  // ── Auth middleware ──

  if (CONFIG.token) {
    app.use('/mcp', (req, res, next) => {
      const auth = req.headers['authorization'];
      if (!auth || auth !== `Bearer ${CONFIG.token}`) {
        return res.status(401).json({
          jsonrpc: '2.0',
          id: null,
          error: { code: -32000, message: 'Unauthorized: invalid or missing Bearer token' },
        });
      }
      next();
    });
  }

  // ── MCP Endpoint (Streamable HTTP) ──

  app.post('/mcp', async (req, res) => {
    const body = req.body;
    if (!body || body.jsonrpc !== '2.0') {
      return res.status(400).json({
        jsonrpc: '2.0',
        id: null,
        error: { code: -32700, message: 'Invalid JSON-RPC request' },
      });
    }

    const sessionId = req.headers['mcp-session-id'];

    try {
      let transport;
      let responseSessionId;
      let resolvedProjectForCall = null;

      if (body.method === 'tools/call') {
        const toolName = body.params?.name;
        const args = body.params?.arguments || {};
        body.params ||= {};
        body.params.arguments = args;

        if (toolName === 'codegraph_repos') {
          const projects = searchIndexedProjects(args.query || '', args.limit || 20);
          return res.json({
            jsonrpc: '2.0',
            id: body.id,
            result: { content: [{ type: 'text', text: formatReposResult(args.query || '', projects) }] },
          });
        }

        if (toolName?.startsWith('codegraph_')) {
          const resolved = resolveProjectFromArgs(args);
          if (resolved.error) {
            return res.json(jsonRpcToolError(body.id, resolved.error));
          }
          args.projectPath = resolved.projectPath;
          resolvedProjectForCall = resolved;
        }
      }

      if (body.method === 'initialize') {
        // MCP sessions need an engine to expose tools/list. Actual codegraph
        // tool calls still require repoName/projectPath and never use this as
        // an implicit query target.
        const projectPath = bootstrapProjectPath(allProjects);

        if (!projectPath) {
          return res.status(400).json({
            jsonrpc: '2.0',
            id: body.id,
            error: { code: -32000, message: 'No indexed project available to bootstrap CodeGraph MCP.' },
          });
        }

        const engine = await engineManager.getOrCreate(projectPath);
        if (!engine) {
          return res.status(500).json({
            jsonrpc: '2.0',
            id: body.id,
            error: { code: -32603, message: `Failed to initialize engine for: ${projectPath}` },
          });
        }

        const result = sessionManager.createSession(projectPath, engine);
        transport = result.transport;
        responseSessionId = result.sessionId;
      } else if (sessionId) {
        const entry = sessionManager.getSession(sessionId);
        if (!entry) {
          return res.status(404).json({
            jsonrpc: '2.0',
            id: body.id || null,
            error: { code: -32000, message: 'Session expired or not found. Send initialize again.' },
          });
        }
        transport = entry.transport;
        responseSessionId = sessionId;
      } else {
        // No session id and not initialize — create ephemeral session
        const projectPath = resolvedProjectForCall?.projectPath || bootstrapProjectPath(allProjects);

        if (!projectPath) {
          return res.status(400).json({
            jsonrpc: '2.0',
            id: body.id,
            error: { code: -32000, message: 'No indexed project available to bootstrap CodeGraph MCP.' },
          });
        }

        const engine = await engineManager.getOrCreate(projectPath);
        const result = sessionManager.createSession(projectPath, engine);
        transport = result.transport;
        responseSessionId = result.sessionId;

        // Auto-initialize
        await transport.handleIncoming({
          jsonrpc: '2.0',
          id: '__internal_init__',
          method: 'initialize',
          params: { capabilities: {} },
        });
      }

      // Intercept tools/call: handle custom tools (callers/callees/impact) directly
      if (body.method === 'tools/call' && CUSTOM_TOOL_NAMES.has(body.params?.name)) {
        const toolName = body.params.name;
        const args = body.params.arguments || {};
        const data = cgSqlite.handleTool(toolName, args, resolvedProjectForCall);
        const text = cgSqlite.formatResult(data);

        if (responseSessionId) res.set('Mcp-Session-Id', responseSessionId);
        return res.json({
          jsonrpc: '2.0',
          id: body.id,
          result: { content: [{ type: 'text', text }] },
        });
      }

      const responses = await transport.handleIncoming(body);

      if (responseSessionId) {
        res.set('Mcp-Session-Id', responseSessionId);
      }

      // Intercept tools/list response: append custom and engine passthrough tools
      if (body.method === 'tools/list' && responses.length === 1 && responses[0].result?.tools) {
        responses[0].result.tools = responses[0].result.tools.map(addProjectInputsToTool);
        const existingToolNames = new Set(responses[0].result.tools.map((tool) => tool.name));
        for (const extraTool of [...CUSTOM_TOOLS_SCHEMA, ...ENGINE_PASSTHROUGH_TOOLS_SCHEMA]) {
          if (!existingToolNames.has(extraTool.name)) {
            responses[0].result.tools.push(extraTool);
            existingToolNames.add(extraTool.name);
          }
        }
      }

      if (body.method === 'tools/call' && resolvedProjectForCall) {
        for (const response of responses) {
          const content = response.result?.content;
          if (!Array.isArray(content)) continue;
          for (const item of content) {
            if (item.type === 'text' && typeof item.text === 'string') {
              item.text = withProjectHeader(
                item.text,
                resolvedProjectForCall.projectPath,
                resolvedProjectForCall,
              );
              break;
            }
          }
        }
      }

      if (responses.length === 0) {
        return res.status(204).end();
      } else if (responses.length === 1) {
        return res.json(responses[0]);
      } else {
        return res.json(responses);
      }
    } catch (err) {
      console.error(`[bridge] Error handling request:`, err);
      return res.status(500).json({
        jsonrpc: '2.0',
        id: body.id || null,
        error: { code: -32603, message: `Internal error: ${err.message || err}` },
      });
    }
  });

  // ── Direct Tool Call API (for sc-agent and other internal services) ──

  const _apiSessions = new Map();

  async function getApiSession(projectPath) {
    if (_apiSessions.has(projectPath)) {
      const cached = _apiSessions.get(projectPath);
      const state = getProjectGitState(projectPath);
      const liveEngine = engineManager.get(projectPath);
      if (sameProjectState(cached.state, state) && liveEngine && liveEngine === cached.engine) {
        return cached;
      }
      try { cached.session.stop(); } catch (_err) {}
      _apiSessions.delete(projectPath);
      console.log(
        `[bridge] API session stale (git state change or engine evicted/reloaded): ${projectPath}`,
      );
    }

    const engine = await engineManager.getOrCreate(projectPath);
    if (!engine) return null;

    const transport = new HttpTransport();
    const session = new MCPSession(transport, engine, {
      explicitProjectPath: projectPath,
    });
    session.start();

    await transport.handleIncoming({
      jsonrpc: '2.0',
      id: '__api_init__',
      method: 'initialize',
      params: { capabilities: {} },
    });

    const entry = { session, transport, engine, projectPath, state: getProjectGitState(projectPath) };
    _apiSessions.set(projectPath, entry);
    return entry;
  }

  if (CONFIG.token) {
    app.use('/api', (req, res, next) => {
      const auth = req.headers['authorization'];
      if (!auth || auth !== `Bearer ${CONFIG.token}`) {
        return res.status(401).json({ error: 'Unauthorized' });
      }
      next();
    });
  }

  app.post('/api/call', async (req, res) => {
    const { tool, arguments: rawArgs, project } = req.body;
    const args = rawArgs || {};

    if (!tool) {
      return res.status(400).json({ error: 'Missing "tool" field' });
    }

    if (tool === 'codegraph_repos') {
      const projects = searchIndexedProjects(args.query || project || '', args.limit || 20);
      return res.json({ content: [{ type: 'text', text: formatReposResult(args.query || project || '', projects) }] });
    }

    const resolved = resolveProjectFromArgs(args, project);

    if (resolved.error) {
      return res.status(400).json({ error: resolved.error });
    }
    const projectPath = resolved.projectPath;
    args.projectPath = projectPath;

    try {
      let apiSession = await getApiSession(projectPath);
      if (!apiSession) {
        return res.status(500).json({ error: `Failed to init engine: ${projectPath}` });
      }

      const callTool = (session) => session.transport.handleIncoming({
        jsonrpc: '2.0',
        id: randomUUID(),
        method: 'tools/call',
        params: { name: tool, arguments: args },
      });

      let responses = await callTool(apiSession);
      if (hasInternalDbError(responses)) {
        console.log(`[bridge] Internal DB error for ${projectPath}, rebuilding API session and retrying`);
        _apiSessions.delete(projectPath);
        const freshSession = await getApiSession(projectPath);
        if (freshSession) {
          apiSession = freshSession;
          responses = await callTool(apiSession);
        }
      }

      if (responses.length === 0) {
        return res.json({ content: [] });
      }

      const response = responses[0];
      if (response.error) {
        return res.status(400).json({ error: response.error.message });
      }

      const result = response.result || { content: [] };
      if (Array.isArray(result.content)) {
        for (const item of result.content) {
          if (item.type === 'text' && typeof item.text === 'string') {
            item.text = withProjectHeader(item.text, projectPath, resolved);
            break;
          }
        }
      }
      return res.json(result);
    } catch (err) {
      console.error(`[bridge] /api/call error:`, err.message);
      // Invalidate stale session
      _apiSessions.delete(projectPath);
      return res.status(500).json({ error: err.message });
    }
  });

  // ── Management Endpoints ──

  app.get('/health', (_req, res) => {
    res.json({
      status: 'ok',
      uptime: process.uptime(),
      sessions: sessionManager.size,
      ...engineManager.getStats(),
    });
  });

  app.get('/repos', (_req, res) => {
    const projects = discoverIndexedProjects();
    res.json({
      count: projects.length,
      reposRoot: CONFIG.reposRoot,
      projects,
    });
  });

  app.get('/mcp', (_req, res) => {
    res.status(405).json({
      error: 'POST only. This is a Streamable HTTP MCP endpoint.',
      usage: 'POST /mcp with JSON-RPC 2.0 body',
    });
  });

  app.delete('/mcp', (req, res) => {
    const sid = req.headers['mcp-session-id'];
    if (sid) {
      const entry = sessionManager.getSession(sid);
      if (entry) {
        entry.session.stop();
        sessionManager._sessions.delete(sid);
      }
    }
    res.status(204).end();
  });

  // ── Start ──

  app.listen(CONFIG.port, '0.0.0.0', () => {
    console.log(`\n╔══════════════════════════════════════════════════════════╗`);
    console.log(`║  CodeGraph HTTP Bridge                                   ║`);
    console.log(`╠══════════════════════════════════════════════════════════╣`);
    console.log(`║  Endpoint:  http://0.0.0.0:${String(CONFIG.port).padEnd(5)}/mcp                    ║`);
    console.log(`║  Auth:      ${(CONFIG.token ? 'Bearer token required' : 'DISABLED').padEnd(45)}║`);
    console.log(`║  Max engines: ${String(CONFIG.maxEngines).padEnd(43)}║`);
    console.log(`║  Projects:   ${String(allProjects.length + ' discovered').padEnd(43)}║`);
    console.log(`║  Pre-warmed:  ${String(CONFIG.preWarmProjects.length).padEnd(43)}║`);
    console.log(`╚══════════════════════════════════════════════════════════╝\n`);
  });
}

main().catch((err) => {
  console.error('[bridge] Fatal error:', err);
  process.exit(1);
});
