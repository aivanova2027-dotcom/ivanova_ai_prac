#!/usr/bin/env python3
import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from eval.run_suite import evaluate_cases, provider_guard


def main() -> int:
    parser = argparse.ArgumentParser(description="Run the locked holdout set once after model/prompt freeze")
    parser.add_argument("--run-id", required=True)
    args = parser.parse_args()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", args.run_id):
        parser.error("run-id must contain 1-64 letters, digits, underscores, or hyphens")
    output = ROOT / "eval" / "runs" / f"{args.run_id}.json"
    used_marker = ROOT / "eval" / "runs" / ".holdout-used"
    if output.exists() or used_marker.exists():
        print("The locked holdout has already been used; refusing to run it again", file=sys.stderr)
        return 2
    try:
        provider_guard()
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    used_marker.parent.mkdir(parents=True, exist_ok=True)
    try:
        with used_marker.open("x", encoding="utf-8") as marker:
            marker.write(args.run_id + "\n")
    except FileExistsError:
        print("The locked holdout has already been used; refusing to run it again", file=sys.stderr)
        return 2
    cases = json.loads((ROOT / "eval" / "holdout_cases.json").read_text(encoding="utf-8"))
    report = evaluate_cases(cases, args.run_id, k=1, cost_per_call=0.0)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"Wrote {output.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
