"""Fixed-evidence evaluation; dry-run is local and does not call a model.

Usage: python -m scripts.evaluate_answer_quality --dry-run --output /tmp/eval.json
       python -m scripts.evaluate_answer_quality --depth deep --output /tmp/glm.json
"""

import argparse
import asyncio
import json
import os
from pathlib import Path
import sqlite3
import time

from agent.prompts import SYNTHESIS_SYSTEM_PROMPT, get_depth_prompt
from agent.response_settings import response_settings
from agent.retrieval import RetrievalSession


DEFAULT_CASES = Path(__file__).resolve().parents[1] / "tests/fixtures/answer_quality_cases.json"


def build_case(case: dict, depth: str) -> tuple[list[dict], dict]:
    settings = response_settings(depth, "moderate")
    session = RetrievalSession.create(case["question"], intent=case["intent"], complexity="moderate")
    for source in case["evidence"]:
        padding = int(source.get("padding", 0))
        content = "# context\n" * (padding // 10) + source["content"] + "\n# context" * (padding // 10)
        session.record_tool_result(source["tool"], source.get("args", {}), content,
                                   success=source.get("success", True))
    pack = session.context_prompt(max_evidence_chars=settings.evidence_chars)
    return [
        {"role": "system", "content": SYNTHESIS_SYSTEM_PROMPT + "\n" + get_depth_prompt(depth)},
        {"role": "user", "content": case["question"] + "\n\n" + pack},
    ], {"evidence_chars": len(pack), "source_count": session.store.source_count}


def export_feedback_questions(db_path: Path, limit: int) -> list[dict]:
    """Read original questions and negative feedback without changing the DB."""
    with sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True) as connection:
        connection.row_factory = sqlite3.Row
        rows = connection.execute("""
            SELECT f.thread_id, f.run_id, f.reasons_json, f.comment,
              (SELECT content FROM messages m WHERE m.thread_id=f.thread_id
               AND m.run_id=f.run_id AND m.role='user' ORDER BY id LIMIT 1) AS question
            FROM turn_feedback f WHERE f.verdict='down'
            ORDER BY f.updated_at DESC LIMIT ?
        """, (max(1, min(limit, 100)),)).fetchall()
        return [dict(row) for row in rows if row["question"]]


async def evaluate(args) -> dict:
    from dotenv import load_dotenv
    load_dotenv(override=False)
    cases = json.loads(args.cases.read_text())
    settings = response_settings(args.depth, "moderate")
    llm = None
    if not args.dry_run:
        if not os.getenv("OPENAI_API_KEY"):
            raise ValueError("OPENAI_API_KEY 未配置；可使用 --dry-run 检查固定证据输入")
        from agent.model_router import get_llm
        llm = get_llm(model_name=args.model, max_tokens=settings.max_tokens,
                      enable_thinking=settings.thinking)
    results = []
    for case in cases:
        messages, metadata = build_case(case, args.depth)
        result = {"id": case["id"], "question": case["question"], **metadata,
                  "required_claims": case["required_claims"], "forbidden_claims": case["forbidden_claims"]}
        if llm is not None:
            start = time.monotonic()
            try:
                response = await asyncio.wait_for(llm.ainvoke(messages), timeout=120)
                result.update(answer=response.content, duration_ms=round((time.monotonic() - start) * 1000),
                              usage=getattr(response, "usage_metadata", None),
                              finish_reason=response.response_metadata.get("finish_reason"))
            except Exception as error:
                result["error"] = type(error).__name__
        results.append(result)
    return {"model": args.model, "depth": args.depth, "dry_run": args.dry_run,
            "rubric": ["事实正确性", "问题完整性", "原因解释", "可执行性", "表达贴合度"],
            "note": "每项人工评分 0–4；required_claims 是审阅标准，不用关键词命中率冒充质量分数。",
            "cases": results}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cases", type=Path, default=DEFAULT_CASES)
    parser.add_argument("--model", default="google/gemini-3.8-flash")
    parser.add_argument("--depth", choices=("concise", "standard", "deep"), default="standard")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--feedback-db", type=Path)
    parser.add_argument("--limit", type=int, default=20)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    report = {"feedback_questions": export_feedback_questions(args.feedback_db, args.limit)} if args.feedback_db else asyncio.run(evaluate(args))
    with args.output.open("x", encoding="utf-8") as handle:
        json.dump(report, handle, ensure_ascii=False, indent=2)
    print(f"评测数据已写入 {args.output}")


if __name__ == "__main__":
    main()
