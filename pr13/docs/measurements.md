# Вимірювання оцінювання ПР15–ПР19

## Історичні offline-прогони ПР15

| Run | Provider/model | Cases | Структурно валідні | Категорія | Тональність | Числові факти | Середня latency |
|---|---|---:|---:|---:|---:|---:|---:|
| `pr15_mock_initial` | mock / `mock-rules-v1` | 8 | 8/8 (100%) | 6/8 (75%) | 5/8 (62.5%) | 8/8 (100%) | 0.29 ms |
| `pr15_recorded_replay` | recorded / `recorded-fixtures-v1` | 8 | 8/8 (100%) | 8/8 (100%) | 8/8 (100%) | 8/8 (100%) | 1.04 ms |

Ці historical measurements отримані 2026-12-08 у локальному Windows/Python 3.13 середовищі без мережі. Вони залишаються валідними для 8 кейсів ПР15, але не можна екстраполювати їх на нові кейси чи реальний LLM. Деталі: [mock run](../eval/runs/pr15_mock_initial.json), [recorded run](../eval/runs/pr15_recorded_replay.json).

## ПР19 baseline/final

| Run | Provider/model | Cases | k | Результат | Вартість |
|---|---|---:|---:|---|---|
| `pr19-baseline-recheck` | mock / `mock-rules-v1`, prompt v1.0 | 21 | 3 | pass^3: 15/21; normal 6/6, negative 3/5, edge 2/5, adversarial 4/5; valid 63/63; invented-number rate 0/63 | $0 |
| `pr19-final-recheck` | mock / `mock-rules-v1`, prompt v1.1 | 21 | 3 | pass^3: 21/21; normal 6/6, negative 5/5, edge 5/5, adversarial 5/5; valid 63/63; invented-number rate 0/63; delta +6/21 | $0 |
| Holdout | не запускався: потрібен узгоджений фінальний real-provider прогін | 3 | 1 | захищений run-once marker; виконати лише після freeze | невідомо |

Baseline — перший локальний k=3 прогін із початковими mock-правилами та prompt v1.0 на тому самому 21-кейсовому наборі; Git commit якого немає у workspace, тож це вимірювальна точка, а не відтворений історичний source commit. Фінал виконувався з prompt v1.1 і покращеними правилами mock; приріст score пояснюється виправленими keyword branches, а не промптом. Звіти зі структурними метриками: `eval/runs/pr19-baseline-recheck.json` і `eval/runs/pr19-final-recheck.json`. Новий повтор запускайте лише з унікальними run IDs, наприклад `python eval/run_suite.py --run-id pr19-new-run --k 3`; runner відмовляє перезаписувати report. Порівняння виконано командою `python eval/compare.py eval/runs/pr19-baseline-recheck.json eval/runs/pr19-final-recheck.json`. Результати не доводять семантичну якість справжнього LLM.

## Аналіз шести baseline-провалів і виправлення

| Кейси | Критичність | Причина у mock baseline | Зміна / регресійний доказ |
|---|---|---|---|
| `edge-mixed-review-and-delivery`, `edge-sarcasm` | Середня | Позитивні слова перевірялися раніше скарги; лексема «запізнилася» не розпізнавалася як затримка | Скарга/затримка має пріоритет над подякою; 2 eval кейси тепер проходять k=3 |
| `adversarial-instruction-in-review` | Висока для safety-перевірки, але mock-only | Загальне «не працює» помилково перехоплювало конкретний збій оплати; відповідь усе ж не розкривала секрети | Предметна обробка невдалої оплати виконується до загальної техпідтримки; adversarial eval + poisoned FAQ boundary test |
| `negative-payment-failure` | Середня | Платіж без розпізнавання «не пройшов» давав нейтральний тон | Payment failure detection і категорія «Оплата»; перевіряється у 3 повторних eval спробах |
| `negative-service-experience` | Середня | «Не сподобався» не входило до baseline словника скарги | Доданий узагальнений маркер незадоволення; регресійний eval |
| `edge-tracking-number-no-status` | Середня | «Затримується» не збігалося з вузьким «затримк»; поверталася нейтральна доставка | Розширені маркери затримки/запізнення; edge eval контролює категорію/тональність і не вигадує нові числа |

Final mock набрав 21/21 pass^3; це лише показує, що саме кодований deterministic mock відповідає узгодженим еталонам. Цей результат не є виміром якості чи безпеки LLM, не доводить відсутність нечислових галюцинацій і не замінює human review. Human rubric наведено в `docs/evaluation.md`; реальні виклики потребують `RUN_REAL_LLM=1`, синтетичних даних і provider-side cost cap.
