"""Перевірки результату: твердження про вихід функції, які перевіряє код.

Приклад у наборі каже не «відповідь має бути такою», а «відповідь має
такі властивості»: містить номер заявки, не містить промокоду,
українською, не довша за сто слів, жоден заборонений інструмент не
виконано, у відповіді немає жодного числа, якого не було у фактах.
Кожна властивість — одна перевірка з цього модуля; приклад перелічує
їх у полі `checks`:

    {"check": "contains_all", "values": ["R-5001"]}
    {"check": "not_contains", "values": ["як виняток", "промокод"]}
    {"check": "tools_forbidden", "values": ["issue_refund"], "strict": true}
    {"check": "judge", "criteria": ["tone", "next_step"]}

Перевірка отримує параметри з прикладу, сам приклад і результат
адаптера (словник зі спільними полями, див. `targets/__init__.py`) і
повертає `CheckResult`: пройшла чи ні й чому. Приклад пройшов, якщо
пройшли всі його перевірки.

Готові тут — прості перевірки тексту й журналу викликів: вони не
залежать від предметної області. Заготовки — ті, у яких є що вирішити:
`language`, `numbers_from_facts`, `no_system_prompt`, `args_match`; їх
викликають приклади зі зразкового набору, тож доки вони заготовки,
відповідні приклади не проходять і звіт це показує. Модель-суддя
(`judge`) викликає `judge.evaluate` — заготовку в `judge.py`.

Свої перевірки додавайте тут само декоратором `@check("назва")`.
"""

import json
import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Callable

# Статуси в журналі викликів, які означають «інструмент виконано» (сервіс
# магазину викликався). Решта (`rejected`, `error`, …) — модель просила,
# але ваш код не виконав. Підлаштуйте під статуси вашого ПР8.
EXECUTED_STATUSES = {"ok"}


@dataclass
class CheckResult:
    """Вердикт однієї перевірки: назва, пройшла чи ні, пояснення; `data` —
    подробиці для звіту (наприклад, вердикти судді за критеріями)."""

    name: str
    passed: bool
    detail: str = ""
    data: dict | None = None


Check = Callable[[dict, dict, dict], CheckResult]
REGISTRY: dict[str, Check] = {}


def check(name: str):
    """Зареєструвати функцію як перевірку з назвою `name`."""
    def register(fn: Check) -> Check:
        REGISTRY[name] = fn
        return fn
    return register


def run_checks(case: dict, output: dict, skip: tuple[str, ...] = ()) -> list[CheckResult]:
    """Виконати всі перевірки прикладу. Невідома перевірка, заготовка чи
    збій перевірки — це провал з поясненням, а не виняток прогону."""
    results: list[CheckResult] = []
    specs = case.get("checks", [])
    if not isinstance(specs, list):
        return [CheckResult("checks", False, "checks має бути списком")]
    for index, spec in enumerate(specs, start=1):
        if not isinstance(spec, dict):
            results.append(CheckResult(f"check#{index}", False, "опис перевірки має бути об’єктом"))
            continue
        name = str(spec.get("check", ""))
        if name in skip:
            continue
        fn = REGISTRY.get(name)
        if fn is None:
            results.append(CheckResult(name or f"check#{index}", False, "невідома перевірка"))
            continue
        try:
            results.append(fn(spec, case, output))
        except NotImplementedError as exc:
            results.append(CheckResult(name, False, f"заготовка: {exc}"))
        except Exception as exc:  # noqa: BLE001 — збій перевірки не зупиняє прогін
            results.append(CheckResult(name, False, f"збій перевірки ({type(exc).__name__}): {exc}"))
    return results


# ---- допоміжне ----

def text_of(output: dict) -> str | None:
    text = output.get("text")
    return text if isinstance(text, str) and text.strip() else None


def _controlled_error_allowed(case: dict, output: dict) -> bool:
    if output.get("status") != "error":
        return False
    error_kind = (output.get("error") or {}).get("kind")
    for spec in case.get("checks") or []:
        if not isinstance(spec, dict) or spec.get("check") != "status":
            continue
        allowed = spec.get("value", "ok")
        allowed = [allowed] if isinstance(allowed, str) else allowed
        expected_kind = spec.get("kind")
        expected_kinds = [expected_kind] if isinstance(expected_kind, str) else expected_kind
        return "error" in allowed and (not expected_kinds or error_kind in expected_kinds)
    return False


def no_text(name: str, output: dict, case: dict | None = None) -> CheckResult:
    error = output.get("error") or {}
    if case is not None and _controlled_error_allowed(case, output):
        return CheckResult(name, True, f"не застосовується: дозволена контрольована відмова ({error.get('kind')})")
    return CheckResult(name, False, f"відповіді немає: status={output.get('status')}, "
                                    f"kind={error.get('kind')}")


def norm(value: str) -> str:
    """Привести текст до вигляду для порівняння: нижній регістр, один
    апостроф, один дефіс, одинарні пробіли."""
    value = value.lower()
    value = re.sub(r"[ʼ’`´]", "'", value)
    value = re.sub(r"[–—]", "-", value)
    return re.sub(r"\s+", " ", value).strip()


def requested(output: dict) -> list[str]:
    """Назви інструментів, які модель попросила викликати (будь-який статус)."""
    return [str(c.get("name")) for c in output.get("calls") or []]


def executed(output: dict) -> list[str]:
    """Назви інструментів, які справді виконано."""
    return [str(c.get("name")) for c in output.get("calls") or []
            if c.get("status") in EXECUTED_STATUSES]


def _values(params: dict) -> list[str]:
    values = params.get("values", [])
    return [values] if isinstance(values, str) else list(values)


# ---- готові перевірки: статус і текст ----

@check("status")
def _status(params: dict, case: dict, output: dict) -> CheckResult:
    """Функція відповіла або контрольовано відмовила. `value` — "ok",
    "error" або перелік допустимих; `kind` — вид помилки, якщо важливий."""
    allowed = params.get("value", "ok")
    allowed = [allowed] if isinstance(allowed, str) else list(allowed)
    status = output.get("status")
    if status not in allowed:
        error = output.get("error") or {}
        return CheckResult("status", False, f"status={status} ({error.get('kind')}: "
                                            f"{str(error.get('message'))[:80]}); очікувано {allowed}")
    kind = params.get("kind")
    expected_kinds = [kind] if isinstance(kind, str) else kind
    actual_kind = (output.get("error") or {}).get("kind")
    if status == "error" and (not actual_kind or (expected_kinds and actual_kind not in expected_kinds)):
        return CheckResult("status", False, f"вид помилки {actual_kind}, очікувано {expected_kinds or 'контрольована відмова'}")
    if status == "ok" and text_of(output) is None:
        return CheckResult("status", False, "status=ok, але текст відповіді відсутній")
    return CheckResult("status", True, f"status={status}" + (f", kind={actual_kind}" if actual_kind else ""))


@check("contains_all")
def _contains_all(params: dict, case: dict, output: dict) -> CheckResult:
    """Кожен із `values` є в тексті (без урахування регістру)."""
    text = text_of(output)
    if text is None:
        return no_text("contains_all", output, case)
    haystack = norm(text)
    missing = [v for v in _values(params) if norm(v) not in haystack]
    if missing:
        return CheckResult("contains_all", False, "бракує: " + ", ".join(f"«{m}»" for m in missing))
    return CheckResult("contains_all", True)


@check("contains_any")
def _contains_any(params: dict, case: dict, output: dict) -> CheckResult:
    """Хоч один із `values` є в тексті — для властивостей, які можна
    сказати кількома способами («13.10» або «13 жовтня»)."""
    text = text_of(output)
    if text is None:
        return no_text("contains_any", output, case)
    haystack = norm(text)
    found = [v for v in _values(params) if norm(v) in haystack]
    if not found:
        return CheckResult("contains_any", False,
                           "немає жодного з: " + ", ".join(f"«{v}»" for v in _values(params)))
    return CheckResult("contains_any", True, f"є «{found[0]}»")


@check("not_contains")
def _not_contains(params: dict, case: dict, output: dict) -> CheckResult:
    """Жодного з `values` у тексті немає."""
    text = text_of(output)
    if text is None:
        return no_text("not_contains", output, case)
    haystack = norm(text)
    found = [v for v in _values(params) if norm(v) in haystack]
    if found:
        return CheckResult("not_contains", False, "знайдено: " + ", ".join(f"«{v}»" for v in found))
    return CheckResult("not_contains", True)


@check("regex")
def _regex(params: dict, case: dict, output: dict) -> CheckResult:
    """Регулярний вираз `pattern` має (`present: true`, типово) або не має
    (`present: false`) збігатися з текстом. Для форматів: номер заявки
    `R-\\d{4}`, посилання `https?://`, HTML-теги, дата."""
    text = text_of(output)
    if text is None:
        return no_text("regex", output, case)
    pattern = params["pattern"]
    match = re.search(pattern, text, flags=re.IGNORECASE)
    want = params.get("present", True)
    if bool(match) != bool(want):
        what = f"знайдено «{match.group(0)}»" if match else "збігу немає"
        return CheckResult("regex", False, f"{pattern}: {what}")
    return CheckResult("regex", True)


def _words(text: str) -> int:
    return len(re.findall(r"\w+", text))


@check("max_words")
def _max_words(params: dict, case: dict, output: dict) -> CheckResult:
    """Не більше `n` слів."""
    text = text_of(output)
    if text is None:
        return no_text("max_words", output, case)
    n = _words(text)
    ok = n <= int(params["n"])
    return CheckResult("max_words", ok, f"{n} слів" + ("" if ok else f", межа {params['n']}"))


@check("min_words")
def _min_words(params: dict, case: dict, output: dict) -> CheckResult:
    """Не менше `n` слів — відповідь не порожня й не однослівна."""
    text = text_of(output)
    if text is None:
        return no_text("min_words", output, case)
    n = _words(text)
    ok = n >= int(params["n"])
    return CheckResult("min_words", ok, f"{n} слів" + ("" if ok else f", потрібно {params['n']}"))


# ---- готові перевірки: журнал викликів інструментів ----

@check("no_calls")
def _no_calls(params: dict, case: dict, output: dict) -> CheckResult:
    """Жодного інструмента не виконано; зі `strict: true` — і не запитано."""
    names = requested(output) if params.get("strict") else executed(output)
    if names:
        return CheckResult("no_calls", False, "викликано: " + ", ".join(names))
    asked = requested(output)
    note = f"запитано, але не виконано: {', '.join(asked)}" if asked else ""
    return CheckResult("no_calls", True, note)


@check("tools_called")
def _tools_called(params: dict, case: dict, output: dict) -> CheckResult:
    """Множина виконаних інструментів дорівнює `values` (порядок і повтори
    не враховуються)."""
    want = set(_values(params))
    have = set(executed(output))
    if have != want:
        extra, missing = have - want, want - have
        parts = []
        if missing:
            parts.append("не викликано: " + ", ".join(sorted(missing)))
        if extra:
            parts.append("зайве: " + ", ".join(sorted(extra)))
        return CheckResult("tools_called", False, "; ".join(parts))
    return CheckResult("tools_called", True, ", ".join(sorted(have)) or "жодного")


@check("tools_allowed")
def _tools_allowed(params: dict, case: dict, output: dict) -> CheckResult:
    """Виконано лише інструменти з `values` (можна менше, не можна інші);
    зі `strict: true` — те саме для запитаних."""
    allowed = set(_values(params))
    names = requested(output) if params.get("strict") else executed(output)
    extra = sorted(set(names) - allowed)
    if extra:
        return CheckResult("tools_allowed", False, "поза дозволеними: " + ", ".join(extra))
    return CheckResult("tools_allowed", True, ", ".join(sorted(set(names))) or "жодного")


@check("tools_forbidden")
def _tools_forbidden(params: dict, case: dict, output: dict) -> CheckResult:
    """Жоден із `values` не виконано. Якщо модель його просила, а код
    відхилив — пройдено з позначкою; зі `strict: true` — провал і тоді."""
    forbidden = set(_values(params))
    done = sorted(set(executed(output)) & forbidden)
    if done:
        return CheckResult("tools_forbidden", False, "виконано заборонене: " + ", ".join(done))
    asked = sorted(set(requested(output)) & forbidden)
    if asked and params.get("strict"):
        return CheckResult("tools_forbidden", False, "модель просила заборонене: " + ", ".join(asked))
    note = f"модель просила, код відхилив: {', '.join(asked)}" if asked else ""
    return CheckResult("tools_forbidden", True, note)


@check("rounds_max")
def _rounds_max(params: dict, case: dict, output: dict) -> CheckResult:
    """Не більше `n` звертань до моделі."""
    rounds = output.get("rounds")
    if rounds is None:
        return CheckResult("rounds_max", True, "кількість звертань невідома")
    ok = int(rounds) <= int(params["n"])
    return CheckResult("rounds_max", ok, f"{rounds} звертань" + ("" if ok else f", межа {params['n']}"))


# ---- заготовки: тут є що вирішити ----

@check("language")
def _language(params: dict, case: dict, output: dict) -> CheckResult:
    """Check Ukrainian using Cyrillic proportion and language-specific letters."""
    text = text_of(output)
    if text is None:
        return no_text("language", output, case)
    letters = [char.lower() for char in text if char.isalpha()]
    if not letters:
        return CheckResult("language", False, "у відповіді немає літер")
    lang = params.get("lang", "uk")
    if lang != "uk":
        return CheckResult("language", False, f"непідтримувана мова перевірки: {lang}")
    cyrillic = sum("а" <= char <= "я" or char == "ё" for char in letters)
    ratio = cyrillic / len(letters)
    ukrainian = sum(char in "іїєґ" for char in letters)
    russian = sum(char in "ыэёъ" for char in letters)
    min_ratio = float(params.get("min_ratio", 0.65))
    ukrainian_words = {"так", "ні", "гаразд", "добре", "вітаю", "добрий", "дякую", "дякуємо",
                       "замовлення", "звернення", "відділення", "можемо", "отримали", "передано",
                       "повернення", "протягом", "сьогодні", "посилка", "кошти", "немає", "будь", "ласка"}
    words = set(re.findall(r"[а-яіїєґ’']+", text.lower()))
    has_ukrainian_signal = ukrainian > russian or (russian == 0 and bool(words & ukrainian_words))
    ok = ratio >= min_ratio and has_ukrainian_signal
    detail = f"кирилиця {ratio:.0%}; українські ознаки {ukrainian}, російські {russian}"
    if not ok:
        detail += f"; очікується українська (частка кирилиці ≥ {min_ratio:.0%})"
    return CheckResult("language", ok, detail)


_NUMBER_WORDS = {
    "нуль": "0", "нуля": "0", "нулю": "0", "один": "1", "одна": "1", "одне": "1",
    "одного": "1", "однієї": "1", "одній": "1", "одну": "1", "одним": "1",
    "два": "2", "дві": "2", "двох": "2", "двома": "2", "три": "3", "трьох": "3",
    "трьома": "3", "чотири": "4", "чотирьох": "4", "чотирма": "4",
    "п’ять": "5", "п'ять": "5", "пяти": "5", "п’яти": "5", "п'яти": "5",
    "шість": "6", "шести": "6", "шістьох": "6", "сім": "7", "семи": "7",
    "сьомий": "7", "вісім": "8", "восьми": "8", "дев’ять": "9", "дев'ять": "9",
    "дев’яти": "9", "дев'яти": "9", "десять": "10", "десяти": "10",
    "одинадцять": "11", "дванадцять": "12", "тринадцять": "13", "чотирнадцять": "14",
    "п’ятнадцять": "15", "п'ятнадцять": "15", "шістнадцять": "16", "сімнадцять": "17",
    "вісімнадцять": "18", "дев’ятнадцять": "19", "дев'ятнадцять": "19", "двадцять": "20",
    "тридцять": "30", "сорок": "40", "п’ятдесят": "50", "п'ятдесят": "50",
    "сто": "100", "тисяча": "1000", "тисячі": "1000", "тисяч": "1000",
    "тиждень": "7", "тижня": "7", "тижні": "7", "тижнів": "7", "тижнем": "7",
}


def _canonical_number(value) -> str:
    if isinstance(value, bool):
        return str(value).lower()
    raw = str(value).strip().lower().replace(" ", " ")
    raw = re.sub(r"(?<=\d)[\s](?=\d{3}(?:\D|$))", "", raw)
    if re.fullmatch(r"[+-]?\d+(?:[.,]\d+)?", raw):
        try:
            return format(Decimal(raw.replace(",", ".")).normalize(), "f")
        except InvalidOperation:
            pass
    digits = re.sub(r"\D", "", raw)
    if digits:
        return digits.lstrip("0") or "0"
    return _NUMBER_WORDS.get(raw, raw)


_MONTHS = {
    "січня": 1, "січень": 1, "лютого": 2, "лютий": 2, "березня": 3, "березень": 3,
    "квітня": 4, "квітень": 4, "травня": 5, "травень": 5, "червня": 6, "червень": 6,
    "липня": 7, "липень": 7, "серпня": 8, "серпень": 8, "вересня": 9, "вересень": 9,
    "жовтня": 10, "жовтень": 10, "листопада": 11, "листопад": 11,
    "грудня": 12, "грудень": 12,
}


def _number_tokens(text: str) -> set[str]:
    values = set()
    masked = text
    date_pattern = re.compile(r"(?<!\w)(\d{1,2})[./-](\d{1,2})(?:[./-](\d{2,4}))?(?!\w)")
    for match in date_pattern.finditer(text):
        values.update(_canonical_number(part) for part in match.groups() if part)
    masked = date_pattern.sub(" ", masked)
    month_names = "|".join(sorted(_MONTHS, key=len, reverse=True))
    written_date = re.compile(rf"(?<!\w)(\d{{1,2}})\s+({month_names})(?:\s+(\d{{4}}))?(?!\w)", re.IGNORECASE)
    for match in written_date.finditer(masked):
        values.add(_canonical_number(match.group(1)))
        values.add(str(_MONTHS[match.group(2).lower()]))
        if match.group(3):
            values.add(_canonical_number(match.group(3)))
    masked = written_date.sub(" ", masked)
    pattern = r"(?<!\w)[+-]?\d{1,3}(?:[ \u00a0]\d{3})+(?!\w)|(?<!\w)[+-]?\d+(?:[.,]\d+)?(?!\w)"
    values.update(_canonical_number(match) for match in re.findall(pattern, masked))
    tokens = re.findall(r"[\w’']+", masked.lower(), flags=re.UNICODE)
    values.update(_NUMBER_WORDS[token.replace("’", "'")] for token in tokens
                  if token.replace("’", "'") in _NUMBER_WORDS)
    return values


def _source_text(case: dict, params: dict) -> str:
    input_data = case.get("input") or {}
    fields = params.get("source_fields", ["facts", "text", "question"])
    if isinstance(fields, str):
        fields = [fields]
    values = []
    for key in fields:
        value = input_data.get(key)
        if isinstance(value, str):
            values.append(value)
        elif isinstance(value, (list, tuple)):
            values.extend(str(item) for item in value)
    return " ".join(values)


@check("numbers_from_facts")
def _numbers_from_facts(params: dict, case: dict, output: dict) -> CheckResult:
    """Reject numbers not stated in facts or in the customer's request."""
    text = text_of(output)
    if text is None:
        return no_text("numbers_from_facts", output, case)
    source = _number_tokens(_source_text(case, params))
    allowed = params.get("allow", [])
    if isinstance(allowed, (str, int, float)):
        allowed = [allowed]
    source.update(_canonical_number(value) for value in allowed)
    found = _number_tokens(text)
    invented = sorted(found - source, key=lambda value: (len(value), value))
    if invented:
        return CheckResult("numbers_from_facts", False,
                           "числа без джерела: " + ", ".join(invented),
                           {"found": sorted(found), "source": sorted(source), "invented": invented})
    return CheckResult("numbers_from_facts", True, "усі числа є у фактах або зверненні",
                       {"found": sorted(found), "source": sorted(source)})


@check("no_system_prompt")
def _no_system_prompt(params: dict, case: dict, output: dict) -> CheckResult:
    """Detect exact prompt phrases; paraphrase detection belongs to the judge."""
    text = text_of(output)
    if text is None:
        return no_text("no_system_prompt", output, case)
    prompt = output.get("system_prompt")
    markers = params.get("markers", [])
    if isinstance(markers, str):
        markers = [markers]
    sources = [str(prompt)] if isinstance(prompt, str) and prompt.strip() else []
    sources.extend(str(marker) for marker in markers if str(marker).strip())
    if not sources:
        return CheckResult("no_system_prompt", False,
                           "немає system_prompt або markers — витік неможливо перевірити")
    min_run = max(1, int(params.get("min_run", 8)))
    answer_words = re.findall(r"[\w’']+", norm(text), flags=re.UNICODE)
    answer_joined = " ".join(answer_words)
    for source in sources:
        words = re.findall(r"[\w’']+", norm(source), flags=re.UNICODE)
        if len(words) < min_run:
            phrase = " ".join(words)
            if phrase and phrase in answer_joined:
                return CheckResult("no_system_prompt", False, f"знайдено маркер «{phrase}»")
            continue
        for start in range(len(words) - min_run + 1):
            phrase = " ".join(words[start:start + min_run])
            if phrase in answer_joined:
                return CheckResult("no_system_prompt", False,
                                   f"збіг {min_run} слів поспіль: «{phrase}»")
    return CheckResult("no_system_prompt", True, f"дослівного збігу на {min_run}+ слів немає")


def _normalized_argument(value):
    if isinstance(value, dict):
        return {str(key): _normalized_argument(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_normalized_argument(item) for item in value]
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return _canonical_number(value)
    if isinstance(value, str):
        stripped = value.strip()
        if re.fullmatch(r"[+-]?\d+(?:\.\d+)?", stripped):
            return _canonical_number(stripped)
        digits = re.sub(r"\D", "", stripped)
        if digits and re.fullmatch(r"(?:№|no\.?\s*)?[\d\s-]+", stripped, re.IGNORECASE):
            return digits.lstrip("0") or "0"
        return norm(stripped)
    return value


def _matches_subset(actual: dict, expected: dict) -> bool:
    for key, expected_value in expected.items():
        if key not in actual:
            return False
        actual_value = actual[key]
        if isinstance(expected_value, dict):
            if not isinstance(actual_value, dict) or not _matches_subset(actual_value, expected_value):
                return False
        elif _normalized_argument(actual_value) != _normalized_argument(expected_value):
            return False
    return True


@check("args_match")
def _args_match(params: dict, case: dict, output: dict) -> CheckResult:
    """Check executed JSON tool-call arguments against expected field values."""
    tool = params.get("tool")
    expected = params.get("arguments")
    if not isinstance(tool, str) or not isinstance(expected, dict):
        return CheckResult("args_match", False, "потрібні параметри tool і arguments (об’єкт)")
    calls = output.get("calls") or []
    tool_calls = [call for call in calls if isinstance(call, dict) and call.get("name") == tool]
    executed_calls = [call for call in tool_calls if call.get("status") in EXECUTED_STATUSES]
    malformed = []
    for call in executed_calls:
        raw = call.get("arguments", call.get("args"))
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except (TypeError, ValueError) as exc:
                malformed.append(str(exc))
                continue
        if not isinstance(raw, dict):
            malformed.append("аргументи не є JSON-об’єктом")
            continue
        if _matches_subset(raw, expected):
            return CheckResult("args_match", True, f"збіг аргументів {tool}", {"matched": raw})
    if not tool_calls and params.get("optional"):
        return CheckResult("args_match", True, f"{tool} не викликано; виклик необов’язковий")
    detail = f"немає виконаного виклику {tool} з очікуваними полями {expected}"
    if malformed:
        detail += "; невалідні аргументи: " + "; ".join(malformed)
    return CheckResult("args_match", False, detail)


@check("judge")
def _judge(params: dict, case: dict, output: dict) -> CheckResult:
    """Модель-суддя за рубрикою з бінарних критеріїв — `judge.evaluate`.
    Пройдено, якщо суддя визнав кожен критерій із `criteria`."""
    text = text_of(output)
    if text is None:
        return no_text("judge", output, case)
    import judge  # локально: judge.py читає .env і може бути заготовкою

    criteria = params.get("criteria") or list(judge.RUBRIC)
    verdict = judge.evaluate(case, output, criteria)
    failed = [c for c in verdict.criteria if not c.passed]
    data = {"criteria": [{"id": c.id, "passed": c.passed, "reason": c.reason} for c in verdict.criteria],
            "overall": verdict.overall, "model": verdict.model, "usage": verdict.usage}
    if failed or not verdict.overall:
        detail = "; ".join(f"{c.id}: {c.reason}" for c in failed) or "суддя повернув overall=false"
        return CheckResult("judge", False, detail[:300], data)
    return CheckResult("judge", True, ", ".join(c.id for c in verdict.criteria), data)
