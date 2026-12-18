"""When a failed send counts as a busy service, and which failures stop only one brief."""

from __future__ import annotations

import http.client
import json
import socket
import ssl
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

from review_ledger import brief
from review_ledger.providers import base
from review_ledger.providers.base import ApiError

from .test_brief import _FakeOkProvider


class TransportBusyTests(unittest.TestCase):
    def test_slow_or_dropped_connections_are_busy(self) -> None:
        for exc in (
            TimeoutError("timed out"),
            ConnectionResetError(104, "reset"),
            http.client.IncompleteRead(b"", 5),
            http.client.RemoteDisconnected("closed"),
            urllib.error.URLError(TimeoutError("timed out")),
        ):
            with self.subTest(exc=type(exc).__name__):
                self.assertTrue(base.transport_busy(exc))

    def test_network_and_setup_failures_are_not_busy(self) -> None:
        for exc in (
            urllib.error.URLError(socket.gaierror(-2, "Name or service not known")),
            urllib.error.URLError(ConnectionRefusedError(111, "refused")),
            urllib.error.URLError(ssl.SSLCertVerificationError("certificate verify failed")),
            urllib.error.URLError("unknown url type"),
            OSError("no route"),
            ValueError("bad JSON"),
        ):
            with self.subTest(exc=repr(exc)):
                self.assertFalse(base.transport_busy(exc))

    def test_retry_helper_marks_the_error(self) -> None:
        dns = urllib.error.URLError(socket.gaierror(-2, "Name or service not known"))
        with self.assertRaises(ApiError) as cm:
            base.call_with_retry(mock.Mock(side_effect=dns), [])
        self.assertEqual(cm.exception.status, 0)
        self.assertFalse(cm.exception.busy)
        with self.assertRaises(ApiError) as cm:
            base.call_with_retry(mock.Mock(side_effect=TimeoutError("timed out")), [])
        self.assertTrue(cm.exception.busy)
        with self.assertRaises(ApiError) as cm:
            base.call_with_retry(mock.Mock(), [], deadline=0.0)
        self.assertTrue(cm.exception.busy)

    def test_busy_follows_the_status_unless_set(self) -> None:
        self.assertTrue(ApiError(503, "x").busy)
        self.assertFalse(ApiError(0, "x").busy)
        self.assertFalse(ApiError(400, "x").busy)
        self.assertTrue(ApiError(0, "x", busy=True).busy)


class StreamLineTests(unittest.TestCase):
    def test_a_line_without_end_is_refused(self) -> None:
        class Resp:
            def __init__(self) -> None:
                self.blocks = [b"x" * 1024] * 4

            def read1(self, _n: int) -> bytes:
                return self.blocks.pop() if self.blocks else b""

        with (
            mock.patch.object(base, "MAX_LINE_BYTES", 2048),
            mock.patch.object(base, "response_blocks", lambda r, *_: iter(r.blocks)),
            self.assertRaisesRegex(ValueError, "longer than 2048 bytes"),
        ):
            list(base.response_lines(Resp(), float("inf"), 60.0))  # type: ignore[arg-type]

    def test_iterated_lines_are_capped_too(self) -> None:
        with (
            mock.patch.object(base, "MAX_LINE_BYTES", 10),
            self.assertRaisesRegex(ValueError, "longer than 10 bytes"),
        ):
            list(base.response_lines(iter([b"ok\n", b"y" * 11]), float("inf"), 60.0))  # type: ignore[arg-type]


class QueueReliabilityTests(unittest.TestCase):
    def _root(self, td: str, names: tuple[str, ...]) -> Path:
        root = Path(td)
        briefs = root / "reviews/queue/briefs"
        briefs.mkdir(parents=True)
        for name in names:
            (briefs / f"{name}.md").write_text(f"---\nmodel: m1\n---\n{name}\n", encoding="utf-8")
        return root

    def test_dns_failure_on_every_model_is_failed_not_busy(self) -> None:
        dns = ApiError(0, "no answer: URLError: Name or service not known", busy=False)

        def send(*_args):
            raise dns

        with tempfile.TemporaryDirectory() as td:
            root = self._root(td, ("B1",))
            rc = brief.run_queue(
                root=root, provider=_FakeOkProvider(on_send=send), environ={"FAKE_KEY": "k"},
            )
            self.assertEqual(rc, 1)
            failed = json.loads((root / "reviews/queue/answers/B1.failed.json").read_text("utf-8"))
            self.assertFalse(failed["service_busy"])

    def test_one_busy_and_one_failed_model_is_failed(self) -> None:
        def send(model, *_args):
            if model == "m1":
                raise ApiError(503, "busy")
            raise ApiError(0, "no answer: ConnectionRefusedError", busy=False)

        with tempfile.TemporaryDirectory() as td:
            root = self._root(td, ())
            (root / "reviews/queue/briefs/B1.md").write_text(
                "---\nmodel: m1\nfallback:\n  - m2\n---\nHi\n", encoding="utf-8",
            )
            provider = _FakeOkProvider(on_send=send)
            rc = brief.run_queue(root=root, provider=provider, environ={"FAKE_KEY": "k"})
            self.assertEqual((rc, provider.send_calls), (1, ["m1", "m2"]))

    def test_an_os_error_on_one_brief_does_not_stop_the_queue(self) -> None:
        def send(model, meta, prompt, *_args):
            if "B1" in prompt:
                raise PermissionError(13, "Permission denied", "answers/B1.md")
            return _FakeOkProvider().send(model, meta, prompt, [], "k", default_system="", log=[])

        with tempfile.TemporaryDirectory() as td:
            root = self._root(td, ("B1", "B2"))
            provider = _FakeOkProvider(on_send=send)
            rc = brief.run_queue(root=root, provider=provider, environ={"FAKE_KEY": "k"})
            self.assertEqual(rc, 2)
            self.assertEqual(len(provider.send_calls), 2)
            self.assertTrue((root / "reviews/queue/answers/B2.md").is_file())


if __name__ == "__main__":
    unittest.main()
