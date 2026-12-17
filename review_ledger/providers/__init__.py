"""Provider registry and protocol exports for review-ledger."""

from __future__ import annotations

from review_ledger.providers.base import (
    BUSY_STATUS,
    MAX_TRIES,
    MAX_WAIT,
    MIN_REQUEST_TIMEOUT,
    RETRY_STATUS,
    ApiError,
    BriefError,
    ProbeResult,
    Provider,
    ProviderResult,
    call_with_retry,
    clamp_timeout,
    remaining_seconds,
    utc_now,
)
from review_ledger.providers.gemini import GeminiProvider
from review_ledger.providers.grok import GrokProvider
from review_ledger.providers.openai_compat import OpenAIProvider

PROVIDERS: dict[str, type[Provider]] = {
    "gemini": GeminiProvider,
    "grok": GrokProvider,
    "openai": OpenAIProvider,
}


def get_provider(name: str = "gemini") -> Provider:
    """Return a provider instance for ``name`` or raise ``BriefError`` if unknown."""
    key = name.strip().lower()
    cls = PROVIDERS.get(key)
    if cls is None:
        supported = ", ".join(sorted(PROVIDERS))
        raise BriefError(f"unknown provider {name!r}; supported providers: {supported}")
    return cls()


__all__ = [
    "BUSY_STATUS",
    "MAX_TRIES",
    "MAX_WAIT",
    "MIN_REQUEST_TIMEOUT",
    "PROVIDERS",
    "RETRY_STATUS",
    "ApiError",
    "BriefError",
    "GeminiProvider",
    "GrokProvider",
    "OpenAIProvider",
    "ProbeResult",
    "Provider",
    "ProviderResult",
    "call_with_retry",
    "clamp_timeout",
    "get_provider",
    "remaining_seconds",
    "utc_now",
]
