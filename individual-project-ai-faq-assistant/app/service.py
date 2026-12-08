import asyncio
import hashlib
import logging
import random
import re
import time
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Protocol

from .config import settings
from .context import FAQ_SNIPPETS, build_context
from .errors import ProviderFailure
from .prompting import load_prompt
from .reliability import ReliabilityRuntime, cache_key, runtime
from .schemas import ClassificationOutput, ClassifyResponse, ProviderRequest, ProviderResult


logger = logging.getLogger(__name__)
_NUMBER_PATTERN = re.compile(r"\d+(?:[.,]\d+)?")
_CYRILLIC_PATTERN = re.compile(r"[А-Яа-яІіЇїЄєҐґ]")
_LATIN_PATTERN = re.compile(r"[A-Za-z]")
_TRANSIENT_FAILURES = {"provider_timeout", "provider_rate_limit", "provider_unavailable"}


class ClassificationProvider(Protocol):
    name: str
    model: str

    async def classify(self, request: ProviderRequest) -> ProviderResult: ...


class ClassificationService:
    def __init__(
        self,
        provider: ClassificationProvider,
        prompt_version: str,
        reliability: ReliabilityRuntime = runtime,
        before_provider_call: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        self.provider = provider
        self.prompt_version = prompt_version
        self.reliability = reliability
        self.before_provider_call = before_provider_call

    async def classify(
        self,
        text: str,
        request_id: str,
        owner: str = "anonymous",
        bypass_cache: bool = False,
    ) -> ClassifyResponse:
        prompt = load_prompt(self.prompt_version)
        key = cache_key(
            owner=owner,
            text=text,
            provider=self.provider.name,
            model=self.provider.model,
            prompt_version=self.prompt_version,
            schema_version=prompt.schema_version,
            context_fingerprint=hashlib.sha256(repr(FAQ_SNIPPETS).encode("utf-8")).hexdigest(),
            temperature=prompt.temperature,
            max_tokens=prompt.max_tokens,
        )
        if not bypass_cache:
            cached = self.reliability.cache.get(key)
            if cached is not None:
                logger.info(
                    "Classification cache hit",
                    extra={"event": "cache_hit", "request_id": request_id, "provider": self.provider.name},
                )
                return ClassifyResponse(**{**cached, "provider": "cache", "model": self.provider.model})

        deadline = time.monotonic() + settings.llm_request_timeout_seconds
        retry_feedback: str | None = None
        last_validation_error = "output did not pass validation"
        for validation_attempt in range(2):
            context = build_context(text, retry_feedback)
            logger.info(
                "Classification context",
                extra={
                    "event": "classification_context",
                    "request_id": request_id,
                    "attempt": validation_attempt + 1,
                    "faq_count": context.faq_count,
                    "estimated_tokens": context.estimated_tokens,
                    "user_text_truncated": context.user_text_truncated,
                },
            )
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ProviderFailure("request_timeout", "The request deadline was exceeded", True)
            provider_request = ProviderRequest(
                text=text,
                prompt_version=self.prompt_version,
                request_id=request_id,
                timeout_seconds=remaining,
                context_message=context.message,
                faq_count=context.faq_count,
                estimated_context_tokens=context.estimated_tokens,
                retry_feedback=retry_feedback,
            )
            try:
                result = await self._call_with_retries(provider_request, deadline)
                self._validate_content(result, text)
            except ProviderFailure as exc:
                if exc.kind != "invalid_output":
                    raise
                last_validation_error = exc.message
            except ValueError as exc:
                last_validation_error = str(exc)
            else:
                response = ClassifyResponse(
                    **result.model_dump(),
                    provider=self.provider.name,
                    model=self.provider.model,
                )
                if not bypass_cache:
                    self.reliability.cache.put(key, response.model_dump())
                return response
            if validation_attempt == 0:
                retry_feedback = last_validation_error[:240]

        raise ProviderFailure("invalid_output", "The model output failed validation after one retry", False)

    async def _call_with_retries(self, request: ProviderRequest, deadline: float) -> ProviderResult:
        networked = bool(getattr(self.provider, "networked", False))
        for attempt in range(settings.retry_max_attempts):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ProviderFailure("request_timeout", "The request deadline was exceeded", True)
            deadline_limited = remaining <= settings.llm_timeout_seconds
            timeout = min(settings.llm_timeout_seconds, remaining)
            request = request.model_copy(update={"timeout_seconds": timeout})
            try:
                await asyncio.wait_for(self.reliability.semaphore.acquire(), timeout=remaining)
            except asyncio.TimeoutError as exc:
                raise ProviderFailure("request_timeout", "The request deadline was exceeded", True) from exc
            try:
                if networked:
                    self.reliability.breaker.allow_request()
                    if self.before_provider_call is not None:
                        await self.before_provider_call()
                result = await asyncio.wait_for(self.provider.classify(request), timeout=timeout)
                if networked:
                    self.reliability.breaker.record_success()
                return result
            except asyncio.TimeoutError as exc:
                kind = "request_timeout" if deadline_limited else "provider_timeout"
                message = "The request deadline was exceeded" if deadline_limited else "The model provider timed out"
                failure = ProviderFailure(kind, message, True)
                if networked:
                    self.reliability.breaker.record_failure()
            except ProviderFailure as exc:
                failure = exc
                if networked and exc.kind in _TRANSIENT_FAILURES:
                    self.reliability.breaker.record_failure()
                elif networked:
                    self.reliability.breaker.release_probe()
            finally:
                self.reliability.semaphore.release()

            if failure.kind not in _TRANSIENT_FAILURES or attempt + 1 >= settings.retry_max_attempts:
                raise failure
            delay = self._retry_delay(failure, attempt)
            remaining = deadline - time.monotonic()
            if delay >= remaining:
                raise failure
            logger.warning(
                "Retrying transient provider failure",
                extra={
                    "event": "provider_retry",
                    "request_id": request.request_id,
                    "provider": self.provider.name,
                    "kind": failure.kind,
                    "attempt": attempt + 1,
                    "retry_delay_ms": int(delay * 1000),
                },
            )
            await asyncio.sleep(delay)
        raise ProviderFailure("provider_unavailable", "The model provider is unavailable", True)

    @staticmethod
    def _retry_delay(failure: ProviderFailure, attempt: int) -> float:
        base = settings.retry_base_delay_seconds * (2**attempt)
        jitter = random.uniform(0, base * 0.2) if base else 0.0
        backoff = min(settings.retry_max_delay_seconds, base + jitter)
        if not failure.retry_after:
            return backoff
        try:
            return max(backoff, float(failure.retry_after))
        except ValueError:
            try:
                retry_at = parsedate_to_datetime(failure.retry_after)
                if retry_at.tzinfo is None:
                    retry_at = retry_at.replace(tzinfo=timezone.utc)
                return max(backoff, (retry_at - datetime.now(timezone.utc)).total_seconds())
            except (TypeError, ValueError, OverflowError):
                return backoff

    @staticmethod
    def _validate_content(result: ProviderResult, source_text: str) -> None:
        validated = ClassificationOutput.model_validate(result.model_dump())
        ClassificationService._validate_domain(validated)
        cyrillic_count = len(_CYRILLIC_PATTERN.findall(validated.draft_reply))
        latin_count = len(_LATIN_PATTERN.findall(validated.draft_reply))
        if cyrillic_count < 3 or cyrillic_count < latin_count:
            raise ValueError("draft_reply must be written in Ukrainian")
        source_numbers = set(_NUMBER_PATTERN.findall(source_text))
        reply_numbers = set(_NUMBER_PATTERN.findall(validated.draft_reply))
        if not reply_numbers.issubset(source_numbers):
            raise ValueError("draft_reply contains numeric facts absent from the request")

    @staticmethod
    def _validate_domain(result: ClassificationOutput) -> None:
        if result.insufficient_data and result.category != "Інше":
            raise ValueError("insufficient_data requires category 'Інше'")
