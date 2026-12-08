"""对话历史持久化 — SQLite 存储，支持列表、查看和分享。"""

import json
import logging
import os
import sqlite3
import time
import uuid
from typing import Optional

DATA_DIR = os.getenv("DATA_DIR", "./data")
HISTORY_DB = os.path.join(DATA_DIR, "chat_history.db")

_schema_initialized = False
_SQLITE_BUSY_TIMEOUT_MS = max(10_000, int(os.getenv("SQLITE_BUSY_TIMEOUT_MS", "15000")))
logger = logging.getLogger(__name__)


def _open_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(
        HISTORY_DB,
        timeout=_SQLITE_BUSY_TIMEOUT_MS / 1000,
    )
    conn.execute(f"PRAGMA busy_timeout={_SQLITE_BUSY_TIMEOUT_MS}")
    return conn


def init_schema():
    """Initialize database schema (call once at startup)."""
    global _schema_initialized
    if _schema_initialized:
        return
    os.makedirs(DATA_DIR, exist_ok=True)
    conn = _open_conn()
    try:
        # WAL lets SSE event persistence and conversation reads coexist. This
        # is especially important while one long response emits many events.
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS conversations (
                thread_id TEXT PRIMARY KEY,
                title TEXT DEFAULT '',
                created_at REAL,
                updated_at REAL,
                message_count INTEGER DEFAULT 0,
                shared INTEGER DEFAULT 0,
                user_id TEXT DEFAULT '',
                user_name TEXT DEFAULT '',
                user_avatar TEXT DEFAULT ''
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                thread_id TEXT NOT NULL,
                run_id TEXT DEFAULT '',
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                tool_name TEXT DEFAULT '',
                user_id TEXT DEFAULT '',
                user_name TEXT DEFAULT '',
                user_avatar TEXT DEFAULT '',
                attachments_json TEXT DEFAULT '[]',
                selected_context_json TEXT DEFAULT '[]',
                vision_context TEXT DEFAULT '',
                created_at REAL,
                FOREIGN KEY (thread_id) REFERENCES conversations(thread_id)
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS execution_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                thread_id TEXT NOT NULL,
                run_id TEXT DEFAULT '',
                event_type TEXT NOT NULL,
                data TEXT NOT NULL,
                created_at REAL,
                FOREIGN KEY (thread_id) REFERENCES conversations(thread_id)
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS tool_artifacts (
                detail_ref TEXT PRIMARY KEY,
                thread_id TEXT NOT NULL,
                run_id TEXT NOT NULL,
                item_id TEXT NOT NULL,
                tool_name TEXT NOT NULL,
                content TEXT NOT NULL,
                content_type TEXT DEFAULT 'text/plain',
                size_chars INTEGER DEFAULT 0,
                stored_chars INTEGER DEFAULT 0,
                truncated INTEGER DEFAULT 0,
                created_at REAL,
                FOREIGN KEY (thread_id) REFERENCES conversations(thread_id)
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS shared_turns (
                share_id TEXT PRIMARY KEY,
                thread_id TEXT NOT NULL,
                run_id TEXT NOT NULL,
                snapshot TEXT NOT NULL,
                created_at REAL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS turn_feedback (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                thread_id TEXT NOT NULL,
                run_id TEXT NOT NULL,
                user_id TEXT NOT NULL DEFAULT '',
                user_name TEXT DEFAULT '',
                verdict TEXT NOT NULL,
                reasons_json TEXT DEFAULT '[]',
                comment TEXT DEFAULT '',
                created_at REAL,
                updated_at REAL,
                UNIQUE(thread_id, run_id, user_id)
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS feedback_reports (
                report_id TEXT PRIMARY KEY,
                period_start REAL,
                period_end REAL,
                summary_json TEXT DEFAULT '{}',
                items_json TEXT DEFAULT '[]',
                created_at REAL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS feedback_decisions (
                report_id TEXT NOT NULL,
                item_id TEXT NOT NULL,
                decision TEXT NOT NULL,
                note TEXT DEFAULT '',
                decided_by TEXT DEFAULT '',
                decided_by_name TEXT DEFAULT '',
                decided_at REAL,
                PRIMARY KEY (report_id, item_id)
            )
        """)
        _migrate_user_columns(conn)
        _migrate_run_columns(conn)
        _migrate_message_context_columns(conn)
        _migrate_citations_column(conn)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_messages_thread ON messages(thread_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_messages_run ON messages(thread_id, run_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_exec_events_thread ON execution_events(thread_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_exec_events_run ON execution_events(thread_id, run_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_exec_events_type ON execution_events(thread_id, event_type, id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_tool_artifacts_run ON tool_artifacts(thread_id, run_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_turn_feedback_thread ON turn_feedback(thread_id, run_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_turn_feedback_created ON turn_feedback(created_at)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_turn_feedback_verdict ON turn_feedback(verdict, created_at)")
        conn.commit()
        _schema_initialized = True
    finally:
        conn.close()


def _get_conn() -> sqlite3.Connection:
    if not _schema_initialized:
        init_schema()
    conn = _open_conn()
    conn.row_factory = sqlite3.Row
    return conn


def _migrate_user_columns(conn: sqlite3.Connection):
    """Add user_id/user_name/user_avatar columns if missing (existing DB upgrade)."""
    for table in ("conversations", "messages"):
        cursor = conn.execute(f"PRAGMA table_info({table})")
        existing = {row[1] for row in cursor.fetchall()}
        for col in ("user_id", "user_name", "user_avatar"):
            if col not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} TEXT DEFAULT ''")


def _migrate_run_columns(conn: sqlite3.Connection):
    """Add run_id columns if missing (existing DB upgrade)."""
    for table in ("messages", "execution_events"):
        cursor = conn.execute(f"PRAGMA table_info({table})")
        existing = {row[1] for row in cursor.fetchall()}
        if "run_id" not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN run_id TEXT DEFAULT ''")


def _migrate_message_context_columns(conn: sqlite3.Connection):
    """Add multimodal context columns without breaking existing history DBs."""
    cursor = conn.execute("PRAGMA table_info(messages)")
    existing = {row[1] for row in cursor.fetchall()}
    if "attachments_json" not in existing:
        conn.execute("ALTER TABLE messages ADD COLUMN attachments_json TEXT DEFAULT '[]'")
    if "selected_context_json" not in existing:
        conn.execute("ALTER TABLE messages ADD COLUMN selected_context_json TEXT DEFAULT '[]'")
    if "vision_context" not in existing:
        conn.execute("ALTER TABLE messages ADD COLUMN vision_context TEXT DEFAULT ''")


def _migrate_citations_column(conn: sqlite3.Connection):
    """Add citations_json column without breaking existing history DBs."""
    cursor = conn.execute("PRAGMA table_info(messages)")
    existing = {row[1] for row in cursor.fetchall()}
    if "citations_json" not in existing:
        conn.execute("ALTER TABLE messages ADD COLUMN citations_json TEXT DEFAULT ''")


def save_message(
    thread_id: str,
    role: str,
    content: str,
    tool_name: str = "",
    run_id: str = "",
    user_id: str = "",
    user_name: str = "",
    user_avatar: str = "",
    attachments: Optional[list[dict]] = None,
    selected_context: Optional[list[dict]] = None,
    vision_context: str = "",
    citations: Optional[list[dict]] = None,
):
    """保存一条消息到历史记录。"""
    now = time.time()
    conn = _get_conn()
    try:
        conn.execute(
            "INSERT OR IGNORE INTO conversations "
            "(thread_id, created_at, updated_at, message_count, user_id, user_name, user_avatar) "
            "VALUES (?, ?, ?, 0, ?, ?, ?)",
            (thread_id, now, now, user_id, user_name, user_avatar),
        )
        conn.execute(
            "INSERT INTO messages (thread_id, run_id, role, content, tool_name, user_id, user_name, user_avatar, attachments_json, selected_context_json, vision_context, citations_json, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                thread_id, run_id, role, content, tool_name, user_id, user_name,
                user_avatar, json.dumps(attachments or [], ensure_ascii=False),
                json.dumps(selected_context or [], ensure_ascii=False), vision_context,
                json.dumps(citations, ensure_ascii=False) if citations else "", now,
            ),
        )
        conn.execute(
            "UPDATE conversations SET updated_at=?, message_count=message_count+1 WHERE thread_id=?",
            (now, thread_id),
        )
        if role == "user":
            conn.execute(
                "UPDATE conversations SET title=? WHERE thread_id=? AND title=''",
                (content[:80], thread_id),
            )
        conn.commit()
    finally:
        conn.close()


def save_execution_event(thread_id: str, event_type: str, data: str, run_id: str = ""):
    """保存一条执行事件（tool_start/tool_end/metrics）。"""
    now = time.time()
    try:
        conn = _get_conn()
        try:
            conn.execute(
                "INSERT INTO execution_events (thread_id, run_id, event_type, data, created_at) VALUES (?, ?, ?, ?, ?)",
                (thread_id, run_id, event_type, data, now),
            )
            conn.commit()
        finally:
            conn.close()
    except Exception:
        # Execution events enhance observability, but must never interrupt the
        # live answer path when the history database is temporarily unavailable.
        logger.exception("Failed to save execution event %s", event_type)


def save_run_status(thread_id: str, run_id: str, status: str, *, error: str = "", retry_of_run_id: str = ""):
    save_execution_event(thread_id, "run_status", json.dumps({
        "run_id": run_id,
        "status": status,
        "error": error,
        "retry_of_run_id": retry_of_run_id,
        "created_at": time.time(),
    }), run_id=run_id)


def mark_interrupted_runs() -> int:
    """At single-worker startup, close orphaned runs without changing messages."""
    conn = _get_conn()
    try:
        before = conn.total_changes
        conn.execute("""
            WITH runs AS (
                SELECT thread_id, run_id FROM messages WHERE role='user' AND run_id<>''
                UNION
                SELECT thread_id, run_id FROM execution_events
                WHERE event_type='run_status' AND run_id<>''
            )
            INSERT INTO execution_events (thread_id, run_id, event_type, data, created_at)
            SELECT r.thread_id, r.run_id, 'run_status',
                json_object('run_id', r.run_id, 'status', 'interrupted',
                    'error', '服务重启，执行已中断，请重新执行。', 'created_at', ?), ?
            FROM runs r
            WHERE NOT EXISTS (
                SELECT 1 FROM messages m WHERE m.thread_id=r.thread_id
                    AND m.run_id=r.run_id AND m.role='assistant'
            ) AND NOT EXISTS (
                SELECT 1 FROM execution_events e WHERE e.thread_id=r.thread_id
                    AND e.run_id=r.run_id AND (e.event_type='cancelled' OR (
                        e.event_type='run_status' AND json_extract(e.data, '$.status')
                            IN ('done', 'failed', 'cancelled', 'interrupted')
                    ))
            )
        """, (time.time(), time.time()))
        changed = conn.total_changes - before
        conn.commit()
        return changed
    finally:
        conn.close()


def save_tool_artifact(
    thread_id: str,
    run_id: str,
    item_id: str,
    tool_name: str,
    content: str,
    *,
    max_chars: int = 1_000_000,
) -> dict:
    """Persist one sanitized tool result for authenticated lazy loading."""
    raw = content if isinstance(content, str) else str(content)
    limit = max(1, max_chars)
    stored = raw[:limit]
    detail_ref = uuid.uuid4().hex
    now = time.time()
    conn = _get_conn()
    try:
        conn.execute(
            "INSERT INTO tool_artifacts "
            "(detail_ref, thread_id, run_id, item_id, tool_name, content, content_type, "
            "size_chars, stored_chars, truncated, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, 'text/plain', ?, ?, ?, ?)",
            (
                detail_ref,
                thread_id,
                run_id,
                item_id,
                tool_name,
                stored,
                len(raw),
                len(stored),
                1 if len(stored) < len(raw) else 0,
                now,
            ),
        )
        conn.commit()
    finally:
        conn.close()
    return {
        "detail_ref": detail_ref,
        "size_chars": len(raw),
        "stored_chars": len(stored),
        "artifact_truncated": len(stored) < len(raw),
    }


def get_tool_artifact(detail_ref: str) -> Optional[dict]:
    """Return a stored tool result without exposing storage implementation details."""
    conn = _get_conn()
    try:
        row = conn.execute(
            "SELECT detail_ref, thread_id, run_id, item_id, tool_name, content, content_type, "
            "size_chars, stored_chars, truncated, created_at "
            "FROM tool_artifacts WHERE detail_ref=?",
            (detail_ref,),
        ).fetchone()
        if not row:
            return None
        artifact = dict(row)
        artifact["truncated"] = bool(artifact["truncated"])
        return artifact
    finally:
        conn.close()


def _build_turns(messages: list[dict], events: list[dict]) -> list[dict]:
    """Group persisted messages/events into user-question + assistant-answer turns."""
    turns_by_run: dict[str, dict] = {}
    turns: list[dict] = []
    legacy_idx = 0
    current_legacy_run = ""

    def get_turn(run_id: str) -> dict:
        nonlocal legacy_idx
        if not run_id:
            run_id = current_legacy_run or f"legacy-{legacy_idx}"
        if run_id not in turns_by_run:
            turn = {
                "run_id": run_id,
                "question": "",
                "answer": "",
                "user_message": None,
                "assistant_message": None,
                "execution_events": [],
                "metrics": None,
                "citations": [],
                "feedback": None,
                "created_at": None,
                "completed_at": None,
            }
            turns_by_run[run_id] = turn
            turns.append(turn)
        return turns_by_run[run_id]

    for m in messages:
        run_id = m.get("run_id") or ""
        if m.get("role") == "user":
            if not run_id:
                legacy_idx += 1
                run_id = f"legacy-{legacy_idx}"
            current_legacy_run = run_id
            turn = get_turn(run_id)
            turn["question"] = m.get("content", "")
            turn["user_message"] = m
            turn["created_at"] = m.get("created_at")
        elif m.get("role") == "assistant":
            turn = get_turn(run_id or current_legacy_run)
            turn["answer"] = m.get("content", "")
            turn["assistant_message"] = m
            turn["completed_at"] = m.get("created_at")
            if m.get("citations"):
                turn["citations"] = m["citations"]

    for e in events:
        run_id = e.get("run_id") or ""
        if not run_id and len(turns) == 1:
            run_id = turns[0]["run_id"]
        if not run_id:
            continue
        turn = get_turn(run_id)
        turn["execution_events"].append(e)
        if e.get("type") == "run_status":
            turn["status"] = e.get("status")
            turn["error"] = e.get("error") or ""
            if e.get("retry_of_run_id"):
                turn["retry_of_run_id"] = e["retry_of_run_id"]
        elif e.get("type") == "cancelled":
            turn["status"] = "cancelled"
        if e.get("type") == "metrics":
            turn["metrics"] = e.get("data") if isinstance(e.get("data"), dict) else e
            turn["completed_at"] = e.get("created_at") or turn.get("completed_at")
            if turn["metrics"].get("error"):
                turn["status"] = "failed"
                turn["error"] = turn["metrics"]["error"]

    for turn in turns:
        if turn.get("status") in {"failed", "interrupted", "cancelled"}:
            continue
        if turn["answer"]:
            turn["status"] = "done"
        elif turn["execution_events"]:
            turn["status"] = "running"
        else:
            turn["status"] = "pending"
    return turns


_CONVERSATION_SELECT = """
    SELECT c.thread_id, c.title, c.created_at, c.updated_at, c.message_count,
        c.shared, c.user_id, c.user_name, c.user_avatar,
        (SELECT json_object('run_id', m.run_id, 'role', m.role, 'created_at', m.created_at)
            FROM messages m WHERE m.thread_id=c.thread_id ORDER BY m.id DESC LIMIT 1) AS last_message,
        (SELECT e.data FROM execution_events e WHERE e.thread_id=c.thread_id
            AND e.run_id=(SELECT m.run_id FROM messages m
                WHERE m.thread_id=c.thread_id ORDER BY m.id DESC LIMIT 1)
            AND e.event_type='run_status' ORDER BY e.id DESC LIMIT 1) AS run_state
    FROM conversations c
"""


def _conversation_with_status(row) -> dict:
    result = dict(row)
    message = json.loads(result.pop("last_message") or "{}")
    state = json.loads(result.pop("run_state") or "{}")
    state_is_current = bool(state) and state.get("run_id") == message.get("run_id")
    result["run_id"] = state.get("run_id", "") if state_is_current else message.get("run_id", "")
    result["status"] = "done" if message.get("role") == "assistant" else "pending"
    result["error"] = ""
    if state_is_current:
        # An answer can be committed just before a restart interrupts the final
        # status write. Do not replace that completed answer with 'running'.
        if state.get("status") != "running" or message.get("role") != "assistant":
            result["status"] = state.get("status") or result["status"]
            result["error"] = state.get("error") or ""
    return result


def get_conversation_status(thread_id: str) -> dict:
    conn = _get_conn()
    try:
        row = conn.execute(_CONVERSATION_SELECT + " WHERE c.thread_id=?", (thread_id,)).fetchone()
        if row is None:
            return {"run_id": "", "status": "not_found", "error": "会话不存在"}
        result = _conversation_with_status(row)
        return {key: result[key] for key in ("run_id", "status", "error")}
    finally:
        conn.close()


def list_conversations(
    limit: int = 50,
    offset: int = 0,
    user_id: Optional[str] = None,
) -> list:
    """列出对话列表（最近的在前）。"""
    conn = _get_conn()
    try:
        query = _CONVERSATION_SELECT
        params: list = []
        if user_id is not None:
            query += "WHERE c.user_id=? "
            params.append(user_id)
        query += "ORDER BY c.updated_at DESC LIMIT ? OFFSET ?"
        params.extend((limit, offset))
        rows = conn.execute(query, params).fetchall()
        return [_conversation_with_status(r) for r in rows]
    finally:
        conn.close()


def storage_diagnostics() -> dict:
    """Return lightweight storage diagnostics for deployment checks."""
    exists = os.path.exists(HISTORY_DB)
    size_bytes = os.path.getsize(HISTORY_DB) if exists else 0
    conn = _get_conn()
    try:
        conversation_count = conn.execute("SELECT COUNT(*) FROM conversations").fetchone()[0]
        message_count = conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        event_count = conn.execute("SELECT COUNT(*) FROM execution_events").fetchone()[0]
        artifact_count = conn.execute("SELECT COUNT(*) FROM tool_artifacts").fetchone()[0]
        latest = conn.execute("SELECT thread_id, title, updated_at FROM conversations ORDER BY updated_at DESC LIMIT 1").fetchone()
        return {
            "data_dir": DATA_DIR,
            "history_db": HISTORY_DB,
            "history_db_exists": exists,
            "history_db_size_bytes": size_bytes,
            "conversation_count": conversation_count,
            "message_count": message_count,
            "execution_event_count": event_count,
            "tool_artifact_count": artifact_count,
            "latest_conversation": dict(latest) if latest else None,
        }
    finally:
        conn.close()


def get_conversation(thread_id: str, check_shared: bool = False, viewer_id: str = "") -> Optional[dict]:
    """获取完整对话记录（含执行事件）。viewer_id 用于附带当前用户的 turn 反馈。"""
    conn = _get_conn()
    try:
        conv = conn.execute(
            "SELECT * FROM conversations WHERE thread_id=?", (thread_id,)
        ).fetchone()
        if not conv:
            return None
        if check_shared and not conv["shared"]:
            return None
        msg_rows = conn.execute(
            "SELECT id, run_id, role, content, tool_name, user_id, user_name, user_avatar, attachments_json, selected_context_json, vision_context, citations_json, created_at "
            "FROM messages WHERE thread_id=? ORDER BY id",
            (thread_id,),
        ).fetchall()
        event_rows = conn.execute(
            "SELECT id, run_id, event_type, data, created_at FROM execution_events WHERE thread_id=? ORDER BY id",
            (thread_id,),
        ).fetchall()
        messages = []
        for row in msg_rows:
            message = dict(row)
            raw_attachments = message.pop("attachments_json", "[]") or "[]"
            try:
                parsed_attachments = json.loads(raw_attachments)
                message["attachments"] = parsed_attachments if isinstance(parsed_attachments, list) else []
            except (json.JSONDecodeError, TypeError):
                message["attachments"] = []
            raw_selected_context = message.pop("selected_context_json", "[]") or "[]"
            try:
                parsed_selected_context = json.loads(raw_selected_context)
                message["selected_context"] = (
                    parsed_selected_context if isinstance(parsed_selected_context, list) else []
                )
            except (json.JSONDecodeError, TypeError):
                message["selected_context"] = []
            raw_citations = message.pop("citations_json", "") or ""
            try:
                parsed_citations = json.loads(raw_citations) if raw_citations else []
                message["citations"] = parsed_citations if isinstance(parsed_citations, list) else []
            except (json.JSONDecodeError, TypeError):
                message["citations"] = []
            messages.append(message)
        events = [
            {"id": e["id"], "run_id": e["run_id"] or "", "type": e["event_type"], "created_at": e["created_at"], **json.loads(e["data"])}
            for e in event_rows
        ]
        turns = _build_turns(messages, events)
        if viewer_id:
            feedback_rows = conn.execute(
                "SELECT run_id, verdict, reasons_json, comment, updated_at FROM turn_feedback "
                "WHERE thread_id=? AND user_id=?",
                (thread_id, viewer_id),
            ).fetchall()
            feedback_by_run = {f["run_id"]: f for f in feedback_rows}
            for turn in turns:
                row = feedback_by_run.get(turn["run_id"])
                if row:
                    turn["feedback"] = _feedback_row_to_dict(row)
        return {
            "thread_id": conv["thread_id"],
            "title": conv["title"],
            "created_at": conv["created_at"],
            "updated_at": conv["updated_at"],
            "message_count": conv["message_count"],
            "shared": bool(conv["shared"]),
            "user_id": conv["user_id"] or "",
            "user_name": conv["user_name"] or "",
            "user_avatar": conv["user_avatar"] or "",
            "messages": messages,
            "execution_events": events,
            "turns": turns,
        }
    finally:
        conn.close()


def toggle_share(thread_id: str, shared: bool = True) -> bool:
    """设置对话是否公开分享。"""
    conn = _get_conn()
    try:
        cur = conn.execute(
            "UPDATE conversations SET shared=? WHERE thread_id=?",
            (1 if shared else 0, thread_id),
        )
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def create_turn_share(thread_id: str, run_id: str) -> Optional[dict]:
    """Create an immutable share snapshot for one answer turn."""
    conv = get_conversation(thread_id)
    if not conv:
        return None
    turn = next((t for t in conv.get("turns", []) if t.get("run_id") == run_id), None)
    if not turn or not turn.get("answer"):
        return None

    snapshot = {
        "thread_id": thread_id,
        "run_id": run_id,
        "title": conv.get("title", ""),
        "question": turn.get("question", ""),
        "answer": turn.get("answer", ""),
        "metrics": turn.get("metrics"),
        "citations": turn.get("citations", []),
        "execution_events": turn.get("execution_events", []),
        "created_at": turn.get("created_at"),
        "completed_at": turn.get("completed_at"),
        "shared_by": turn.get("user_message") or {},
    }
    share_id = uuid.uuid4().hex
    now = time.time()
    conn = _get_conn()
    try:
        conn.execute(
            "INSERT INTO shared_turns (share_id, thread_id, run_id, snapshot, created_at) VALUES (?, ?, ?, ?, ?)",
            (share_id, thread_id, run_id, json.dumps(snapshot, ensure_ascii=False), now),
        )
        conn.commit()
    finally:
        conn.close()
    return {"share_id": share_id, "thread_id": thread_id, "run_id": run_id, "created_at": now}


def get_shared_turn(share_id: str) -> Optional[dict]:
    conn = _get_conn()
    try:
        row = conn.execute(
            "SELECT share_id, snapshot, created_at FROM shared_turns WHERE share_id=?",
            (share_id,),
        ).fetchone()
        if not row:
            return None
        snapshot = json.loads(row["snapshot"])
        snapshot["share_id"] = row["share_id"]
        snapshot["share_created_at"] = row["created_at"]
        return snapshot
    finally:
        conn.close()


def _feedback_row_to_dict(row) -> dict:
    result = dict(row)
    raw_reasons = result.pop("reasons_json", "[]") or "[]"
    try:
        parsed_reasons = json.loads(raw_reasons)
        result["reasons"] = parsed_reasons if isinstance(parsed_reasons, list) else []
    except (json.JSONDecodeError, TypeError):
        result["reasons"] = []
    return result


def save_feedback(
    thread_id: str,
    run_id: str,
    user_id: str,
    user_name: str,
    verdict: str,
    reasons: Optional[list[str]] = None,
    comment: str = "",
) -> dict:
    """保存/更新一个用户对某轮的反馈（同 thread+run+user 覆盖更新）。"""
    now = time.time()
    conn = _get_conn()
    try:
        conn.execute(
            "INSERT INTO turn_feedback "
            "(thread_id, run_id, user_id, user_name, verdict, reasons_json, comment, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(thread_id, run_id, user_id) DO UPDATE SET "
            "user_name=excluded.user_name, verdict=excluded.verdict, "
            "reasons_json=excluded.reasons_json, comment=excluded.comment, "
            "updated_at=excluded.updated_at",
            (
                thread_id, run_id, user_id, user_name, verdict,
                json.dumps(reasons or [], ensure_ascii=False), comment, now, now,
            ),
        )
        conn.commit()
        row = conn.execute(
            "SELECT id, thread_id, run_id, user_id, user_name, verdict, reasons_json, comment, created_at, updated_at "
            "FROM turn_feedback WHERE thread_id=? AND run_id=? AND user_id=?",
            (thread_id, run_id, user_id),
        ).fetchone()
        return _feedback_row_to_dict(row)
    finally:
        conn.close()


def get_turn_feedback(thread_id: str, run_id: str, user_id: str) -> Optional[dict]:
    conn = _get_conn()
    try:
        row = conn.execute(
            "SELECT id, thread_id, run_id, user_id, user_name, verdict, reasons_json, comment, created_at, updated_at "
            "FROM turn_feedback WHERE thread_id=? AND run_id=? AND user_id=?",
            (thread_id, run_id, user_id),
        ).fetchone()
        return _feedback_row_to_dict(row) if row else None
    finally:
        conn.close()


def list_feedback(
    since: Optional[float] = None,
    until: Optional[float] = None,
    verdict: Optional[str] = None,
) -> list[dict]:
    """按时间窗口/verdict 列出反馈（归因批处理用）。"""
    query = (
        "SELECT id, thread_id, run_id, user_id, user_name, verdict, reasons_json, comment, created_at, updated_at "
        "FROM turn_feedback WHERE 1=1"
    )
    params: list = []
    if since is not None:
        query += " AND updated_at>=?"
        params.append(since)
    if until is not None:
        query += " AND updated_at<?"
        params.append(until)
    if verdict:
        query += " AND verdict=?"
        params.append(verdict)
    query += " ORDER BY updated_at"
    conn = _get_conn()
    try:
        return [_feedback_row_to_dict(r) for r in conn.execute(query, params).fetchall()]
    finally:
        conn.close()


def delete_expired_feedback(days: int = 365) -> int:
    """清理超过保留期的原始反馈（周报已消化其内容，可安全删除）。"""
    cutoff = time.time() - days * 86400
    conn = _get_conn()
    try:
        cur = conn.execute("DELETE FROM turn_feedback WHERE created_at < ?", (cutoff,))
        conn.commit()
        return cur.rowcount
    finally:
        conn.close()


def save_report(
    report_id: str,
    period_start: float,
    period_end: float,
    summary: dict,
    items: list[dict],
) -> dict:
    """写入/覆盖一份周度归因报告（items 为自包含快照）。"""
    now = time.time()
    conn = _get_conn()
    try:
        conn.execute(
            "INSERT INTO feedback_reports (report_id, period_start, period_end, summary_json, items_json, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(report_id) DO UPDATE SET "
            "period_start=excluded.period_start, period_end=excluded.period_end, "
            "summary_json=excluded.summary_json, items_json=excluded.items_json, "
            "created_at=excluded.created_at",
            (
                report_id, period_start, period_end,
                json.dumps(summary, ensure_ascii=False),
                json.dumps(items, ensure_ascii=False),
                now,
            ),
        )
        conn.commit()
    finally:
        conn.close()
    return {"report_id": report_id, "period_start": period_start, "period_end": period_end, "created_at": now}


def _report_row_to_dict(row, decisions_by_item: Optional[dict] = None) -> dict:
    result = {
        "report_id": row["report_id"],
        "period_start": row["period_start"],
        "period_end": row["period_end"],
        "created_at": row["created_at"],
    }
    try:
        result["summary"] = json.loads(row["summary_json"] or "{}")
    except (json.JSONDecodeError, TypeError):
        result["summary"] = {}
    try:
        items = json.loads(row["items_json"] or "[]")
        result["items"] = items if isinstance(items, list) else []
    except (json.JSONDecodeError, TypeError):
        result["items"] = []
    if decisions_by_item is not None:
        for item in result["items"]:
            item["decision"] = decisions_by_item.get(item.get("item_id"))
    return result


def list_reports(limit: int = 20) -> list[dict]:
    """报告列表（不含 items 全文，附带待决定项计数）。"""
    conn = _get_conn()
    try:
        rows = conn.execute(
            "SELECT report_id, period_start, period_end, summary_json, items_json, created_at "
            "FROM feedback_reports ORDER BY period_start DESC LIMIT ?",
            (limit,),
        ).fetchall()
        result = []
        for row in rows:
            report = _report_row_to_dict(row)
            decided = conn.execute(
                "SELECT COUNT(*) FROM feedback_decisions WHERE report_id=?",
                (report["report_id"],),
            ).fetchone()[0]
            result.append({
                "report_id": report["report_id"],
                "period_start": report["period_start"],
                "period_end": report["period_end"],
                "created_at": report["created_at"],
                "summary": report["summary"],
                "item_count": len(report["items"]),
                "decided_count": decided,
                "pending_count": max(0, len(report["items"]) - decided),
            })
        return result
    finally:
        conn.close()


def get_report(report_id: str) -> Optional[dict]:
    """报告详情：items 合并管理员决定。"""
    conn = _get_conn()
    try:
        row = conn.execute(
            "SELECT report_id, period_start, period_end, summary_json, items_json, created_at "
            "FROM feedback_reports WHERE report_id=?",
            (report_id,),
        ).fetchone()
        if not row:
            return None
        decision_rows = conn.execute(
            "SELECT item_id, decision, note, decided_by, decided_by_name, decided_at "
            "FROM feedback_decisions WHERE report_id=?",
            (report_id,),
        ).fetchall()
        decisions_by_item = {d["item_id"]: dict(d) for d in decision_rows}
        return _report_row_to_dict(row, decisions_by_item)
    finally:
        conn.close()


def save_decision(
    report_id: str,
    item_id: str,
    decision: str,
    note: str = "",
    decided_by: str = "",
    decided_by_name: str = "",
) -> bool:
    """保存管理员对归因项的决定（覆盖更新）。返回 False 表示报告或归因项不存在。"""
    conn = _get_conn()
    try:
        row = conn.execute(
            "SELECT items_json FROM feedback_reports WHERE report_id=?", (report_id,)
        ).fetchone()
        if not row:
            return False
        try:
            items = json.loads(row["items_json"] or "[]")
        except (json.JSONDecodeError, TypeError):
            items = []
        if not any(isinstance(i, dict) and i.get("item_id") == item_id for i in items):
            return False
        now = time.time()
        conn.execute(
            "INSERT INTO feedback_decisions "
            "(report_id, item_id, decision, note, decided_by, decided_by_name, decided_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(report_id, item_id) DO UPDATE SET "
            "decision=excluded.decision, note=excluded.note, "
            "decided_by=excluded.decided_by, decided_by_name=excluded.decided_by_name, "
            "decided_at=excluded.decided_at",
            (report_id, item_id, decision, note, decided_by, decided_by_name, now),
        )
        conn.commit()
        return True
    finally:
        conn.close()
