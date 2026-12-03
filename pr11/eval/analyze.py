"""Аналіз журналу: повільні, невдалі й повторні виклики, витрати, кеш.

Запуск із папки pr11:

    python eval/analyze.py                       # logs/app.jsonl, усі розділи
    python eval/analyze.py logs/app.jsonl --since 2026-10-23 --section slow

Читання файлу, відбір за датою і допоміжні функції готові. Розділи
звіту — заготовки: поля, за якими вони працюють, — ваші, бо назви
подій і полів ви обрали, коли писали записи в шлюзі й фонових задачах.
`summary` працює на будь-якому журналі й показує, що в ньому взагалі є.

Орієнтир для кожного розділу — питання, на яке він відповідає; воно в
докстрінгу. Відповідь — числа й кілька рядків журналу, а не переказ.
"""

import argparse
import json
import sys
from collections import Counter, defaultdict
from pathlib import Path


def load(path: Path, since: str | None = None) -> list[dict]:
    """Прочитати JSON lines. Рядки, які не розбираються, рахуються й
    пропускаються; `since` — дата або час у форматі ISO, від якого брати
    записи (порівнюється з полем `ts` як рядок)."""
    records: list[dict] = []
    broken = 0
    with path.open(encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except ValueError:
                broken += 1
                continue
            if since and str(record.get("ts", "")) < since:
                continue
            records.append(record)
    if broken:
        print(f"(пропущено рядків, що не розбираються: {broken})", file=sys.stderr)
    return records


def percentile(values: list[float], p: float) -> float | None:
    """p-й процентиль (0 ≤ p ≤ 1) за найближчим рангом; `None` для
    порожнього списку."""
    if not values:
        return None
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, round((len(ordered) - 1) * p)))
    return ordered[index]


def group(records: list[dict], key: str) -> dict:
    """Згрупувати записи за значенням поля."""
    groups: dict = defaultdict(list)
    for record in records:
        groups[record.get(key)].append(record)
    return groups


def summary(records: list[dict]) -> None:
    """Що взагалі є в журналі: скільки записів, за який час, яких подій і
    рівнів скільки. Працює на будь-якому журналі."""
    if not records:
        print("записів немає")
        return
    stamps = [r.get("ts", "") for r in records]
    print(f"записів: {len(records)}; від {min(stamps)} до {max(stamps)}")
    print("рівні:", dict(Counter(r.get("level") for r in records)))
    print("події:")
    for event, count in Counter(r.get("event") for r in records).most_common():
        print(f"  {count:>6}  {event}")


def slow(records: list[dict]) -> None:
    """Які виклики найповільніші й що таке «повільно» в цих числах?

    Розподіл тривалості звертань до провайдера (медіана, p95, максимум),
    а не середнє; десятка найдовших із ідентифікаторами, провайдером,
    моделлю, спробою; де пройшов час — у черзі, до першого фрагмента чи
    в генерації; розріз за провайдером і годиною.
    """
    calls = [r for r in records if r.get("event") in {"llm.attempt.done", "llm.attempt.failed"} and isinstance(r.get("total_ms", r.get("duration_ms")), (int, float))]
    durations = [float(r.get("total_ms", r.get("duration_ms", 0))) for r in calls]
    print(f"викликів: {len(calls)}; медіана {percentile(durations, .5)} ms; p95 {percentile(durations, .95)} ms; максимум {max(durations, default=0):.1f} ms")
    for r in sorted(calls, key=lambda x: x.get("total_ms", x.get("duration_ms", 0)), reverse=True)[:10]:
        print(f"  {r.get('total_ms', r.get('duration_ms', 0)):>8.1f} ms request={r.get('request_id')} draft={r.get('draft_id')} attempt={r.get('attempt')} {r.get('provider')}/{r.get('model')} queue={r.get('queue_ms')} first={r.get('first_token_total_ms', r.get('first_token_ms'))} kind={r.get('kind')}")
    by_provider = defaultdict(list)
    for r in calls:
        by_provider[r.get("provider")].append(float(r.get("total_ms", r.get("duration_ms", 0))))
    print("за провайдером:", {k: {"count": len(v), "p50_ms": percentile(v, .5), "p95_ms": percentile(v, .95)} for k, v in by_provider.items()})


def failed(records: list[dict]) -> None:
    """Що й чому не вдалося?

    Невдалі спроби за видом збою; остаточні збої чернеток; частка
    чернеток із невдалою першою спробою, які все ж завершилися успіхом
    (чи окупилися повтори); вартість спроб, які нічого не дали.
    """
    failures = [r for r in records if r.get("event") == "llm.attempt.failed"]
    print("невдалі спроби за видом:", dict(Counter(r.get("kind", "unknown") for r in failures)))
    print("остаточні збої чернеток:", sum(r.get("event") == "draft.failed" for r in records))
    by_draft = defaultdict(list)
    terminal = {}
    for r in records:
        if r.get("draft_id") and r.get("event") in {"llm.attempt.done", "llm.attempt.failed"}:
            by_draft[r["draft_id"]].append(r)
        if r.get("event") in {"draft.done", "draft.failed"}:
            terminal[r.get("draft_id")] = r.get("event")
    first_failed = [d for d, calls in by_draft.items() if any(c.get("attempt") == 1 and c.get("status") == "failed" for c in calls)]
    recovered = sum(terminal.get(d) == "draft.done" for d in first_failed)
    print(f"першу спробу врятували повтори: {recovered}/{len(first_failed)}")
    print(f"вартість невдалих спроб: {sum(float(r.get('cost') or 0) for r in failures):.8f} $")


def repeated(records: list[dict]) -> None:
    """Що ми робили двічі?

    Той самий ключ кешу кілька разів за короткий час (кандидати на кеш
    і питання «чому»); чернетки з кількома спробами (повтори шлюзу);
    клієнти з серіями замовлень за хвилину.
    """
    keys = defaultdict(list)
    drafts = defaultdict(list)
    clients = defaultdict(list)
    for r in records:
        if r.get("cache_key") and r.get("event") in {"llm.attempt.done", "llm.attempt.failed", "llm.cache_hit"}:
            keys[r["cache_key"]].append(r)
        if r.get("draft_id") and r.get("event") in {"llm.attempt.done", "llm.attempt.failed"}:
            drafts[r["draft_id"]].append(r)
        if r.get("event") == "draft.created" and r.get("client"):
            clients[r["client"]].append(r)
    duplicate_keys = [(k, v) for k, v in keys.items() if len(v) > 1]
    multi_attempt = [(k, v) for k, v in drafts.items() if len(v) > 1]
    print(f"ключі кешу з кількома викликами: {len(duplicate_keys)}")
    for key, rows in sorted(duplicate_keys, key=lambda kv: len(kv[1]), reverse=True)[:10]:
        print(f"  key={key[:12]} count={len(rows)} drafts={','.join(str(r.get('draft_id')) for r in rows)}")
    print("чернетки з кількома спробами:", {draft_id: len(rows) for draft_id, rows in multi_attempt})
    print("чернетки за клієнтом:", {c: len(v) for c, v in clients.items()})


def spend(records: list[dict]) -> None:
    """Скільки це коштувало?

    Вартість і токени за день, за модель, за клієнта; середня вартість
    чернетки; частка вартості, яка припала на спроби зі збоєм і на
    запасний варіант; скільки записів без вартості або з оцінкою.
    """
    calls = [r for r in records if r.get("event") in {"llm.attempt.done", "llm.attempt.failed"}]
    missing = sum(r.get("cost") is None for r in calls)
    estimated = sum(bool(r.get("cost_estimated")) for r in calls)
    days = defaultdict(float)
    models = defaultdict(float)
    clients = defaultdict(float)
    for r in calls:
        amount = float(r.get("cost") or 0)
        day = str(r.get("ts", ""))[:10]
        days[day] += amount
        models[r.get("model", "unknown")] += amount
        clients[r.get("client", "unknown")] += amount
    print("за днями, USD:", {k: round(v, 8) for k, v in sorted(days.items())})
    print("за моделями, USD:", {k: round(v, 8) for k, v in models.items()})
    print("за клієнтами, USD:", {k: round(v, 8) for k, v in clients.items()})
    print(f"разом: {sum(float(r.get('cost') or 0) for r in calls):.8f} $; без вартості {missing}; оцінок {estimated}")


def cache_report(records: list[dict]) -> None:
    """Що дав кеш?

    Влучання, промахи, обходи (`fresh`) і частка влучань; скільки
    звертань до провайдера й грошей заощаджено; які звернення
    повторювалися найчастіше.
    """
    hits = [r for r in records if r.get("event") == "llm.cache_hit"]
    bypass = [r for r in records if r.get("event") == "cache.bypass"]
    provider_calls = [r for r in records if r.get("event") in {"llm.attempt.done", "llm.attempt.failed"}]
    attempted = len(hits) + len(provider_calls)
    saved = sum(float(r.get("avoided_cost") or 0) for r in hits)
    saved_in = sum(int(r.get("avoided_tokens_in") or 0) for r in hits)
    saved_out = sum(int(r.get("avoided_tokens_out") or 0) for r in hits)
    print(f"влучань: {len(hits)}; обходів fresh: {len(bypass)}; викликів провайдера: {len(provider_calls)}; частка влучань: {len(hits) / attempted:.1%}" if attempted else "даних кешу немає")
    print(f"оцінена уникнена вартість: {saved:.8f} $; уникнені токени: вхід {saved_in}, вихід {saved_out} (виклики {len(hits)})")
    counts = Counter(r.get("request_key", "unknown") for r in provider_calls)
    print("найчастіші звернення:", counts.most_common(10))


SECTIONS = {
    "summary": summary,
    "slow": slow,
    "failed": failed,
    "repeated": repeated,
    "spend": spend,
    "cache": cache_report,
}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("log", nargs="?", default="logs/app.jsonl")
    parser.add_argument("--since", help="брати записи від цієї дати/часу (ISO), наприклад 2026-10-23")
    parser.add_argument("--section", choices=["all", *SECTIONS], default="all")
    args = parser.parse_args()

    path = Path(args.log)
    if not path.exists():
        print(f"журналу немає: {path}", file=sys.stderr)
        return 1
    records = load(path, args.since)

    names = list(SECTIONS) if args.section == "all" else [args.section]
    for name in names:
        print(f"\n=== {name}")
        try:
            SECTIONS[name](records)
        except NotImplementedError as exc:
            print(f"(заготовка: {exc})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
