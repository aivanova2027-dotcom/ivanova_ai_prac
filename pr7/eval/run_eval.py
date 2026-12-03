import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.extraction import process


def normalize(value):
    if value is None:
        return None
    if isinstance(value, float):
        return f"{value:.2f}"
    if isinstance(value, str):
        text = " ".join(value.strip().split()).replace("\u00a0", " ")
        text = text.replace("'", "").replace("’", "").replace("ʼ", "").replace("`", "")
        if text.startswith("UA"):
            return "".join(text.split()).upper()
        if "," in text and text.replace(" ", "").replace(".", "").replace(",", "").isdigit():
            text = text.replace(" ", "").replace(".", "").replace(",", ".")
        try:
            from decimal import Decimal
            number = Decimal(text.replace(" ", ""))
            if "." in text:
                return f"{number:.2f}"
        except Exception:
            pass
        return text
    return value


def flatten(obj, prefix=""):
    out = {}
    for key, value in (obj or {}).items():
        path = f"{prefix}.{key}" if prefix else key
        if isinstance(value, dict):
            out.update(flatten(value, path))
        elif isinstance(value, list):
            for index, item in enumerate(value):
                if isinstance(item, dict):
                    out.update(flatten(item, f"{path}.{index}"))
                else:
                    out[f"{path}.{index}"] = normalize(item)
        else:
            out[path] = normalize(value)
    return out


def classify(expected, actual):
    if expected is None:
        return "вигадка" if actual is not None else "правильно"
    if actual is None:
        return "пропуск"
    return "правильно" if normalize(expected) == normalize(actual) else "помилка"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("-o", "--output", type=Path, default=ROOT / "eval" / "results.json")
    args = parser.parse_args()

    expected = json.loads((ROOT / "samples" / "expected.json").read_text(encoding="utf-8"))
    records = []
    for rel, meta in expected.items():
        path = ROOT / "samples" / rel
        if not path.exists():
            continue
        try:
            result = process(path.read_bytes())
            document = result.document or {}
            statuses = {}
            actual_flat = flatten(document)
            expected_flat = flatten(meta["fields"])
            for field in sorted(set(expected_flat) | set(actual_flat)):
                status = classify(expected_flat.get(field), actual_flat.get(field))
                statuses[field] = status
            bad_fields = [field for field, status in statuses.items() if status in ("помилка", "вигадка")]
            caught = []
            quiet = []
            for field in bad_fields:
                if any(issue.field == field or issue.field.startswith(field) or field.startswith(issue.field) for issue in result.issues):
                    caught.append(field)
                elif result.decision == "auto":
                    quiet.append(field)
            records.append({
                "file": rel,
                "variant": meta["variant"],
                "statuses": statuses,
                "decision": result.decision,
                "expected_decision": meta["expected_decision"],
                "rules": [{"field": i.field, "rule": i.rule, "severity": i.severity, "message": i.message} for i in result.issues],
                "expected_checks": meta["expected_checks"],
                "caught_fields": caught,
                "quiet_fields": quiet,
                "usage": result.usage,
                "elapsed": result.elapsed,
                "raw_response": result.raw_response,
            })
        except Exception as exc:
            records.append({"file": rel, "variant": meta["variant"], "error": f"{type(exc).__name__}: {exc}"})

    summary = {}
    for variant in sorted(set(r["variant"] for r in records)):
        rows = [r for r in records if r["variant"] == variant and "statuses" in r]
        counts = {name: sum(status == name for r in rows for status in r["statuses"].values()) for name in ("правильно", "помилка", "пропуск", "вигадка")}
        summary[variant] = {
            "files": len(rows),
            **counts,
            "caught_fields": sum(len(r["caught_fields"] ) for r in rows),
            "quiet_fields": sum(len(r["quiet_fields"] ) for r in rows),
            "decision_matches": sum(r["decision"] == r["expected_decision"] for r in rows),
            "prompt_tokens": sum((r["usage"] or {}).get("prompt_tokens") or 0 for r in rows),
        }

    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps({"summary": summary, "records": records}, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    print(f"Saved: {args.output}")


if __name__ == "__main__":
    main()
