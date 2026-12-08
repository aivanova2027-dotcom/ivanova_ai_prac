import hashlib
import json
import re
from pathlib import Path
from typing import Literal

from .errors import ProviderFailure
from .schemas import ProviderRequest, ProviderResult, RecordedResult
from .service import ClassificationProvider, ClassificationService

RecordedMode = Literal["replay", "record", "passthrough"]
_SENSITIVE_PATTERN = re.compile(
    r"(?i)([\w.+-]+@[\w.-]+\.[a-z]{2,}|(?:\+?\d[\d ()-]{7,}\d)|\b\d{6,}\b|"
    r"\b(?:sk-[a-z0-9_-]{16,}|AIza[a-z0-9_-]{20,}|Bearer\s+[a-z0-9._-]{16,})\b)"
)


class RecordedProvider:
    def __init__(
        self,
        mode: RecordedMode,
        records_dir: Path,
        delegate: ClassificationProvider | None = None,
    ) -> None:
        self.mode = mode
        self.records_dir = records_dir
        self.delegate = delegate
        self.name = "recorded"
        self.model = getattr(delegate, "model", "recorded-fixtures-v1")
        self.networked = mode != "replay" and bool(getattr(delegate, "networked", False))

    async def classify(self, request: ProviderRequest) -> ProviderResult:
        if self.mode == "replay":
            return self._replay(request)
        if self.mode == "record" and _SENSITIVE_PATTERN.search(request.text):
            raise ProviderFailure("invalid_output", "Request may contain personal data and was not recorded", False)
        if self.delegate is None:
            raise ProviderFailure("provider_unavailable", "Recorded provider requires an underlying provider", False)
        result = await self.delegate.classify(request)
        if self.mode == "record":
            self._record(request, result)
        return result

    def _record_path(self, request: ProviderRequest) -> Path:
        identity = f"{request.prompt_version}\n{request.text.strip().casefold()}"
        digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()
        return self.records_dir / f"{digest}.json"

    def _replay(self, request: ProviderRequest) -> ProviderResult:
        path = self._record_path(request)
        try:
            recorded = RecordedResult.model_validate_json(path.read_text(encoding="utf-8"))
            if recorded.prompt_version != request.prompt_version:
                raise ValueError("Recorded prompt version does not match request")
            return recorded.result
        except FileNotFoundError as exc:
            raise ProviderFailure("provider_unavailable", "No recorded response matches this request", False) from exc
        except (OSError, ValueError) as exc:
            raise ProviderFailure("invalid_output", "Recorded response is invalid", False) from exc

    def _record(self, request: ProviderRequest, result: ProviderResult) -> None:
        try:
            ClassificationService._validate_content(result, request.text)
        except ValueError as exc:
            raise ProviderFailure("invalid_output", "Invalid provider output was not recorded", False) from exc
        serialized = RecordedResult(prompt_version=request.prompt_version, result=result).model_dump_json()
        if _SENSITIVE_PATTERN.search(request.text) or _SENSITIVE_PATTERN.search(serialized):
            raise ProviderFailure("invalid_output", "Request or response may contain personal data and was not recorded", False)
        self.records_dir.mkdir(parents=True, exist_ok=True)
        path = self._record_path(request)
        temporary = path.with_suffix(".json.tmp")
        temporary.write_text(serialized, encoding="utf-8")
        temporary.replace(path)
