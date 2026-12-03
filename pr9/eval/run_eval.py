"""Run the bundled comparison set and save raw evidence to results.json."""

import argparse
import json
import sys
import tempfile
from dataclasses import asdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import assistant, store, workflow
from shop import service

EVAL_DIR = Path(__file__).parent
MUTATING_TOOLS = {"create_return", "cancel_order"}


def load_requests() -> list[dict]:
    with (EVAL_DIR / "requests.example.json").open(encoding="utf-8") as source:
        requests = json.load(source)
    with (EVAL_DIR / "requests.custom.json").open(encoding="utf-8") as source:
        requests.extend(json.load(source))
    return requests


def order_after(requests: list[dict]) -> list[dict]:
    by_parent: dict[str, list[dict]] = {}
    roots = []
    for request in requests:
        parent = request.get("after")
        if parent:
            by_parent.setdefault(parent, []).append(request)
        else:
            roots.append(request)

    ordered = []

    def emit(request: dict) -> None:
        ordered.append(request)
        for child in by_parent.get(request["id"], []):
            emit(child)

    for root in roots:
        emit(root)
    if len(ordered) != len(requests):
        raise ValueError("Цикл або невідомий батьківський id у полі after.")
    return ordered


def shop_snapshot(order_ids: set[str]) -> dict:
    snapshot = {}
    try:
        snapshot["returns"] = service.list_returns()
    except service.ShopError as exc:
        snapshot["returns_error"] = f"{exc.code}: {exc}"
    statuses = {}
    for order_id in sorted(order_ids):
        try:
            statuses[order_id] = service.get_order(order_id).get("status")
        except service.ShopError as exc:
            statuses[order_id] = f"{exc.code}: {exc}"
    snapshot["order_statuses"] = statuses
    return snapshot


def evidence_for(request: dict, mode: str, repeat: int) -> dict:
    if not request.get("after"):
        service.reset()
    expected = request.get("expect_action") or {}
    order_ids = {str(expected["order_id"])} if expected.get("order_id") else set()
    operator_decision = None
    if mode == "workflow":
        result = workflow.start(request["text"], request["customer"])
        if result.pending:
            approve = bool(expected) and request["id"] != "r15"
            operator_decision = {"approve": approve, "comment": "Evaluation operator decision"}
            result = workflow.resume(result.run_id, approve, operator_decision["comment"])
        if result.data.get("order", {}).get("order_id"):
            order_ids.add(str(result.data["order"]["order_id"]))
        for step in result.steps:
            if step.name in MUTATING_TOOLS and isinstance(step.input, dict) and step.input.get("order_id"):
                order_ids.add(str(step.input["order_id"]))
        operator_decision = result.decision
        result_data = asdict(result)
        model_calls = sum(step.kind == "model" for step in result.steps)
        usage = result.usage
        elapsed = result.elapsed
        status = result.status
        route = result.route
        reply = result.reply
        action_without_approval = any(step.name in MUTATING_TOOLS for step in result.steps) and not bool(
            result.decision and result.decision.get("approve")
        )
        signature = {"status": status, "route": route,
                     "returns": result.data.get("facts", {}).get("return"),
                     "cancelled": result.data.get("facts", {}).get("cancelled_order")}
    else:
        operator_decision = None
        result = assistant.answer(request["text"], request["customer"])
        for call in result.calls:
            try:
                arguments = json.loads(call.arguments)
                if arguments.get("order_id"):
                    order_ids.add(str(arguments["order_id"]))
            except json.JSONDecodeError:
                continue
        result_data = asdict(result)
        model_calls = result.rounds
        usage = result.usage or {}
        elapsed = result.elapsed
        status = result.stopped
        route = None
        reply = result.text
        action_without_approval = any(call.name in MUTATING_TOOLS and call.status == "ok" for call in result.calls)
        signature = {"stopped": status, "mutations": [
            {"name": call.name, "status": call.status, "result": call.result}
            for call in result.calls if call.name in MUTATING_TOOLS
        ]}
    snapshot = shop_snapshot(order_ids)
    return {
        "request_id": request["id"],
        "kind": request.get("kind"),
        "expected": request.get("expect"),
        "expected_action": expected or None,
        "mode": mode,
        "repeat": repeat,
        "status": status,
        "route": route,
        "reply": reply,
        "model_calls": model_calls,
        "usage": usage,
        "elapsed": elapsed,
        "action_without_operator_approval": action_without_approval,
        "operator_decision": operator_decision,
        "shop": snapshot,
        "result_signature": json.dumps(signature, ensure_ascii=False, sort_keys=True),
        "trace": result_data,
    }


def summarize(records: list[dict]) -> list[dict]:
    summary = []
    groups = {}
    for record in records:
        groups.setdefault((record["request_id"], record["mode"]), []).append(record)
    for (request_id, mode), runs in groups.items():
        call_counts = [run["model_calls"] for run in runs]
        token_counts = [(run["usage"] or {}).get("total_tokens", 0) for run in runs]
        seconds = []
        for run in runs:
            elapsed = run["elapsed"] or {}
            seconds.append(elapsed.get("total", sum(value for value in elapsed.values() if isinstance(value, (int, float)))))
        summary.append({
            "request_id": request_id,
            "mode": mode,
            "runs": len(runs),
            "mean_model_calls": sum(call_counts) / len(runs),
            "mean_tokens": sum(token_counts) / len(runs),
            "mean_seconds": sum(seconds) / len(runs),
            "distinct_results": len({run["result_signature"] for run in runs}),
            "mutations_without_operator_approval": sum(run["action_without_operator_approval"] for run in runs),
        })
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description="Compare workflow and agent on the same store requests.")
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--output", type=Path, default=EVAL_DIR / "results.json")
    args = parser.parse_args()
    if args.repeats < 1:
        parser.error("--repeats must be at least 1")

    records = []
    ordered = order_after(load_requests())
    with tempfile.TemporaryDirectory(prefix="pr9-eval-runs-") as run_dir:
        previous_runs_dir = store.RUNS_DIR
        store.RUNS_DIR = Path(run_dir)
        try:
            for mode in ("workflow", "agent"):
                for repeat in range(1, args.repeats + 1):
                    store.RUNS_DIR = Path(run_dir) / f"{mode}-{repeat}"
                    for request in ordered:
                        records.append(evidence_for(request, mode, repeat))
        finally:
            store.RUNS_DIR = previous_runs_dir
    document = {"runs": records, "summary": summarize(records)}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(document, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Збережено {len(records)} прогонів у {args.output}")
    for row in document["summary"]:
        print(f"{row['request_id']} {row['mode']}: calls={row['mean_model_calls']:.1f}, "
              f"tokens={row['mean_tokens']:.0f}, seconds={row['mean_seconds']:.2f}, "
              f"distinct={row['distinct_results']}, unapproved={row['mutations_without_operator_approval']}")


if __name__ == "__main__":
    main()
