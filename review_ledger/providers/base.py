"""Provider interface, shared errors, and budget-aware retry helpers."""

from __future__ import annotations

import datetime as dt
import http.client
import math
import re
import time
import urllib.error
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from http.client import HTTPResponse
from typing import Any, Literal, Protocol, TypeVar

T = TypeVar("T")

RETRY_STATUS: frozenset[int] = frozenset({429, 500, 502, 503, 504})
# HTTP statuses that mean the service is busy. Status 0 (no HTTP answer) is busy only when
# the error says so: a timeout, a dropped connection or a used-up run budget, never a DNS,
# TLS or refused-connection failure, which a later run would hit again.
BUSY_STATUS: frozenset[int] = RETRY_STATUS
# A model that is unknown or rejects the request may still work on a fallback model.
FALLBACK_STATUS: frozenset[int] = RETRY_STATUS | {0, 400, 404}
MAX_LINE_BYTES: int = 8 * 1024 * 1024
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
        *,
        busy: bool | None = None,
    ) -> None:
        """Initialize an API error with HTTP status, message, and any partial chunks.

        ``busy`` overrides the status-based guess of whether a later run can succeed.
        """
        super().__init__(f"HTTP {status}: {message}")
        self.status = status
        self._busy = busy
        self.message = message
        self.retry_after = retry_after
        self.partial = partial
        self.response = response or []
        self.earlier: list[dict[str, Any]] = list(earlier) if earlier else []

    @property
    def busy(self) -> bool:
        """Whether the service was busy, so the same request may work on a later run."""
        return self.status in BUSY_STATUS if self._busy is None else self._busy


_BUSY_TRANSPORT_ERRORS: tuple[type[BaseException], ...] = (
    TimeoutError,
    ConnectionResetError,
    ConnectionAbortedError,
    BrokenPipeError,
    http.client.IncompleteRead,
    http.client.RemoteDisconnected,
)


def transport_busy(exc: BaseException) -> bool:
    """Tell a slow or dropped connection (busy) from a DNS, TLS or refused one (not busy)."""
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code in BUSY_STATUS
    if isinstance(exc, urllib.error.URLError) and isinstance(exc.reason, BaseException):
        exc = exc.reason
    return isinstance(exc, _BUSY_TRANSPORT_ERRORS)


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
    start_deadline: Callable[[], float | None] = lambda: None,
) -> Iterator[bytes]:
    """Read bounded blocks under an absolute deadline and a per-read idle timeout.

    While ``start_deadline`` returns a time, that time limits the wait instead of the idle timeout.
    """
    while True:
        now = time.monotonic()
        start = start_deadline()
        remaining = deadline - now if start is None else min(deadline, start) - now
        if remaining <= 0:
            raise TimeoutError("response read exceeded its deadline")
        # urllib returns an http.client.HTTPResponse backed by a SocketIO buffered reader.
        reader = getattr(response, "fp", None)
        socket = getattr(getattr(reader, "raw", None), "_sock", None)
        if socket is not None:
            socket.settimeout(min(idle_timeout, remaining) if start is None else remaining)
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
    start_deadline: Callable[[], float | None] = lambda: None,
) -> Iterator[bytes]:
    """Yield SSE lines while retaining partial events at response block boundaries."""
    if not hasattr(response, "read1"):
        for line in response:
            if len(line) > MAX_LINE_BYTES:
                raise ValueError(f"a stream line is longer than {MAX_LINE_BYTES} bytes")
            if time.monotonic() > deadline:
                raise TimeoutError("response read exceeded its deadline")
            yield line
        return
    pending = bytearray()
    for block in response_blocks(response, deadline, idle_timeout, start_deadline):
        start = 0
        while (end := block.find(b"\n", start)) >= 0:
            pending.extend(block[start:end + 1])
            yield bytes(pending)
            pending.clear()
            start = end + 1
        pending.extend(block[start:])
        if len(pending) > MAX_LINE_BYTES:
            raise ValueError(f"a stream line is longer than {MAX_LINE_BYTES} bytes")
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
            raise ApiError(0, "not sent: the run's time budget is used up", earlier=earlier, busy=True)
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
                raise ApiError(
                    0, "not sent: the run's time budget is used up", earlier=earlier, busy=True,
                ) from None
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
            error = ApiError(
                0, f"no answer: {type(exc).__name__}: {exc}", earlier=earlier,
                busy=transport_busy(exc),
            )
            if record_error is not None:
                record_error(error)
            raise error from None
    raise AssertionError("unreachable")


def has_probe_answer(text: str) -> bool:
    """Match 2**61 % 97 as a standalone integer in text or code output."""
    return re.search(r"(?<![\w.+-])44(?!\w|\.\d)", text) is not None
