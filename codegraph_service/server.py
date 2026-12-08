"""CodeGraph Daemon — 直接读取 .codegraph/codegraph.db 提供高速代码查询 API。

替代 CLI subprocess 调用，查询延迟从 1-2s 降至 10-50ms。
支持 LRU 连接池管理 100+ 仓库索引。
"""

import os
import sqlite3
import time
from collections import OrderedDict
from contextlib import contextmanager
from typing import Optional

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

REPOS_ROOT = os.getenv("REPOS_ROOT", "/home/momobot/repos")
LRU_MAX_SIZE = int(os.getenv("CG_LRU_MAX_SIZE", "20"))
PORT = int(os.getenv("CG_PORT", "8210"))

app = FastAPI(title="CodeGraph Daemon", version="1.0.0")


# ---------------------------------------------------------------------------
# LRU Connection Pool
# ---------------------------------------------------------------------------

class _ConnectionPool:
    """LRU cache of SQLite connections to .codegraph/codegraph.db files."""

    def __init__(self, max_size: int = 20):
        self._cache: OrderedDict[str, sqlite3.Connection] = OrderedDict()
        self._max_size = max_size
        self._stats = {"hits": 0, "misses": 0, "evictions": 0}

    @contextmanager
    def get(self, repo_path: str):
        db_path = os.path.join(repo_path, ".codegraph", "codegraph.db")
        if not os.path.isfile(db_path):
            raise FileNotFoundError(f"No codegraph index: {db_path}")

        if repo_path in self._cache:
            self._stats["hits"] += 1
            self._cache.move_to_end(repo_path)
            yield self._cache[repo_path]
            return

        self._stats["misses"] += 1
        while len(self._cache) >= self._max_size:
            evicted_key, evicted_conn = self._cache.popitem(last=False)
            try:
                evicted_conn.close()
            except Exception:
                pass
            self._stats["evictions"] += 1

        conn = sqlite3.connect(db_path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA query_only=ON")
        self._cache[repo_path] = conn
        yield conn

    @property
    def stats(self) -> dict:
        return {
            **self._stats,
            "cached_repos": list(self._cache.keys()),
            "cache_size": len(self._cache),
            "max_size": self._max_size,
        }


_pool = _ConnectionPool(max_size=LRU_MAX_SIZE)


# ---------------------------------------------------------------------------
# Repo resolution (with LRU cache to avoid repeated os.walk)
# ---------------------------------------------------------------------------

_repo_path_cache: dict[str, str] = {}


def _find_repo_path(repo_name: str) -> str:
    if repo_name in _repo_path_cache:
        return _repo_path_cache[repo_name]

    if "/" in repo_name and os.path.isdir(os.path.join(REPOS_ROOT, repo_name)):
        _repo_path_cache[repo_name] = os.path.join(REPOS_ROOT, repo_name)
        return _repo_path_cache[repo_name]

    for root, dirs, _ in os.walk(REPOS_ROOT):
        dirs[:] = [d for d in dirs if d != ".git" and not d.startswith(".")]
        if repo_name in dirs:
            candidate = os.path.join(root, repo_name)
            if os.path.isdir(os.path.join(candidate, ".git")):
                _repo_path_cache[repo_name] = candidate
                return candidate

    _repo_path_cache[repo_name] = ""
    return ""


# ---------------------------------------------------------------------------
# Request / Response models
# ---------------------------------------------------------------------------

class QueryRequest(BaseModel):
    repo: str
    keyword: str
    limit: int = 30
    kind: Optional[str] = None

class CallersRequest(BaseModel):
    repo: str
    symbol: str
    limit: int = 20

class ContextRequest(BaseModel):
    repo: str
    task: str
    limit: int = 20
    include_code: bool = True

class ImpactRequest(BaseModel):
    repo: str
    symbol: str
    depth: int = 2


# ---------------------------------------------------------------------------
# API endpoints
# ---------------------------------------------------------------------------

@app.get("/health")
async def health():
    return {"status": "ok", "pool": _pool.stats}


@app.post("/query")
async def query_symbols(req: QueryRequest):
    """Search symbols by name (FTS + LIKE fallback)."""
    t0 = time.monotonic()
    path = _find_repo_path(req.repo)
    if not path:
        raise HTTPException(404, f"Repo not found: {req.repo}")

    try:
        with _pool.get(path) as db:
            results = _fts_search(db, req.keyword, req.limit, req.kind)
            if not results:
                results = _like_search(db, req.keyword, req.limit, req.kind)
            elapsed = (time.monotonic() - t0) * 1000
            return {"symbols": results, "count": len(results), "elapsed_ms": round(elapsed, 1)}
    except FileNotFoundError as e:
        raise HTTPException(404, str(e))


@app.post("/callers")
async def find_callers(req: CallersRequest):
    """Find what calls a given symbol."""
    t0 = time.monotonic()
    path = _find_repo_path(req.repo)
    if not path:
        raise HTTPException(404, f"Repo not found: {req.repo}")

    try:
        with _pool.get(path) as db:
            node = _find_node(db, req.symbol)
            if not node:
                return {"callers": [], "symbol": req.symbol, "error": "Symbol not found"}

            rows = db.execute("""
                SELECT n.name, n.kind, n.file_path, n.start_line, n.signature,
                       e.kind as edge_kind
                FROM edges e
                JOIN nodes n ON n.id = e.source
                WHERE e.target = ? AND e.kind = 'calls'
                LIMIT ?
            """, (node["id"], req.limit)).fetchall()

            callers = [_row_to_dict(r) for r in rows]
            elapsed = (time.monotonic() - t0) * 1000
            return {"callers": callers, "symbol": req.symbol, "count": len(callers),
                    "elapsed_ms": round(elapsed, 1)}
    except FileNotFoundError as e:
        raise HTTPException(404, str(e))


@app.post("/callees")
async def find_callees(req: CallersRequest):
    """Find what a given symbol calls."""
    t0 = time.monotonic()
    path = _find_repo_path(req.repo)
    if not path:
        raise HTTPException(404, f"Repo not found: {req.repo}")

    try:
        with _pool.get(path) as db:
            node = _find_node(db, req.symbol)
            if not node:
                return {"callees": [], "symbol": req.symbol, "error": "Symbol not found"}

            rows = db.execute("""
                SELECT n.name, n.kind, n.file_path, n.start_line, n.signature,
                       e.kind as edge_kind
                FROM edges e
                JOIN nodes n ON n.id = e.target
                WHERE e.source = ? AND e.kind = 'calls'
                LIMIT ?
            """, (node["id"], req.limit)).fetchall()

            callees = [_row_to_dict(r) for r in rows]
            elapsed = (time.monotonic() - t0) * 1000
            return {"callees": callees, "symbol": req.symbol, "count": len(callees),
                    "elapsed_ms": round(elapsed, 1)}
    except FileNotFoundError as e:
        raise HTTPException(404, str(e))


@app.post("/context")
async def build_context(req: ContextRequest):
    """Build code context for a task — find related symbols + call chains."""
    t0 = time.monotonic()
    path = _find_repo_path(req.repo)
    if not path:
        raise HTTPException(404, f"Repo not found: {req.repo}")

    try:
        with _pool.get(path) as db:
            keywords = req.task.split()
            all_symbols = []
            seen_ids = set()
            for kw in keywords[:5]:
                results = _fts_search(db, kw, 10)
                if not results:
                    results = _like_search(db, kw, 10)
                for sym in results:
                    if sym["id"] not in seen_ids:
                        seen_ids.add(sym["id"])
                        all_symbols.append(sym)

            all_symbols = all_symbols[:req.limit]

            if req.include_code:
                for sym in all_symbols[:5]:
                    sym["code"] = _read_code_snippet(path, sym["file_path"],
                                                     sym["start_line"], sym.get("end_line"))
                    callers = db.execute("""
                        SELECT n.name, n.file_path, n.start_line
                        FROM edges e JOIN nodes n ON n.id = e.source
                        WHERE e.target = ? AND e.kind = 'calls' LIMIT 5
                    """, (sym["id"],)).fetchall()
                    sym["callers"] = [{"name": r["name"], "file": r["file_path"],
                                       "line": r["start_line"]} for r in callers]

                    callees = db.execute("""
                        SELECT n.name, n.file_path, n.start_line
                        FROM edges e JOIN nodes n ON n.id = e.target
                        WHERE e.source = ? AND e.kind = 'calls' LIMIT 5
                    """, (sym["id"],)).fetchall()
                    sym["callees"] = [{"name": r["name"], "file": r["file_path"],
                                       "line": r["start_line"]} for r in callees]

            elapsed = (time.monotonic() - t0) * 1000
            return {"symbols": all_symbols, "count": len(all_symbols),
                    "elapsed_ms": round(elapsed, 1)}
    except FileNotFoundError as e:
        raise HTTPException(404, str(e))


@app.post("/impact")
async def analyze_impact(req: ImpactRequest):
    """Analyze impact of changing a symbol — what would break."""
    t0 = time.monotonic()
    path = _find_repo_path(req.repo)
    if not path:
        raise HTTPException(404, f"Repo not found: {req.repo}")

    try:
        with _pool.get(path) as db:
            node = _find_node(db, req.symbol)
            if not node:
                return {"impacted": [], "symbol": req.symbol, "error": "Symbol not found"}

            impacted = _bfs_callers(db, node["id"], req.depth)
            elapsed = (time.monotonic() - t0) * 1000
            return {"impacted": impacted, "symbol": req.symbol, "count": len(impacted),
                    "depth": req.depth, "elapsed_ms": round(elapsed, 1)}
    except FileNotFoundError as e:
        raise HTTPException(404, str(e))


@app.get("/repos")
async def list_indexed_repos():
    """List all repos that have a codegraph index."""
    indexed = []
    for root, dirs, files in os.walk(REPOS_ROOT):
        dirs[:] = [d for d in dirs if d != ".git" and d != "node_modules"]
        cg_dir = os.path.join(root, ".codegraph")
        if os.path.isdir(cg_dir) and os.path.isfile(os.path.join(cg_dir, "codegraph.db")):
            rel = os.path.relpath(root, REPOS_ROOT)
            db_size = os.path.getsize(os.path.join(cg_dir, "codegraph.db"))
            indexed.append({"repo": rel, "path": root, "db_size_mb": round(db_size / 1024 / 1024, 1)})
            dirs.clear()
    return {"repos": indexed, "count": len(indexed)}


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _fts_search(db: sqlite3.Connection, keyword: str, limit: int,
                kind: Optional[str] = None) -> list[dict]:
    """Full-text search using FTS5 index."""
    try:
        fts_query = f'"{keyword}"' if " " not in keyword else keyword
        sql = """
            SELECT n.id, n.name, n.kind, n.file_path, n.start_line, n.end_line,
                   n.signature, n.qualified_name
            FROM nodes_fts fts
            JOIN nodes n ON n.id = fts.id
            WHERE nodes_fts MATCH ?
        """
        params: list = [fts_query]
        if kind:
            sql += " AND n.kind = ?"
            params.append(kind)
        sql += " LIMIT ?"
        params.append(limit)
        rows = db.execute(sql, params).fetchall()
        return [_node_to_dict(r) for r in rows]
    except Exception:
        return []


def _like_search(db: sqlite3.Connection, keyword: str, limit: int,
                 kind: Optional[str] = None) -> list[dict]:
    """Fallback LIKE search when FTS fails."""
    sql = """
        SELECT id, name, kind, file_path, start_line, end_line, signature, qualified_name
        FROM nodes
        WHERE name LIKE ?
    """
    params: list = [f"%{keyword}%"]
    if kind:
        sql += " AND kind = ?"
        params.append(kind)
    sql += " ORDER BY CASE WHEN name = ? THEN 0 WHEN name LIKE ? THEN 1 ELSE 2 END LIMIT ?"
    params.extend([keyword, f"{keyword}%", limit])
    rows = db.execute(sql, params).fetchall()
    return [_node_to_dict(r) for r in rows]


def _find_node(db: sqlite3.Connection, symbol: str) -> Optional[dict]:
    """Find a node by exact or prefix match."""
    row = db.execute(
        "SELECT * FROM nodes WHERE name = ? LIMIT 1", (symbol,)
    ).fetchone()
    if not row:
        row = db.execute(
            "SELECT * FROM nodes WHERE name LIKE ? ORDER BY length(name) LIMIT 1",
            (f"{symbol}%",)
        ).fetchone()
    if row:
        return dict(row)
    return None


def _bfs_callers(db: sqlite3.Connection, start_id: str, max_depth: int) -> list[dict]:
    """BFS traversal of callers graph."""
    visited = set()
    result = []
    queue = [(start_id, 0)]

    while queue:
        node_id, depth = queue.pop(0)
        if node_id in visited or depth > max_depth:
            continue
        visited.add(node_id)

        callers = db.execute("""
            SELECT n.id, n.name, n.kind, n.file_path, n.start_line, n.signature
            FROM edges e JOIN nodes n ON n.id = e.source
            WHERE e.target = ? AND e.kind = 'calls'
        """, (node_id,)).fetchall()

        for caller in callers:
            if caller["id"] not in visited:
                result.append({
                    "name": caller["name"],
                    "kind": caller["kind"],
                    "file": caller["file_path"],
                    "line": caller["start_line"],
                    "depth": depth + 1,
                })
                queue.append((caller["id"], depth + 1))

    return result


def _node_to_dict(row) -> dict:
    return {
        "id": row["id"],
        "name": row["name"],
        "kind": row["kind"],
        "file_path": row["file_path"],
        "start_line": row["start_line"],
        "end_line": row["end_line"],
        "signature": row["signature"],
        "qualified_name": row["qualified_name"],
    }


def _row_to_dict(row) -> dict:
    return {
        "name": row["name"],
        "kind": row["kind"],
        "file": row["file_path"],
        "line": row["start_line"],
        "signature": row["signature"],
    }


def _read_code_snippet(repo_path: str, file_path: str,
                        start_line: int, end_line: Optional[int],
                        max_lines: int = 50) -> str:
    """Read a code snippet from file."""
    full = os.path.join(repo_path, file_path)
    if not os.path.isfile(full):
        return ""
    try:
        with open(full, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
        s = max(0, start_line - 1)
        e = min(len(lines), (end_line or start_line + max_lines))
        if e - s > max_lines:
            e = s + max_lines
        snippet = ""
        for i in range(s, e):
            snippet += f"{i+1:4d} | {lines[i]}"
        return snippet
    except Exception:
        return ""


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=PORT)
