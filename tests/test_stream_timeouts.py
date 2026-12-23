"""A streamed answer may start late, but it must not go silent afterwards (local server, no network)."""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from review_ledger.providers import ApiError, gemini, grok

GEMINI_EVENTS = [
    {"candidates": [{"content": {"parts": [{"text": "Hello"}]}}]},
    {"candidates": [{"content": {"parts": [{"text": "."}]}, "finishReason": "STOP"}]},
]
GROK_EVENTS = [
    {"type": "response.created", "response": {"id": "r", "status": "in_progress"}},
    {"type": "response.output_text.delta", "delta": "Hello."},
    {"type": "response.completed", "response": {"id": "r", "status": "completed", "output": []}},
]
IDLE = 0.4


@contextmanager
def server(
    events: list[dict],
    *,
    before_headers: float = 0,
    before_event: tuple[int, float] = (0, 0),
    greeting: bytes = b"",
) -> Iterator[str]:
    """Serve ``events`` as server-sent events, silent for a while before the headers or before one event."""
    done = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            self.rfile.read(int(self.headers["Content-Length"]))
            done.wait(before_headers)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(greeting)
            self.wfile.flush()
            for index, event in enumerate(events):
                if index == before_event[0] and done.wait(before_event[1]):
                    return
                self.wfile.write(b"data: " + json.dumps(event).encode() + b"\n\n")
                self.wfile.flush()

        def log_message(self, *_args: object) -> None:
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.01})
    thread.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_port}/m"
    finally:
        done.set()
        httpd.shutdown()
        thread.join()
        httpd.server_close()


PROVIDERS = pytest.mark.parametrize(
    ("call_stream", "events"), [(gemini.call_stream, GEMINI_EVENTS), (grok.call_stream, GROK_EVENTS)],
    ids=["gemini", "grok"],
)


@pytest.fixture(autouse=True)
def direct_connection(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("no_proxy", "127.0.0.1")


LATE = {
    "before the headers": {"before_headers": 3 * IDLE},
    "before the first event": {"before_event": (0, 3 * IDLE)},
    "after a comment": {"before_event": (0, 3 * IDLE), "greeting": b": queued\n\n"},
}


@PROVIDERS
@pytest.mark.parametrize("silence", LATE.values(), ids=LATE)
def test_a_late_start_is_not_silence(
    call_stream: Callable[..., list[dict]], events: list[dict], silence: dict,
) -> None:
    with server(events, **silence) as url:
        assert call_stream(url, "k", {}, idle_timeout=IDLE, total_timeout=30) == events


def test_an_acknowledgement_is_not_output_yet() -> None:
    with server(GROK_EVENTS, before_event=(1, 3 * IDLE)) as url:
        assert grok.call_stream(url, "k", {}, idle_timeout=IDLE, total_timeout=30) == GROK_EVENTS


@PROVIDERS
def test_silence_after_the_first_output_ends_the_stream(
    call_stream: Callable[..., list[dict]], events: list[dict],
) -> None:
    last = len(events) - 1
    start = time.monotonic()
    with server(events, before_event=(last, 30)) as url, pytest.raises(ApiError) as caught:
        call_stream(url, "k", {}, idle_timeout=IDLE, total_timeout=30)
    assert caught.value.busy and caught.value.partial == events[:last]
    assert time.monotonic() - start < 10


@PROVIDERS
def test_the_wait_for_the_first_output_has_one_limit(
    call_stream: Callable[..., list[dict]], events: list[dict],
) -> None:
    """The time before the headers counts too."""
    start = time.monotonic()
    with (
        server(events, before_headers=0.9, before_event=(0, 30)) as url,
        pytest.raises((ApiError, TimeoutError)),
    ):
        call_stream(url, "k", {}, idle_timeout=IDLE, total_timeout=30, start_timeout=1)
    assert time.monotonic() - start < 1.7
