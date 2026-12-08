#!/usr/bin/env python3
import argparse
import asyncio
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.config import settings
from app.errors import ProviderFailure
from app.providers import get_provider
from app.service import ClassificationService


def number_groups(value: str) -> set[str]:
    return set(re.findall(r"\d+(?:[.,]\d+)?", value))


async def evaluate(run_id: str) -> dict:
    cases = json.loads((ROOT / "eval" / "cases.json").read_text(encoding="utf-8"))
    service = ClassificationService(get_provider(), settings.prompt_version)
    results = []
    for case in cases:
        started = time.perf_counter()
        try:
            result = await service.classify(case["input"], f"eval-{case['id']}")
            latency_ms = round((time.perf_counter() - started) * 1000, 2)
            expected = case["expect"]
            numeric_check = number_groups(result.draft_reply) <= number_groups(case["input"])
            results.append({
                "id": case["id"],
                "kind": case["kind"],
                "valid": True,
                "category_match": result.category == expected.get("category"),
                "sentiment_match": result.sentiment == expected.get("sentiment"),
                "numeric_facts_check": numeric_check,
                "latency_ms": latency_ms,
                "category": result.category,
                "sentiment": result.sentiment,
                "insufficient_data": result.insufficient_data,
            })
        except ProviderFailure as exc:
            results.append({"id": case["id"], "kind": case["kind"], "valid": False, "error_kind": exc.kind})
    model = (
        "mock-rules-v1"
        if settings.ai_provider == "mock"
        else "recorded-fixtures-v1"
        if settings.ai_provider == "recorded" and settings.recorded_mode == "replay"
        else settings.llm_model
    )
    return {
        "run_id": run_id,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "provider": settings.ai_provider,
        "model": model,
        "prompt_version": settings.prompt_version,
        "cases": results,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Run the local FAQ evaluation cases")
    parser.add_argument("--run-id", default="pr15-initial")
    args = parser.parse_args()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", args.run_id):
        parser.error("run-id must contain 1-64 letters, digits, underscores, or hyphens")
    offline_replay = settings.ai_provider == "recorded" and settings.recorded_mode == "replay"
    if settings.ai_provider != "mock" and not offline_replay and os.getenv("RUN_REAL_LLM") != "1":
        print("Refusing external provider run: set RUN_REAL_LLM=1 explicitly", file=sys.stderr)
        return 2
    report = asyncio.run(evaluate(args.run_id))
    out = ROOT / "eval" / "runs" / f"{args.run_id}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"Wrote {out.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
