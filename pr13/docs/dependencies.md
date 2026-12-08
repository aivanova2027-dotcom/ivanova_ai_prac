# Залежності, джерела та ліцензії

Прямі й транзитивні Python залежності зафіксовані версіями `==` у `requirements.txt`; засоби розробки перелічені в `requirements-dev.txt`. Перелік нижче описує upstream-проєкти та загальну ліцензійну класифікацію; перед публікацією/розповсюдженням звірте конкретну версію з метаданими PyPI і файлом LICENSE. Не є юридичною консультацією.

| Пакет | Призначення | Джерело | Ліцензія upstream |
|---|---|---|---|
| FastAPI | HTTP API | https://pypi.org/project/fastapi/ | MIT |
| annotated-doc | FastAPI documentation metadata | https://pypi.org/project/annotated-doc/ | MIT |
| opentelemetry-api | FastAPI telemetry API dependency | https://pypi.org/project/opentelemetry-api/ | Apache-2.0 |
| Starlette | ASGI framework | https://pypi.org/project/starlette/ | BSD-3-Clause |
| Uvicorn | ASGI server | https://pypi.org/project/uvicorn/ | BSD-3-Clause |
| Pydantic / pydantic-core | validation/schema | https://pypi.org/project/pydantic/ ; https://pypi.org/project/pydantic-core/ | MIT |
| pydantic-settings | settings | https://pypi.org/project/pydantic-settings/ | MIT |
| python-dotenv | .env parsing | https://pypi.org/project/python-dotenv/ | BSD-3-Clause |
| HTTPX / httpcore | HTTP client | https://pypi.org/project/httpx/ ; https://pypi.org/project/httpcore/ | BSD-3-Clause |
| anyio | async primitives | https://pypi.org/project/anyio/ | MIT |
| annotated-types | Pydantic metadata | https://pypi.org/project/annotated-types/ | MIT |
| certifi | CA bundle | https://pypi.org/project/certifi/ | MPL-2.0 |
| click | CLI utility | https://pypi.org/project/click/ | BSD-3-Clause |
| h11 | HTTP/1.1 | https://pypi.org/project/h11/ | MIT |
| idna | IDNA support | https://pypi.org/project/idna/ | BSD-3-Clause |
| typing-inspection | runtime type inspection | https://pypi.org/project/typing-inspection/ | MIT |
| typing-extensions | backported typing APIs | https://pypi.org/project/typing-extensions/ | PSF-2.0 |
| pytest==9.0.3 | dev/test runner | https://pypi.org/project/pytest/ | MIT |

## Vulnerability review

Run in a clean Python 3.12 environment after installing the pinned lock:

```powershell
python -m pip install -r requirements.txt -r requirements-dev.txt pip-audit
python -m pip_audit -r requirements.txt
python -m pip_audit -r requirements-dev.txt
```

Scan date: 2026-12-08; `pip-audit 2.10.1`; final scans of both `requirements.txt` and `requirements-dev.txt`: **no known vulnerabilities**. Initial scans found 14 advisories against Starlette 0.41.3 and 2 advisories against pytest 8.3.4; FastAPI/Starlette and pytest were upgraded to pinned releases and the complete test suite was rerun. A clean scan is time-specific and does not guarantee future safety. Git metadata was unavailable in this workspace, so scanning all historical commits for secrets was not possible; run a history-aware scanner (for example `gitleaks detect --source . --log-opts="--all"`) in the actual Git clone, then rotate any exposed credentials.
