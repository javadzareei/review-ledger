"""Provider interface, shared errors, and budget-aware retry helpers."""

from __future__ import annotations

import datetime as dt
import http.client
import math
import time
import urllib.error
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from http.client import HTTPResponse
from typing import Any, Literal, Protocol, TypeVar

T = TypeVar("T")

RETRY_STATUS: frozenset[int] = frozenset({429, 500, 502, 503, 504})
BUSY_STATUS: frozenset[int] = frozenset({429, 500, 502, 503, 504, 0})
MAX_TRIES: int = 3
MAX_WAIT: float = 90.0
MIN_REQUEST_TIMEOUT: float = 30.0


class BriefError(ValueError):
    """Raised when a brief file, front matter, attachment, or provider option is invalid."""


class ApiError(RuntimeError):
    """Raised when an LLM provider request fails or terminates mid-stream."""

    def __init__(
        self,
        status: int,
        message: str,
        retry_after: float | None = None,
        partial: list[dict[str, Any]] | None = None,
        earlier: list[dict[str, Any]] | None = None,
        response: list[dict[str, Any]] | None = None,
    ) -> None:
        """Initialize an API error with HTTP status, message, and any partial chunks."""
        super().__init__(f"HTTP {status}: {message}")
        self.status = status
        self.message = message
        self.retry_after = retry_after
        self.partial = partial
        self.response = response or []
        self.earlier: list[dict[str, Any]] = list(earlier) if earlier else []


@dataclass
class ProviderResult:
    """Normalized result returned by a provider after sending a brief."""

    chunks: list[dict[str, Any]]
    request_body: dict[str, Any]
    text: str
    summary: dict[str, Any]
    model_version: str | None = None
    response_id: str | None = None
    usage: dict[str, Any] = field(default_factory=dict)
    tools: list[str] = field(default_factory=list)
    generation_config: dict[str, Any] = field(default_factory=dict)
    thinking_config_dropped: bool = False
    block_reason: str | None = None
    completion: Literal["complete", "truncated", "refused", "failed"] | None = None


@dataclass
class ProbeResult:
    """Normalized result returned by a provider capability probe."""

    probed_at: str
    models_listed: list[dict[str, Any]]
    probes: list[dict[str, Any]]
    markdown_body: str
    table: str


class Provider(Protocol):
    """Minimal protocol that LLM transport adapters implement for review-ledger."""

    name: str
    api_key_env: str
    default_model_env: str
    terms_url: str

    def send(
        self,
        model: str,
        meta: dict[str, Any],
        prompt: str,
        attached: str,
        api_key: str,
        *,
        default_system: str,
        log: list[dict[str, Any]],
        deadline: float | None = None,
        sleep: Callable[[float], None] | None = None,
    ) -> ProviderResult:
        """Send a brief to ``model`` and return the raw chunks and rendered Markdown."""
        ...

    def probe(
        self,
        meta: dict[str, Any],
        api_key: str,
        *,
        log: list[dict[str, Any]],
        deadline: float | None = None,
        sleep: Callable[[float], None] | None = None,
    ) -> ProbeResult:
        """List accessible models and probe their basic capabilities."""
        ...


def utc_now() -> str:
    """Return the current UTC timestamp formatted as ISO-8601 (``YYYY-MM-DDTHH:MM:SSZ``)."""
    return dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def remaining_seconds(deadline: float | None) -> float | None:
    """Return seconds left before ``deadline``, or ``None`` when no deadline is set."""
    if deadline is None:
        return None
    return deadline - time.monotonic()


def clamp_timeout(
    desired: float,
    deadline: float | None,
    min_timeout: float = MIN_REQUEST_TIMEOUT,
) -> float | None:
    """Clamp ``desired`` to the remaining budget, or return ``None`` if too little time remains.

    When a deadline is active and fewer than ``min(desired, min_timeout)`` seconds remain
    (or time is already exhausted), ``None`` is returned so callers do not start a request
    that cannot plausibly finish.
    """
    rem = remaining_seconds(deadline)
    if rem is None:
        return desired
    if not math.isfinite(rem) or not math.isfinite(desired):
        return None
    floor = min(desired, min_timeout) if desired > 0 else 0.0
    if rem <= 0 or rem < floor:
        return None
    return min(desired, rem)


def response_blocks(
    response: HTTPResponse, deadline: float, idle_timeout: float,
) -> Iterator[bytes]:
    """Read bounded blocks under an absolute deadline and a per-read idle timeout."""
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("response read exceeded its deadline")
        # urllib returns an http.client.HTTPResponse backed by a SocketIO buffered reader.
        reader = getattr(response, "fp", None)
        socket = getattr(getattr(reader, "raw", None), "_sock", None)
        if socket is not None:
            socket.settimeout(min(idle_timeout, remaining))
        read = getattr(response, "read1", None)
        if read is None:
            block = response.read()
            if time.monotonic() > deadline:
                raise TimeoutError("response read exceeded its deadline")
            if block:
                yield block
            return
        block = read(65536)
        if time.monotonic() > deadline:
            raise TimeoutError("response read exceeded its deadline")
        if not block:
            return
        yield block


def response_lines(
    response: HTTPResponse, deadline: float, idle_timeout: float,
) -> Iterator[bytes]:
    """Yield SSE lines while retaining partial events at response block boundaries."""
    if not hasattr(response, "read1"):
        for line in response:
            if time.monotonic() > deadline:
                raise TimeoutError("response read exceeded its deadline")
            yield line
        return
    pending = bytearray()
    for block in response_blocks(response, deadline, idle_timeout):
        start = 0
        while (end := block.find(b"\n", start)) >= 0:
            pending.extend(block[start:end + 1])
            yield bytes(pending)
            pending.clear()
            start = end + 1
        pending.extend(block[start:])
    if pending:
        yield bytes(pending)


def call_with_retry(
    fn: Callable[[float], T],
    log: list[dict[str, Any]],
    *,
    sleep: Callable[[float], None] | None = None,
    deadline: float | None = None,
    timeout: float = 600.0,
    min_timeout: float = MIN_REQUEST_TIMEOUT,
) -> T:
    """Invoke ``fn(effective_timeout)`` with retries on 429 and 5xx errors.

    Timeouts and connection drops are not retried so the caller can move to the next
    fallback model. Before each attempt, ``timeout`` is clamped to the remaining run
    budget; if less than ``min_timeout`` remains, the request is not sent and an
    ``ApiError(0, ...)`` is raised while preserving any partial chunks from earlier tries.
    """
    sleep_fn = sleep or time.sleep
    earlier: list[dict[str, Any]] = []
    record_error = getattr(log, "record_error", None)
    for attempt in range(1, MAX_TRIES + 1):
        effective = clamp_timeout(timeout, deadline, min_timeout=min_timeout)
        if effective is None:
            log.append(
                {
                    "attempt": attempt,
                    "at": utc_now(),
                    "status": None,
                    "message": (
                        "not sent: the run's time budget is used up "
                        "(the brief goes again on the next run)"
                    ),
                    "seconds": 0,
                }
            )
            raise ApiError(0, "not sent: the run's time budget is used up", earlier=earlier)
        started = utc_now()
        t0 = time.monotonic()
        try:
            out = fn(effective)
            log.append(
                {
                    "attempt": attempt,
                    "at": started,
                    "status": 200,
                    "seconds": round(time.monotonic() - t0, 1),
                }
            )
            return out
        except ApiError as exc:
            if record_error is not None:
                record_error(exc)
            log.append(
                {
                    "attempt": attempt,
                    "at": started,
                    "status": exc.status,
                    "message": exc.message[:700],
                    "seconds": round(time.monotonic() - t0, 1),
                }
            )
            if exc.status not in RETRY_STATUS or attempt == MAX_TRIES:
                exc.earlier = [*earlier, *exc.earlier]
                raise
            if exc.partial:
                earlier.append({"attempt": attempt, "error": str(exc), "chunks": exc.partial})
            wait = min(MAX_WAIT, exc.retry_after if exc.retry_after is not None else 15.0 * attempt)
            rem = remaining_seconds(deadline)
            if rem is not None and (not math.isfinite(rem) or rem - wait < min(timeout, min_timeout)):
                log.append(
                    {
                        "attempt": attempt + 1,
                        "at": utc_now(),
                        "status": None,
                        "message": (
                            "not sent: the run's time budget is used up "
                            "(the brief goes again on the next run)"
                        ),
                        "seconds": 0,
                    }
                )
                raise ApiError(0, "not sent: the run's time budget is used up", earlier=earlier) from None
            sleep_fn(wait)
        except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException) as exc:
            log.append(
                {
                    "attempt": attempt,
                    "at": started,
                    "status": None,
                    "message": f"{type(exc).__name__}: {exc}"[:700],
                    "seconds": round(time.monotonic() - t0, 1),
                }
            )
            error = ApiError(0, f"no answer: {type(exc).__name__}: {exc}", earlier=earlier)
            if record_error is not None:
                record_error(error)
            raise error from None
    raise AssertionError("unreachable")
