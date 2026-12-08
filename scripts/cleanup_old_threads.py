"""清理超过指定天数的对话数据，释放磁盘空间。

同时清理两个数据库：
- agent.db: LangGraph checkpoints（同步 /chat 端点使用）
- chat_history.db: 对话历史和执行事件（流式 /chat/stream 端点使用）

用法:
    python scripts/cleanup_old_threads.py [--days 90] [--dry-run]

默认保留最近 90 天的数据。
"""
import argparse
import json
import os
import sqlite3
import sys
from datetime import datetime, timedelta, timezone

DATA_DIR = os.getenv("DATA_DIR", "/home/deploy/sc-agent/data")
AGENT_DB_PATH = os.path.join(DATA_DIR, "agent.db")
HISTORY_DB_PATH = os.path.join(DATA_DIR, "chat_history.db")


def get_db_size(path: str) -> str:
    if not os.path.exists(path):
        return "不存在"
    size = os.path.getsize(path)
    if size < 1024:
        return f"{size} B"
    elif size < 1024 * 1024:
        return f"{size / 1024:.1f} KB"
    else:
        return f"{size / (1024 * 1024):.1f} MB"


def _cleanup_agent_db(db_path: str, days: int, dry_run: bool) -> int:
    """Clean LangGraph checkpoints from agent.db."""
    if not os.path.exists(db_path):
        print(f"  [跳过] {db_path} 不存在")
        return 0

    print(f"\n{'='*50}")
    print(f"清理 agent.db (LangGraph checkpoints)")
    print(f"  路径: {db_path} ({get_db_size(db_path)})")

    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    conn = sqlite3.connect(db_path)
    cursor = conn.cursor()

    try:
        cursor.execute("SELECT DISTINCT thread_id FROM checkpoints")
    except sqlite3.OperationalError:
        print("  [跳过] checkpoints 表不存在")
        conn.close()
        return 0

    all_threads = cursor.fetchall()
    print(f"  总对话数: {len(all_threads)}")

    threads_to_delete = []
    for (thread_id,) in all_threads:
        cursor.execute("""
            SELECT metadata FROM checkpoints
            WHERE thread_id = ?
            ORDER BY checkpoint_id DESC
            LIMIT 1
        """, (thread_id,))
        row = cursor.fetchone()
        if not row or not row[0]:
            threads_to_delete.append(thread_id)
            continue
        try:
            metadata = json.loads(row[0])
            created_at = metadata.get("created_at") or metadata.get("timestamp")
            if created_at:
                ts = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
                if ts < cutoff:
                    threads_to_delete.append(thread_id)
        except (json.JSONDecodeError, ValueError):
            pass

    print(f"  待清理: {len(threads_to_delete)} 条")

    if not threads_to_delete:
        conn.close()
        return 0

    if dry_run:
        for tid in threads_to_delete[:10]:
            print(f"    - {tid}")
        if len(threads_to_delete) > 10:
            print(f"    ... 等共 {len(threads_to_delete)} 条")
        conn.close()
        return len(threads_to_delete)

    placeholders = ",".join("?" * len(threads_to_delete))
    total_deleted = 0
    for table in ["checkpoints", "checkpoint_writes", "checkpoint_blobs"]:
        try:
            cursor.execute(
                f"DELETE FROM {table} WHERE thread_id IN ({placeholders})",
                threads_to_delete,
            )
            total_deleted += cursor.rowcount
        except sqlite3.OperationalError:
            pass

    conn.commit()
    cursor.execute("VACUUM")
    conn.close()
    print(f"  已删除 {total_deleted} 条记录，当前大小: {get_db_size(db_path)}")
    return len(threads_to_delete)


def _cleanup_history_db(db_path: str, days: int, dry_run: bool) -> int:
    """Clean old conversations from chat_history.db."""
    if not os.path.exists(db_path):
        print(f"  [跳过] {db_path} 不存在")
        return 0

    print(f"\n{'='*50}")
    print(f"清理 chat_history.db (对话历史)")
    print(f"  路径: {db_path} ({get_db_size(db_path)})")

    cutoff_ts = (datetime.now(timezone.utc) - timedelta(days=days)).timestamp()
    conn = sqlite3.connect(db_path)
    cursor = conn.cursor()

    try:
        cursor.execute("SELECT COUNT(*) FROM messages")
        total_msgs = cursor.fetchone()[0]
    except sqlite3.OperationalError:
        print("  [跳过] messages 表不存在")
        conn.close()
        return 0

    cursor.execute("""
        SELECT DISTINCT thread_id FROM messages
        WHERE created_at < ?
    """, (cutoff_ts,))
    old_threads = [row[0] for row in cursor.fetchall()]

    cursor.execute("""
        SELECT DISTINCT thread_id FROM messages
        WHERE created_at >= ?
    """, (cutoff_ts,))
    active_threads = {row[0] for row in cursor.fetchall()}

    threads_to_delete = [t for t in old_threads if t not in active_threads]

    print(f"  总消息数: {total_msgs}")
    print(f"  待清理对话: {len(threads_to_delete)} 个")

    if not threads_to_delete:
        conn.close()
        return 0

    if dry_run:
        for tid in threads_to_delete[:10]:
            print(f"    - {tid}")
        if len(threads_to_delete) > 10:
            print(f"    ... 等共 {len(threads_to_delete)} 条")
        conn.close()
        return len(threads_to_delete)

    placeholders = ",".join("?" * len(threads_to_delete))
    total_deleted = 0
    for table in ["messages", "execution_events", "tool_artifacts", "shared_turns", "conversations"]:
        try:
            cursor.execute(
                f"DELETE FROM {table} WHERE thread_id IN ({placeholders})",
                threads_to_delete,
            )
            total_deleted += cursor.rowcount
        except sqlite3.OperationalError:
            pass

    # Remove expired artifacts even when their task failed before a user
    # message was persisted and therefore never joined a conversation turn.
    try:
        cursor.execute("DELETE FROM tool_artifacts WHERE created_at < ?", (cutoff_ts,))
        total_deleted += cursor.rowcount
    except sqlite3.OperationalError:
        pass

    conn.commit()
    cursor.execute("VACUUM")
    conn.close()
    print(f"  已删除 {total_deleted} 条记录，当前大小: {get_db_size(db_path)}")
    return len(threads_to_delete)


def _cleanup_expired_feedback(db_path: str, feedback_days: int, dry_run: bool) -> int:
    """Clean raw turn feedback past its retention window.

    周度归因报告（feedback_reports/feedback_decisions）是自包含快照，永久保留；
    原始反馈在被周报消化后保留 feedback_days 天即可，其 thread_id/run_id
    在对话清理后成为悬空引用属预期行为。
    """
    if not os.path.exists(db_path):
        return 0
    conn = sqlite3.connect(db_path)
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT COUNT(*) FROM turn_feedback")
    except sqlite3.OperationalError:
        conn.close()
        return 0

    cutoff_ts = (datetime.now(timezone.utc) - timedelta(days=feedback_days)).timestamp()
    cursor.execute("SELECT COUNT(*) FROM turn_feedback WHERE created_at < ?", (cutoff_ts,))
    expired = cursor.fetchone()[0]
    print(f"\n清理过期原始反馈 (turn_feedback, 保留 {feedback_days} 天)")
    print(f"  待清理: {expired} 条")
    if not expired:
        conn.close()
        return 0
    if dry_run:
        conn.close()
        return expired
    cursor.execute("DELETE FROM turn_feedback WHERE created_at < ?", (cutoff_ts,))
    conn.commit()
    conn.close()
    print(f"  已删除 {expired} 条反馈")
    return expired


def cleanup(days: int, dry_run: bool, feedback_days: int = 365):
    print(f"保留策略: 对话最近 {days} 天，原始反馈最近 {feedback_days} 天")
    print(f"模式: {'预览 (dry-run)' if dry_run else '实际删除'}")

    n1 = _cleanup_agent_db(AGENT_DB_PATH, days, dry_run)
    n2 = _cleanup_history_db(HISTORY_DB_PATH, days, dry_run)
    _cleanup_expired_feedback(HISTORY_DB_PATH, feedback_days, dry_run)

    print(f"\n{'='*50}")
    print(f"总计清理: {n1 + n2} 个过期对话")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="清理 sc-agent 过期对话数据")
    parser.add_argument("--days", type=int, default=90, help="保留最近 N 天 (默认 90)")
    parser.add_argument("--feedback-days", type=int, default=365, help="原始反馈保留天数 (默认 365)")
    parser.add_argument("--dry-run", action="store_true", help="仅预览，不实际删除")
    args = parser.parse_args()
    cleanup(args.days, args.dry_run, args.feedback_days)
