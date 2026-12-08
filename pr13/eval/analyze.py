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
from app.reliability import runtime
from app.service import ClassificationService


async def evaluate_case(
    service: ClassificationService,
    case: dict,
    request_id: str,
    bypass_cache: bool,
) -> dict:
    started = time.perf_counter()
    try:
        result = await service.classify(
            case["input"], request_id, owner="pr18-eval", bypass_cache=bypass_cache
        )
        return {
            "id": case["id"],
            "valid": True,
            "cache_hit": result.provider == "cache",
            "category_match": result.category == case["expect"].get("category"),
            "sentiment_match": result.sentiment == case["expect"].get("sentiment"),
            "latency_ms": round((time.perf_counter() - started) * 1000, 2),
        }
    except ProviderFailure as exc:
        return {
            "id": case["id"],
            "valid": False,
            "cache_hit": False,
            "error_kind": exc.kind,
            "latency_ms": round((time.perf_counter() - started) * 1000, 2),
        }


async def evaluate(run_id: str) -> dict:
    cases = json.loads((ROOT / "eval" / "cases.json").read_text(encoding="utf-8"))
    provider = get_provider()
    service = ClassificationService(provider, settings.prompt_version)

    runtime.cache.clear()
    without_cache = [
        await evaluate_case(service, case, f"eval-{case['id']}-plain", True)
        for case in cases
    ]

    runtime.cache.clear()
    with_cache = []
    for case in cases:
        warmed = await evaluate_case(service, case, f"eval-{case['id']}-warm", False)
        cached = await evaluate_case(service, case, f"eval-{case['id']}-hit", False)
        with_cache.append({
            "id": case["id"],
            "valid": warmed["valid"] and cached["valid"],
            "cache_hit": cached["cache_hit"],
            "uncached_latency_ms": warmed["latency_ms"],
            "cache_latency_ms": cached["latency_ms"],
            "category_match": cached.get("category_match", False),
            "sentiment_match": cached.get("sentiment_match", False),
            **({"error_kind": warmed.get("error_kind") or cached.get("error_kind")} if not warmed["valid"] or not cached["valid"] else {}),
        })

    return {
        "run_id": run_id,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "provider": settings.ai_provider,
        "model": getattr(provider, "model", settings.llm_model),
        "prompt_version": settings.prompt_version,
        "without_cache": {
            "cases": without_cache,
            "successful_cases": sum(item["valid"] for item in without_cache),
            "mean_latency_ms": round(sum(item["latency_ms"] for item in without_cache) / max(1, len(without_cache)), 2),
        },
        "with_cache": {
            "cases": with_cache,
            "cache_hits": sum(item["cache_hit"] for item in with_cache),
            "mean_cache_latency_ms": round(sum(item["cache_latency_ms"] for item in with_cache) / max(1, len(with_cache)), 2),
        },
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Compare offline evaluation with and without the response cache")
    parser.add_argument("--run-id", default="pr18-cache-comparison")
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
    cache = report["with_cache"]
    print(f"Wrote {out.relative_to(ROOT)}; cache hits={cache['cache_hits']}/{len(cache['cases'])}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
