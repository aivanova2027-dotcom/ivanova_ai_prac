#!/usr/bin/env python3
import argparse
import json
from pathlib import Path


def load(path: str) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def main() -> int:
    parser = argparse.ArgumentParser(description="Compare evaluation runs by shared case IDs")
    parser.add_argument("baseline")
    parser.add_argument("candidate")
    args = parser.parse_args()
    baseline, candidate = load(args.baseline), load(args.candidate)
    old = {case["id"]: case for case in baseline["cases"]}
    new = {case["id"]: case for case in candidate["cases"]}
    shared = sorted(old.keys() & new.keys())
    if not shared:
        parser.error("The runs have no shared case IDs")
    def passed(case: dict) -> bool:
        if "trials" in case:
            return bool(case.get("pass_k"))
        return bool(case.get("valid")) and bool(case.get("category_match")) and bool(case.get("sentiment_match")) and bool(case.get("numeric_facts_check", True))
    before = sum(passed(old[item]) for item in shared)
    after = sum(passed(new[item]) for item in shared)
    print(json.dumps({"baseline": baseline["run_id"], "candidate": candidate["run_id"], "shared_cases": len(shared), "baseline_passed": before, "candidate_passed": after, "delta": after - before}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
