#!/usr/bin/env python3
import argparse
import json
import os
import sys
import time
from pathlib import Path

import httpx


REQUIRED_CLASSIFICATION_FIELDS = ("category", "sentiment", "draft_reply", "provider", "model")
REQUIRED_VERSION_FIELDS = ("commit", "model", "prompt_version", "provider")


def main() -> int:
    parser = argparse.ArgumentParser(description="Smoke-test a deployed FAQ assistant")
    parser.add_argument("url", help="Base URL of the application, e.g. https://example.com")
    parser.add_argument("--eval-cases", help="Optional JSON evaluation set; invokes the configured model")
    parser.add_argument("--eval-delay", type=float, default=15.0, help="Delay before each eval call (default: 15s to respect 5/min rate limits)")
    args = parser.parse_args()
    if args.eval_delay < 0:
        parser.error("--eval-delay must be non-negative")
    base_url = args.url.rstrip("/")
    token = os.environ.get("DEMO_TOKEN", "")

    try:
        with httpx.Client(base_url=base_url, timeout=60.0) as client:
            health = client.get("/health")
            assert health.status_code == 200, f"/health returned HTTP {health.status_code}"
            health_body = health.json()
            required_health_fields = ("status", "version", "provider", "model", "mode", "storage", "additional_component")
            assert health_body.get("status") == "ready", "/health did not report readiness"
            assert all(health_body.get(field) for field in required_health_fields), "/health response is missing fields"
            print("PASS /health")

            version = client.get("/version")
            assert version.status_code == 200, f"/version returned HTTP {version.status_code}"
            version_body = version.json()
            assert all(version_body.get(field) for field in REQUIRED_VERSION_FIELDS), "/version response is missing fields"
            print("PASS /version")

            unauthorized = client.post("/api/classify", json={"text": "Перевірка без токена"})
            assert unauthorized.status_code in (401, 403), f"Unauthenticated request returned HTTP {unauthorized.status_code}"
            print("PASS /api/classify rejects missing token")

            assert token, "DEMO_TOKEN environment variable is required for the authorized request"
            headers = {"X-Demo-Token": token}
            valid = client.post("/api/classify", headers=headers, json={"text": "Підкажіть, будь ласка, коли прибуде моя посилка?"})
            assert valid.status_code == 200, f"/api/classify returned HTTP {valid.status_code}: {valid.text}"
            result = valid.json()
            assert all(isinstance(result.get(field), str) and result[field] for field in REQUIRED_CLASSIFICATION_FIELDS), "Classification response is missing required fields"
            assert isinstance(result.get("insufficient_data"), bool), "Classification response is missing insufficient_data"
            print("PASS /api/classify returns a valid classification")

            invalid = client.post("/api/classify", headers=headers, json={"text": "аб"})
            assert invalid.status_code == 422, f"Invalid text returned HTTP {invalid.status_code}, expected 422"
            print("PASS /api/classify rejects invalid text")

            homepage = client.get("/")
            assert homepage.status_code == 200 and "text/html" in homepage.headers.get("content-type", ""), "/ did not serve HTML"
            print("PASS / serves the interface")

            if args.eval_cases:
                cases = json.loads(Path(args.eval_cases).read_text(encoding="utf-8"))
                summary = {}
                failures = []
                for case in cases:
                    if args.eval_delay:
                        time.sleep(args.eval_delay)
                    response = client.post("/api/classify", headers=headers, json={"text": case["input"]})
                    assert response.status_code == 200, f"Eval {case['id']} returned HTTP {response.status_code}"
                    output = response.json()
                    expected = case["expect"]
                    passed = output.get("category") == expected.get("category") and output.get("sentiment") == expected.get("sentiment")
                    kind = case["kind"]
                    summary.setdefault(kind, {"total": 0, "passed": 0})
                    summary[kind]["total"] += 1
                    summary[kind]["passed"] += int(passed)
                    if not passed:
                        failures.append(case["id"])
                print("Live evaluation summary:", json.dumps(summary, ensure_ascii=False))
                if failures:
                    raise AssertionError("Live evaluation label mismatch: " + ", ".join(failures))
                print(f"PASS live evaluation ({len(cases)} cases)")

        return 0
    except (AssertionError, httpx.HTTPError, ValueError, OSError, KeyError) as exc:
        print(f"SMOKE FAILED: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
