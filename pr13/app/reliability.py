import asyncio
import hashlib
import logging
import json
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Literal

from .config import settings
from .errors import ProviderFailure

CircuitState = Literal["closed", "open", "half_open"]


class CircuitBreaker:
    def __init__(self, failure_threshold: int, recovery_seconds: float) -> None:
        self.failure_threshold = failure_threshold
        self.recovery_seconds = recovery_seconds
        self.state: CircuitState = "closed"
        self.failures = 0
        self.opened_at = 0.0
        self.probe_in_progress = False

    def allow_request(self) -> None:
        now = time.monotonic()
        if self.state == "open":
            if now - self.opened_at < self.recovery_seconds:
                retry_after = max(1, int(self.recovery_seconds - (now - self.opened_at)))
                raise ProviderFailure("circuit_open", "The model provider circuit is open", True, str(retry_after))
            self.state = "half_open"
            logging.getLogger(__name__).warning(
                "Provider circuit probe started",
                extra={"event": "provider_circuit_half_open", "breaker_state": "half_open"},
            )
        if self.state == "half_open":
            if self.probe_in_progress:
                raise ProviderFailure("circuit_open", "The model provider is being checked", True, "1")
            self.probe_in_progress = True

    def record_success(self) -> None:
        was_half_open = self.state == "half_open"
        self.state = "closed"
        self.failures = 0
        self.probe_in_progress = False
        if was_half_open:
            logging.getLogger(__name__).info(
                "Provider circuit recovered",
                extra={"event": "provider_circuit_recovered", "breaker_state": "closed"},
            )

    def release_probe(self) -> None:
        self.probe_in_progress = False

    def record_failure(self) -> None:
        was_open = self.state == "open"
        self.probe_in_progress = False
        self.failures += 1
        if self.state == "half_open" or self.failures >= self.failure_threshold:
            self.state = "open"
            self.opened_at = time.monotonic()
            if not was_open:
                logging.getLogger(__name__).warning(
                    "Provider circuit opened",
                    extra={"event": "provider_circuit_open", "breaker_state": "open"},
                )

    def reset(self) -> None:
        self.state = "closed"
        self.failures = 0
        self.opened_at = 0.0
        self.probe_in_progress = False


@dataclass(frozen=True)
class CacheEntry:
    value: dict
    expires_at: float


class TTLCache:
    def __init__(self, ttl_seconds: float, max_entries: int) -> None:
        self.ttl_seconds = ttl_seconds
        self.max_entries = max_entries
        self._entries: OrderedDict[str, CacheEntry] = OrderedDict()

    def get(self, key: str) -> dict | None:
        entry = self._entries.get(key)
        if entry is None:
            return None
        if entry.expires_at <= time.monotonic():
            del self._entries[key]
            return None
        self._entries.move_to_end(key)
        return entry.value.copy()

    def put(self, key: str, value: dict) -> None:
        if self.ttl_seconds <= 0 or self.max_entries <= 0:
            return
        self._entries[key] = CacheEntry(value.copy(), time.monotonic() + self.ttl_seconds)
        self._entries.move_to_end(key)
        while len(self._entries) > self.max_entries:
            self._entries.popitem(last=False)

    def clear(self) -> None:
        self._entries.clear()


def cache_key(
    *,
    owner: str,
    text: str,
    provider: str,
    model: str,
    prompt_version: str,
    schema_version: str,
    context_fingerprint: str,
    temperature: float,
    max_tokens: int,
) -> str:
    identity = {
        "owner": hashlib.sha256(owner.encode("utf-8")).hexdigest(),
        "text": hashlib.sha256(text.encode("utf-8")).hexdigest(),
        "provider": provider,
        "model": model,
        "prompt_version": prompt_version,
        "schema_version": schema_version,
        "context_fingerprint": context_fingerprint,
        "temperature": temperature,
        "max_tokens": max_tokens,
    }
    canonical = json.dumps(identity, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class ReliabilityRuntime:
    def __init__(self) -> None:
        self.breaker = CircuitBreaker(settings.circuit_failure_threshold, settings.circuit_recovery_seconds)
        self.semaphore = asyncio.Semaphore(settings.max_concurrent_provider_calls)
        self.cache = TTLCache(settings.cache_ttl_seconds, settings.cache_max_entries)

    def reset(self) -> None:
        self.breaker.reset()
        self.cache.clear()


runtime = ReliabilityRuntime()
