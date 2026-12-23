"""A streamed answer may start late, but it must not go silent afterwards (local server, no network)."""

from __future__ import annotations

import json
import threading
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
    {"type": "response.completed", "response": {"id": "r", "status": "completed", "output": []}},
]
IDLE = 0.4


@contextmanager
def server(
    events: list[dict], *, before_headers: float = 0, before_first: float = 0, before_second: float = 0,
) -> Iterator[str]:
    """Serve ``events`` as server-sent events, with silence at the given places."""
    done = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            self.rfile.read(int(self.headers["Content-Length"]))
            done.wait(before_headers)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.flush()
            for event, silence in zip(events, (before_first, before_second), strict=True):
                if done.wait(silence):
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


@PROVIDERS
@pytest.mark.parametrize("place", ["before_headers", "before_first"])
def test_a_late_start_is_not_silence(
    call_stream: Callable[..., list[dict]], events: list[dict], place: str,
) -> None:
    with server(events, **{place: 3 * IDLE}) as url:
        assert call_stream(url, "k", {}, idle_timeout=IDLE, total_timeout=30) == events


@PROVIDERS
def test_silence_after_the_first_data_still_ends_the_stream(
    call_stream: Callable[..., list[dict]], events: list[dict],
) -> None:
    with server(events, before_second=30) as url, pytest.raises(ApiError) as caught:
        call_stream(url, "k", {}, idle_timeout=IDLE, total_timeout=30)
    assert caught.value.busy and caught.value.partial == events[:1]


@PROVIDERS
def test_the_wait_for_the_first_data_is_limited_too(
    call_stream: Callable[..., list[dict]], events: list[dict],
) -> None:
    with server(events, before_first=30) as url, pytest.raises(ApiError) as caught:
        call_stream(url, "k", {}, idle_timeout=IDLE, total_timeout=30, start_timeout=IDLE)
    assert caught.value.busy and not caught.value.partial
