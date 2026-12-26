"""Tests for review_ledger.brief and review_ledger.providers.gemini (no network access)."""

from __future__ import annotations

import http.client
import io
import json
import os
import subprocess
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from review_ledger import brief, triage
from review_ledger.providers import (
    PROVIDERS,
    ApiError,
    BriefError,
    GeminiProvider,
    ProbeResult,
    ProviderResult,
    base,
    gemini,
    get_provider,
)

BRIEF = """---
id: T1
model: gemini-3.8-flash
thinking: high
code_execution: true
attach:
  - data/a.txt
max_output_tokens: 1000
---
Compute something.
"""

RESPONSE = {
    "candidates": [
        {
            "content": {
                "parts": [
                    {"text": "thinking...", "thought": True},
                    {"text": "Here is the answer."},
                    {"executableCode": {"language": "PYTHON", "code": "print(2**61 % 97)"}},
                    {"codeExecutionResult": {"outcome": "OUTCOME_OK", "output": "44\n"}},
                    {"text": "So it is 44."},
                ]
            },
            "finishReason": "STOP",
        }
    ],
    "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 20, "totalTokenCount": 30},
    "modelVersion": "gemini-3.8-flash-001",
    "responseId": "abc",
}


class ParseTests(unittest.TestCase):
    """Front matter parser, block scalars, quoted values, and thinking configuration."""

    def test_parse(self) -> None:
        meta, prompt = brief.parse_brief(BRIEF)
        self.assertEqual(meta["model"], "gemini-3.8-flash")
        self.assertIs(meta["code_execution"], True)
        self.assertEqual(meta["attach"], ["data/a.txt"])
        self.assertEqual(meta["max_output_tokens"], 1000)
        self.assertEqual(prompt, "Compute something.")

    def test_bad_briefs(self) -> None:
        cases = [
            "no front matter",
            "---\nmodel: x\n",
            "---\nfoo: 1\n---\nx",
            "---\ncode_execution: yes\n---\nx",
            "---\n  - a\n---\nx",
            "---\nmode: answer\n---\n   \n",
            "---\nmode: other\n---\nx",
            "---\nattach: single-file.py\n---\nx",
            "---\nmax_output_tokens: -5\n---\nx",
        ]
        for text in cases:
            with self.subTest(text=text), self.assertRaises(BriefError):
                brief.parse_brief(text)

    def test_duplicate_front_matter_keys(self) -> None:
        cases = [
            ("model", "model: model-a\nnote: keep this\nmodel: model-b"),
            ("attach", "attach:\n  - src/a.py\nattach:\n  - src/b.py"),
            ("system", "system: |\n  First instruction\nsystem: >\n  Second instruction"),
            ("fallback", "fallback: []\nfallback:\n  - model-b"),
        ]
        for key, fields in cases:
            with self.subTest(key=key), self.assertRaisesRegex(
                BriefError, f"^duplicate front matter key {key!r}$"
            ):
                brief.parse_brief(f"---\n{fields}\n---\nReview the files.\n")

    def test_probe_needs_no_prompt(self) -> None:
        meta, prompt = brief.parse_brief("---\nmode: probe\n---\n")
        self.assertEqual((meta["mode"], prompt), ("probe", ""))

    def test_thinking(self) -> None:
        self.assertEqual(gemini.thinking_config("gemini-3.8-flash", "high"), {"thinkingLevel": "high"})
        self.assertEqual(gemini.thinking_config("gemini-2.5-flash", "high"), {"thinkingBudget": 24576})
        self.assertEqual(gemini.thinking_config("gemini-3.8-flash", "2048"), {"thinkingBudget": 2048})
        self.assertEqual(gemini.thinking_config("gemini-2.5-flash", "off"), {"thinkingBudget": 0})
        with self.assertRaisesRegex(BriefError, "use minimal"):
            gemini.thinking_config("gemini-3.8-flash", "off")
        with self.assertRaises(BriefError):
            gemini.thinking_config("gemini-3.8-flash", "extreme")

    def test_invalid_or_non_finite_temperature_raises_brief_error_and_exit_2(self) -> None:
        """Regression test: bad or non-finite temperature raises BriefError and returns exit 2."""
        for raw_temp in ("not_a_float", "nan", "inf", "-inf", "Infinity"):
            with self.subTest(temperature=raw_temp), self.assertRaises(BriefError):
                brief.parse_brief(f"---\ntemperature: {raw_temp}\n---\nHi\n")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "reviews/queue/briefs").mkdir(parents=True)
            (root / "reviews/queue/briefs/B1.md").write_text(
                "---\ntemperature: not_a_float\n---\nHi\n", encoding="utf-8"
            )
            rc = brief.run_queue(root=root, environ={"GEMINI_API_KEY": "k-test"})
            self.assertEqual(rc, 2)

    def test_empty_scalar_key_raises_brief_error(self) -> None:
        """Regression test: empty scalar keys (model:, system:, etc.) raise BriefError, not []."""
        for key in ("model", "system", "thinking", "temperature", "mode", "max_output_tokens"):
            with self.subTest(key=key), self.assertRaises(BriefError):
                brief.parse_brief(f"---\n{key}:\n---\nHi\n")
        # List keys may still be empty
        meta, _ = brief.parse_brief("---\nattach:\nfallback:\n---\nHi\n")
        self.assertEqual(meta["attach"], [])
        self.assertEqual(meta["fallback"], [])

    def test_front_matter_block_scalars_and_quoted_values(self) -> None:
        """Regression test: parser handles literal/folded block scalars and single/double quotes."""
        text = (
            "---\n"
            "id: 'REV: 1'\n"
            'model: "gemini-2.5-pro"\n'
            "note: 'don''t alter # hash'\n"
            "system: |\n"
            "  Line one.\n"
            "  Line two: keep colon.\n"
            "attach:\n"
            '  - "docs/file with space.md"\n'
            "  - 'src/app.py'\n"
            "---\n"
            "Review body.\n"
        )
        meta, prompt = brief.parse_brief(text)
        self.assertEqual(meta["id"], "REV: 1")
        self.assertEqual(meta["model"], "gemini-2.5-pro")
        self.assertEqual(meta["note"], "don't alter # hash")
        self.assertEqual(meta["system"], "Line one.\nLine two: keep colon.\n")
        self.assertEqual(meta["attach"], ["docs/file with space.md", "src/app.py"])
        self.assertEqual(prompt, "Review body.")

        # Strip chomping (|-) and folded (> and >-)
        folded_text = (
            "---\n"
            "system: >-\n"
            "  First sentence\n"
            "  continues here.\n"
            "\n"
            "  Second paragraph.\n"
            "note: |-\n"
            "  trimmed line\n"
            "---\n"
            "Body.\n"
        )
        meta2, _ = brief.parse_brief(folded_text)
        self.assertEqual(meta2["system"], "First sentence continues here.\nSecond paragraph.")
        self.assertEqual(meta2["note"], "trimmed line")

        # Double-quoted escape sequences
        escaped, _ = brief.parse_brief('---\nsystem: "Line 1\\nLine \\"2\\""\n---\nBody.\n')
        self.assertEqual(escaped["system"], 'Line 1\nLine "2"')

        # Malformed quotes and empty block scalars report BriefError clearly
        for bad in (
            '---\nsystem: "unterminated\n---\nBody.\n',
            "---\nsystem: 'unterminated\n---\nBody.\n",
            '---\nsystem: "ok" trailing\n---\nBody.\n',
            "---\nsystem: |\nmodel: x\n---\nBody.\n",
        ):
            with self.subTest(bad=bad), self.assertRaises(BriefError):
                brief.parse_brief(bad)


class QueueTests(unittest.TestCase):
    """Ported queue, transport, fallback, budget, probe, and provenance tests."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "repository"
        self.policy = Path(self.tmp.name) / "policy.json"
        self.policy.write_text('{"attachments":["data/a.txt"]}', encoding="utf-8")
        (self.root / "data").mkdir(parents=True)
        (self.root / "data" / "a.txt").write_text("line one\nline two\n", encoding="utf-8")
        (self.root / ".env").write_text("SECRET=1\n", encoding="utf-8")
        self.queue = self.root / "reviews" / "queue"
        (self.queue / "briefs").mkdir(parents=True)
        (self.queue / "briefs" / "T1.md").write_text(BRIEF, encoding="utf-8")
        self.sent: list[tuple[str, str, str, dict | None, float]] = []

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def fake_call(self, responses: list[object]):
        it = iter(responses)

        def call(method: str, url: str, key: str, body=None, timeout: float = 900.0):
            self.sent.append((method, url, key, body, timeout))
            resp = next(it)
            if isinstance(resp, Exception):
                raise resp
            return resp

        return call

    def run_main(self, responses: list[object], *extra: str, env: dict[str, str] | None = None) -> int:
        fake = self.fake_call(responses)

        def stream(url: str, key: str, body, idle_timeout: float = 0.0, total_timeout: float = 0.0):
            resp = fake("POST", url, key, body, total_timeout)
            return resp if isinstance(resp, list) else [resp]

        environ = {k: v for k, v in os.environ.items() if k != "GITHUB_ACTIONS"}
        environ["GEMINI_API_KEY"] = "k-test"
        if env:
            environ.update(env)
        real_run_queue = brief.run_queue

        def run_queue_no_sleep(*args: object, **kwargs: object) -> int:
            kwargs.setdefault("sleep", lambda _s: None)
            return real_run_queue(*args, **kwargs)  # type: ignore[arg-type]

        with (
            mock.patch.object(gemini, "call", fake),
            mock.patch.object(gemini, "call_stream", stream),
            mock.patch.object(brief, "run_queue", side_effect=run_queue_no_sleep),
            mock.patch.dict("os.environ", environ, clear=True),
        ):
            return brief.main(["run", "--root", str(self.root), "--policy", str(self.policy), *extra])

    def test_answer_recorded(self) -> None:
        self.assertEqual(self.run_main([RESPONSE]), 0)
        method, url, key, body, _timeout = self.sent[0]
        self.assertEqual((method, key), ("POST", "k-test"))
        self.assertTrue(url.endswith("/models/gemini-3.8-flash:generateContent"))
        assert body is not None
        text = body["contents"][0]["parts"][0]["text"]
        self.assertIn("=== FILE data/a.txt", text)
        self.assertIn("    2  line two", text)
        self.assertEqual(body["tools"], [{"codeExecution": {}}])
        self.assertEqual(body["generationConfig"]["thinkingConfig"], {"thinkingLevel": "high"})
        ans = (self.queue / "answers" / "T1.md").read_text(encoding="utf-8")
        self.assertIn("Here is the answer.", ans)
        self.assertIn("print(2**61 % 97)", ans)
        self.assertNotIn("thinking...", ans)
        self.assertIn('model_version: "gemini-3.8-flash-001"', ans)
        raw = (self.queue / "answers" / "T1.response.json").read_text(encoding="utf-8")
        self.assertEqual(json.loads(raw), [RESPONSE])
        self.assertIn(brief.sha256_bytes(raw.encode()), ans)
        self.assertNotIn("k-test", ans + raw)
        # Answered briefs are not sent again
        self.sent.clear()
        self.assertEqual(self.run_main([]), 0)
        self.assertEqual(self.sent, [])

    def test_queue_records_and_reuses_answer_without_fcntl(self) -> None:
        with mock.patch.object(brief, "fcntl", None):
            self.assertEqual(self.run_main([RESPONSE]), 0)
            self.assertEqual(len(self.sent), 1)
            answer = self.queue / "answers" / "T1.md"
            self.assertIn("Here is the answer.", answer.read_text(encoding="utf-8"))
            self.sent.clear()
            self.assertEqual(self.run_main([]), 0)
            self.assertEqual(self.sent, [])

    def test_streamed_brief(self) -> None:
        streamed = BRIEF.replace("thinking: high\n", "thinking: high\nstream: true\n")
        (self.queue / "briefs" / "T1.md").write_text(streamed, encoding="utf-8")
        self.assertEqual(self.run_main([[RESPONSE, {"usageMetadata": {"totalTokenCount": 31}}]]), 0)
        url, body = self.sent[0][1], self.sent[0][3]
        assert body is not None
        self.assertTrue(url.endswith(":streamGenerateContent"))
        self.assertEqual(
            body["generationConfig"]["thinkingConfig"],
            {"thinkingLevel": "high", "includeThoughts": True},
        )
        ans = (self.queue / "answers" / "T1.md").read_text(encoding="utf-8")
        self.assertIn('transport: "streamed"', ans)
        self.assertIn("chunks: 2", ans)

    def test_retry_then_fail_records_attempts(self) -> None:
        err = ApiError(429, "quota", retry_after=1.0)
        self.assertEqual(self.run_main([err] * base.MAX_TRIES), brief.BUSY)
        failed = json.loads((self.queue / "answers" / "T1.failed.json").read_text(encoding="utf-8"))
        self.assertEqual(len([a for a in failed["attempts"] if "attempt" in a]), base.MAX_TRIES)
        self.assertFalse((self.queue / "answers" / "T1.md").exists())
        # Next run tries again and clears stale failure record
        self.assertEqual(self.run_main([err, RESPONSE]), 0)
        self.assertTrue((self.queue / "answers" / "T1.md").exists())
        self.assertFalse((self.queue / "answers" / "T1.failed.json").exists())

    def test_overload_on_every_model_is_busy_not_failed(self) -> None:
        text = BRIEF.replace(
            "max_output_tokens: 1000\n",
            "max_output_tokens: 1000\nfallback:\n  - gemini-2.5-flash\n",
        )
        (self.queue / "briefs" / "T1.md").write_text(text, encoding="utf-8")
        overload = ApiError(503, "high demand")
        self.assertEqual(
            self.run_main([overload] * base.MAX_TRIES + [TimeoutError("timed out")]),
            brief.BUSY,
        )
        failed = json.loads((self.queue / "answers" / "T1.failed.json").read_text(encoding="utf-8"))
        self.assertTrue(failed["service_busy"])
        # HTTP 429 is retryable and classified as busy.
        quota = ApiError(429, "quota", retry_after=1.0)
        self.assertEqual(self.run_main([quota] * base.MAX_TRIES + [overload] * base.MAX_TRIES), brief.BUSY)
        failed_after = json.loads((self.queue / "answers" / "T1.failed.json").read_text(encoding="utf-8"))
        self.assertTrue(failed_after["service_busy"])

    def test_thinking_refused_is_dropped_once(self) -> None:
        err = ApiError(400, "thinking level is not supported for this model")
        self.assertEqual(self.run_main([err, RESPONSE]), 0)
        assert self.sent[1][3] is not None
        self.assertNotIn("thinkingConfig", self.sent[1][3]["generationConfig"])
        ans = (self.queue / "answers" / "T1.md").read_text(encoding="utf-8")
        self.assertIn("thinking_config_dropped: true", ans)

    def test_fallback_after_overload(self) -> None:
        text = BRIEF.replace(
            "max_output_tokens: 1000\n",
            "max_output_tokens: 1000\nfallback:\n  - gemini-2.5-flash\n",
        )
        (self.queue / "briefs" / "T1.md").write_text(text, encoding="utf-8")
        overload = ApiError(503, "high demand")
        self.assertEqual(self.run_main([overload] * base.MAX_TRIES + [RESPONSE]), 0)
        last = self.sent[-1]
        assert last[3] is not None
        self.assertTrue(last[1].endswith("/models/gemini-2.5-flash:generateContent"))
        self.assertEqual(last[3]["generationConfig"]["thinkingConfig"], {"thinkingBudget": 24576})
        ans = (self.queue / "answers" / "T1.md").read_text(encoding="utf-8")
        self.assertIn('model_requested: "gemini-2.5-flash"', ans)
        self.assertIn("fallback_used: true", ans)

    def test_silent_model_is_not_asked_again(self) -> None:
        text = BRIEF.replace(
            "max_output_tokens: 1000\n",
            "max_output_tokens: 1000\nfallback:\n  - gemini-2.5-flash\n",
        )
        (self.queue / "briefs" / "T1.md").write_text(text, encoding="utf-8")
        self.assertEqual(self.run_main([TimeoutError("The read operation timed out"), RESPONSE]), 0)
        self.assertEqual(len(self.sent), 2)
        self.assertIn(
            'model_requested: "gemini-2.5-flash"',
            (self.queue / "answers" / "T1.md").read_text(encoding="utf-8"),
        )

    def test_call_stream_parses_events(self) -> None:
        lines = [
            b'data: {"candidates": [{"content": {"parts": [{"text": "a"}]}}]}\r\n',
            b"\r\n",
            b'data: {"candidates": [{"content": {"parts": [{"text": "b"}]}, "finishReason": "STOP"}]}\r\n',
        ]

        class Resp:
            def __enter__(self):
                return iter(lines)

            def __exit__(self, *args):
                return False

        with mock.patch.object(gemini.urllib.request, "urlopen", return_value=Resp()) as op:
            chunks = gemini.call_stream("https://x/models/m:streamGenerateContent", "k", {"a": 1})
        self.assertEqual(len(chunks), 2)
        self.assertTrue(op.call_args[0][0].full_url.endswith(":streamGenerateContent?alt=sse"))
        self.assertEqual(gemini.render(gemini.merge_chunks(chunks))[0], "ab\n")

    def _stream_lines(self, lines: list[bytes]):
        class Resp:
            def __enter__(self):
                return iter(lines)

            def __exit__(self, *args):
                return False

        return mock.patch.object(gemini.urllib.request, "urlopen", return_value=Resp())

    def test_call_stream_error_event_and_unfinished_stream(self) -> None:
        part = b'data: {"candidates": [{"content": {"parts": [{"text": "a"}]}}]}\r\n'
        err = b'data: {"error": {"code": 503, "message": "high demand", "status": "UNAVAILABLE"}}\r\n'
        with self._stream_lines([part, err]), self.assertRaises(ApiError) as cm:
            gemini.call_stream("https://x/m:streamGenerateContent", "k", {})
        self.assertEqual(cm.exception.status, 503)
        self.assertIn("after 1 chunks", cm.exception.message)
        with self._stream_lines([part]), self.assertRaises(ApiError) as cm:
            gemini.call_stream("https://x/m:streamGenerateContent", "k", {})
        self.assertEqual(cm.exception.status, 0)

    def test_null_finish_reason_after_stop(self) -> None:
        chunks = [{"candidates": [{"finishReason": reason}]} for reason in ("STOP", None)]
        self.assertEqual(gemini.merge_chunks(chunks)["candidates"][0]["finishReason"], "STOP")

    def test_probe_follows_model_pages(self) -> None:
        model = {"name": "models/custom", "supportedGenerationMethods": ["generateContent"]}
        with mock.patch.object(gemini, "call", side_effect=[
            {"nextPageToken": "a+b="}, {"models": [model]},
        ]) as call:
            result = GeminiProvider().probe({}, "test", log=[])
        self.assertIn("custom", result.markdown_body)
        self.assertIn("pageToken=a%2Bb%3D", call.call_args.args[1])

    def test_probe_limits_model_pages(self) -> None:
        with (
            mock.patch.object(gemini, "call", return_value={"nextPageToken": "again"}) as call,
            self.assertRaisesRegex(ApiError, "page limit"),
        ):
            GeminiProvider().probe({}, "test", log=[])
        self.assertEqual(call.call_count, gemini.MAX_MODEL_PAGES)

    def test_merge_chunks(self) -> None:
        chunks = [
            {"candidates": [{"content": {"parts": [{"text": "Thinking a", "thought": True}]}}]},
            {"candidates": [{"content": {"parts": [{"text": "bout it", "thought": True}]}}]},
            {"candidates": [{"content": {"parts": [{"text": "Answer "}]}}]},
            {
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {"text": "part two."},
                                {"executableCode": {"language": "PYTHON", "code": "print(1)"}},
                            ]
                        }
                    }
                ]
            },
            {
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {"codeExecutionResult": {"outcome": "OUTCOME_OK", "output": "1"}},
                                {"text": "Done."},
                            ]
                        },
                        "finishReason": "STOP",
                    }
                ],
                "usageMetadata": {"totalTokenCount": 9},
                "modelVersion": "m-1",
            },
        ]
        merged = gemini.merge_chunks(chunks)
        parts = merged["candidates"][0]["content"]["parts"]
        self.assertEqual(
            [p.get("text") for p in parts],
            ["Thinking about it", "Answer part two.", None, None, "Done."],
        )
        self.assertEqual(merged["candidates"][0]["finishReason"], "STOP")
        self.assertEqual((merged["modelVersion"], merged["usageMetadata"]), ("m-1", {"totalTokenCount": 9}))
        text, _ = gemini.render(merged)
        self.assertNotIn("Thinking", text)
        self.assertIn("Answer part two.\n\n```python\nprint(1)\n```", text)

    def test_bad_request_or_unknown_model_tries_the_fallback(self) -> None:
        text = BRIEF.replace(
            "max_output_tokens: 1000\n",
            "max_output_tokens: 1000\nfallback:\n  - gemini-2.5-flash\n",
        )
        (self.queue / "briefs" / "T1.md").write_text(text, encoding="utf-8")
        for status in (400, 404):
            with self.subTest(status=status):
                self.sent.clear()
                for name in ("T1.md", "T1.response.json"):
                    (self.queue / "answers" / name).unlink(missing_ok=True)
                (self.queue / "briefs" / "T1.md").write_text(text + f"\n{status}\n", encoding="utf-8")
                self.assertEqual(self.run_main([ApiError(status, "bad field"), RESPONSE]), 0)
                self.assertEqual(len(self.sent), 2)
                self.assertTrue(self.sent[1][1].endswith("/models/gemini-2.5-flash:generateContent"))
        # A rejection from every model is a failure, not a busy service.
        (self.queue / "briefs" / "T1.md").write_text(text + "\nboth\n", encoding="utf-8")
        (self.queue / "answers" / "T1.md").unlink()
        overload = ApiError(503, "high demand")
        self.assertEqual(self.run_main([overload] * base.MAX_TRIES + [ApiError(404, "no such model")]), 1)
        failed = json.loads((self.queue / "answers" / "T1.failed.json").read_text(encoding="utf-8"))
        self.assertFalse(failed["service_busy"])

    def test_auth_error_does_not_try_the_fallback(self) -> None:
        text = BRIEF.replace(
            "max_output_tokens: 1000\n",
            "max_output_tokens: 1000\nfallback:\n  - gemini-2.5-flash\n",
        )
        (self.queue / "briefs" / "T1.md").write_text(text, encoding="utf-8")
        self.assertEqual(self.run_main([ApiError(403, "key not valid")]), 1)
        self.assertEqual(len(self.sent), 1)

    def test_attach_rules(self) -> None:
        for bad in ["/etc/passwd", "../x", ".env", "data/missing.txt", "secrets/k"]:
            with self.subTest(bad=bad), self.assertRaises(BriefError):
                brief.attachments(self.root, [bad], 1000)
        with self.assertRaises(BriefError):
            brief.attachments(self.root, ["data/a.txt"], 5)

    def test_attach_refuses_symlinks(self) -> None:
        (self.root / "secrets").mkdir()
        (self.root / "secrets" / "k").write_text("token\n", encoding="utf-8")
        (self.root / "data" / "link.txt").symlink_to("../.env")
        (self.root / "docsx").symlink_to("secrets")
        for bad in ["data/link.txt", "docsx/k"]:
            with self.subTest(bad=bad), self.assertRaisesRegex(BriefError, "symbolic link"):
                brief.attachments(self.root, [bad], 1000)

    def test_blocked_or_empty_answer_is_a_failure(self) -> None:
        blocked = {"promptFeedback": {"blockReason": "SAFETY"}, "modelVersion": "m"}
        self.assertEqual(self.run_main([blocked]), 1)
        failed = json.loads((self.queue / "answers" / "T1.failed.json").read_text(encoding="utf-8"))
        self.assertEqual(failed["error"], "blocked: SAFETY")
        self.assertFalse((self.queue / "answers" / "T1.md").exists())
        thought_only = {
            "candidates": [
                {"content": {"parts": [{"text": "hmm", "thought": True}]}, "finishReason": "MAX_TOKENS"}
            ]
        }
        self.assertEqual(self.run_main([thought_only]), 1)
        failed = json.loads((self.queue / "answers" / "T1.failed.json").read_text(encoding="utf-8"))
        self.assertEqual(
            failed["error"],
            "empty answer (finish reason MAX_TOKENS): it reached the output limit of 1000 tokens. "
            "Lower `thinking` or raise `max_output_tokens` in the brief",
        )
        self.assertFalse((self.queue / "answers" / "T1.md").exists())

    def test_no_request_after_the_run_budget(self) -> None:
        self.assertEqual(self.run_main([RESPONSE], "--budget-minutes", "0"), brief.BUSY)
        self.assertEqual(self.sent, [])
        self.assertFalse((self.queue / "answers" / "T1.md").exists())

    def test_short_budget_clamps_timeout_instead_of_locking_out(self) -> None:
        """Regression test: --budget-minutes 5 sends with clamped timeout for both one-piece and streamed."""
        # One-piece with 5-minute budget (< 600s ANSWER_TIMEOUT) still sends with ~300s timeout
        self.assertEqual(self.run_main([RESPONSE], "--budget-minutes", "5"), 0)
        self.assertEqual(len(self.sent), 1)
        self.assertGreaterEqual(self.sent[0][4], 250.0)
        self.assertLessEqual(self.sent[0][4], 300.5)

        # Streamed with 5-minute budget (< 1200s TOTAL_TIMEOUT) also sends with clamped timeout
        (self.queue / "answers" / "T1.md").unlink()
        (self.queue / "briefs" / "T1.md").write_text(
            BRIEF.replace("thinking: high\n", "thinking: high\nstream: true\n"),
            encoding="utf-8",
        )
        self.sent.clear()
        self.assertEqual(self.run_main([[RESPONSE]], "--budget-minutes", "5"), 0)
        self.assertEqual(len(self.sent), 1)
        self.assertLessEqual(self.sent[0][4], 300.5)

        # Budget below MIN_REQUEST_TIMEOUT (e.g. 0.2 min = 12s < 30s) still refuses as BUSY
        (self.queue / "answers" / "T1.md").unlink()
        self.sent.clear()
        (self.queue / "briefs" / "T1.md").write_text(BRIEF + "\nAnother prompt.\n", encoding="utf-8")
        self.assertEqual(self.run_main([RESPONSE], "--budget-minutes", "0.2"), brief.BUSY)
        self.assertEqual(self.sent, [])

    def test_deadline_passed_explicitly_without_module_globals(self) -> None:
        """Regression test: brief and gemini modules hold no mutable global deadline state."""
        self.assertFalse(hasattr(brief, "_RUN"))
        self.assertFalse(hasattr(gemini, "_RUN"))
        # Calling clamp_timeout with two independent deadlines does not leak state
        past = time.monotonic() - 10.0
        future = time.monotonic() + 120.0
        self.assertIsNone(base.clamp_timeout(600.0, past))
        clamped = base.clamp_timeout(600.0, future)
        assert clamped is not None
        self.assertGreater(clamped, 100.0)
        self.assertLessEqual(clamped, 120.5)

    def test_github_actions_error_format_only_in_actions(self) -> None:
        """Regression test: ::error:: lines are emitted only when GITHUB_ACTIONS is set."""
        stdout_local = io.StringIO()
        stderr_local = io.StringIO()
        with redirect_stdout(stdout_local), redirect_stderr(stderr_local):
            brief.report_error("bad brief", file=Path("a.md"), environ={})
        self.assertEqual(stdout_local.getvalue(), "")
        self.assertIn("error: a.md: bad brief", stderr_local.getvalue())
        self.assertNotIn("::error", stderr_local.getvalue())

        stdout_gha = io.StringIO()
        stderr_gha = io.StringIO()
        with redirect_stdout(stdout_gha), redirect_stderr(stderr_gha):
            brief.report_error("bad brief", file=Path("a.md"), environ={"GITHUB_ACTIONS": "true"})
        self.assertIn("::error file=a.md::bad brief", stdout_gha.getvalue())
        self.assertEqual(stderr_gha.getvalue(), "")

    def test_model_resolution_from_env_and_config_and_neutral_system_prompt(self) -> None:
        """Regression test: no hardcoded model ID; resolved from env/config; neutral system prompt."""
        self.assertFalse(hasattr(brief, "DEFAULT_MODEL"))
        self.assertFalse(hasattr(gemini, "DEFAULT_MODEL"))
        self.assertTrue(brief.DEFAULT_SYSTEM.startswith("You are an independent technical reviewer."))
        self.assertEqual(GeminiProvider.terms_url, "https://ai.google.dev/gemini-api/terms")
        self.assertIsInstance(get_provider("gemini"), GeminiProvider)
        with self.assertRaises(BriefError):
            get_provider("nonexistent")

        no_model_brief = "---\nid: T1\n---\nHello.\n"
        (self.queue / "briefs" / "T1.md").write_text(no_model_brief, encoding="utf-8")

        # Without model anywhere -> exit 2
        with mock.patch.dict("os.environ", {"GEMINI_API_KEY": "k-test"}, clear=True):
            self.assertEqual(self.run_main([], env={}), 2)

        # With REVIEW_LEDGER_MODEL env var -> succeeds
        model_env = {"GEMINI_API_KEY": "k-test", "REVIEW_LEDGER_MODEL": "gemini-2.5-flash"}
        with mock.patch.dict("os.environ", model_env, clear=True):
            self.assertEqual(self.run_main([RESPONSE], env={"REVIEW_LEDGER_MODEL": "gemini-2.5-flash"}), 0)
        self.assertTrue(self.sent[0][1].endswith("/models/gemini-2.5-flash:generateContent"))

        # With queue config.json -> succeeds without env var
        (self.queue / "answers" / "T1.md").unlink()
        (self.queue / "config.json").write_text(json.dumps({"model": "gemini-2.5-pro"}), encoding="utf-8")
        self.sent.clear()
        with mock.patch.dict("os.environ", {"GEMINI_API_KEY": "k-test"}, clear=True):
            self.assertEqual(self.run_main([RESPONSE]), 0)
        self.assertTrue(self.sent[0][1].endswith("/models/gemini-2.5-pro:generateContent"))

    def test_broken_stream_is_kept_in_the_failure_record(self) -> None:
        (self.queue / "briefs" / "T1.md").write_text(
            BRIEF.replace("max_output_tokens: 1000\n", "max_output_tokens: 1000\nstream: true\n"),
            encoding="utf-8",
        )
        chunk = {"candidates": [{"content": {"parts": [{"text": "half"}]}}]}
        err = ApiError(503, "in the stream after 1 chunks: high demand", partial=[chunk])
        self.assertEqual(self.run_main([err] * base.MAX_TRIES), brief.BUSY)
        failed = json.loads((self.queue / "answers" / "T1.failed.json").read_text(encoding="utf-8"))
        self.assertEqual(failed["partial_responses"][0]["chunks"], [chunk])

    def test_stream_timeout_keeps_the_chunks(self) -> None:
        chunk = {"candidates": [{"content": {"parts": [{"text": "half"}]}}]}

        class Resp:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def __iter__(self):
                yield b"data: " + json.dumps(chunk).encode() + b"\n"
                raise TimeoutError("timed out")

        with (
            mock.patch.object(gemini.urllib.request, "urlopen", return_value=Resp()),
            self.assertRaises(ApiError) as cm,
        ):
            gemini.call_stream("https://x", "k", {})
        self.assertEqual((cm.exception.status, cm.exception.partial), (0, [chunk]))

    def test_chunks_of_a_retried_attempt_are_kept_when_a_later_one_sends_none(self) -> None:
        (self.queue / "briefs" / "T1.md").write_text(
            BRIEF.replace("max_output_tokens: 1000\n", "max_output_tokens: 1000\nstream: true\n"),
            encoding="utf-8",
        )
        chunk = {"candidates": [{"content": {"parts": [{"text": "half"}]}}]}
        first = ApiError(503, "in the stream after 1 chunks: high demand", partial=[chunk])
        later = ApiError(503, "high demand")
        self.assertEqual(self.run_main([first, later, later]), brief.BUSY)
        failed = json.loads((self.queue / "answers" / "T1.failed.json").read_text(encoding="utf-8"))
        self.assertEqual([(p["attempt"], p["chunks"]) for p in failed["partial_responses"]], [(1, [chunk])])

    def test_chunks_are_kept_when_the_budget_stops_the_retry(self) -> None:
        chunk = {"candidates": [{"content": {"parts": [{"text": "half"}]}}]}
        fn = mock.Mock(side_effect=ApiError(503, "x", partial=[chunk]))
        with (
            mock.patch.object(base, "clamp_timeout", side_effect=[600.0, None]),
            self.assertRaises(ApiError) as cm,
        ):
            base.call_with_retry(fn, [], sleep=lambda _s: None)
        self.assertIn("not sent", cm.exception.message)
        self.assertEqual(cm.exception.earlier[0]["chunks"], [chunk])

    def test_a_cut_off_stream_keeps_the_chunks(self) -> None:
        chunk = {"candidates": [{"content": {"parts": [{"text": "half"}]}}]}

        class Resp:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def __iter__(self):
                yield b"data: " + json.dumps(chunk).encode() + b"\n"
                raise http.client.IncompleteRead(b"", 100)

        with (
            mock.patch.object(gemini.urllib.request, "urlopen", return_value=Resp()),
            self.assertRaises(ApiError) as cm,
        ):
            gemini.call_stream("https://x", "k", {})
        self.assertEqual((cm.exception.status, cm.exception.partial), (0, [chunk]))
        self.assertIn("IncompleteRead", cm.exception.message)

    def test_a_cut_off_plain_answer_is_no_answer(self) -> None:
        log: list = []
        with self.assertRaises(ApiError) as cm:
            base.call_with_retry(mock.Mock(side_effect=http.client.IncompleteRead(b"", 5)), log)
        self.assertEqual((cm.exception.status, len(log)), (0, 1))

    def test_a_probe_without_time_left_is_busy(self) -> None:
        (self.queue / "briefs" / "T1.md").unlink()
        (self.queue / "briefs" / "P1.md").write_text("---\nmode: probe\n---\n", encoding="utf-8")
        self.assertEqual(self.run_main([], "--budget-minutes", "0"), brief.BUSY)
        self.assertEqual(self.sent, [])
        failed = json.loads((self.queue / "answers" / "P1.failed.json").read_text(encoding="utf-8"))
        self.assertTrue(failed["service_busy"])
        self.assertFalse((self.queue / "answers" / "P1.md").exists())

    def test_a_linked_brief_is_refused_not_skipped(self) -> None:
        def git(*args: str) -> None:
            cmd = [
                "git",
                "-C",
                str(self.root),
                "-c",
                "user.name=t",
                "-c",
                "user.email=t@example.invalid",
                *args,
            ]
            subprocess.run(cmd, check=True, capture_output=True)

        (self.root / "notes").mkdir()
        (self.root / "notes" / "x.md").write_text(BRIEF, encoding="utf-8")
        git("init", "-q", "-b", "main")
        git("add", "-A")
        git("commit", "-q", "-m", "main")
        (self.queue / "briefs" / "T2.md").symlink_to(self.root / "notes" / "x.md")
        self.assertFalse(brief.same_as(self.root, self.queue / "briefs" / "T2.md", "main"))
        self.assertEqual(self.run_main([], "--skip-same-as", "main"), 2)
        self.assertEqual(self.sent, [])

    def test_empty_answer_tries_the_fallback(self) -> None:
        text = BRIEF.replace(
            "max_output_tokens: 1000\n",
            "max_output_tokens: 1000\nfallback:\n  - gemini-2.5-flash\n",
        )
        (self.queue / "briefs" / "T1.md").write_text(text, encoding="utf-8")
        thought_only = {
            "candidates": [
                {"content": {"parts": [{"text": "hmm", "thought": True}]}, "finishReason": "MAX_TOKENS"}
            ]
        }
        self.assertEqual(self.run_main([thought_only, RESPONSE]), 0)
        self.assertTrue(self.sent[1][1].endswith("/models/gemini-2.5-flash:generateContent"))
        self.assertIn("fallback_used: true", (self.queue / "answers" / "T1.md").read_text(encoding="utf-8"))
        self.assertEqual(self.run_main([]), 0)
        (self.queue / "answers" / "T1.md").unlink()
        (self.queue / "briefs" / "T1.md").write_text(text + "\nAnother prompt.\n", encoding="utf-8")
        self.assertEqual(self.run_main([thought_only, thought_only]), 1)
        failed = json.loads((self.queue / "answers" / "T1.failed.json").read_text(encoding="utf-8"))
        self.assertFalse(failed["service_busy"])
        self.assertEqual(
            [e["model"] for e in failed["empty_responses"]],
            ["gemini-3.8-flash", "gemini-2.5-flash"],
        )

    def test_probe_stops_at_the_run_budget(self) -> None:
        (self.queue / "briefs" / "T1.md").unlink()
        (self.queue / "briefs" / "P1.md").write_text("---\nmode: probe\n---\n", encoding="utf-8")
        listing = {
            "models": [
                {"name": "models/gemini-3.8-flash", "supportedGenerationMethods": ["generateContent"]},
                {"name": "models/gemini-3.6-flash", "supportedGenerationMethods": ["generateContent"]},
            ]
        }
        # Budget exhausted before probing model 1 -> BUSY (exit 3), no P1.md written
        with (
            mock.patch.object(base, "clamp_timeout", return_value=60.0),
            mock.patch.object(gemini, "clamp_timeout", return_value=None),
        ):
            self.assertEqual(self.run_main([listing]), brief.BUSY)
        self.assertEqual(len(self.sent), 1)
        self.assertFalse((self.queue / "answers" / "P1.md").exists())
        failed = json.loads((self.queue / "answers" / "P1.failed.json").read_text(encoding="utf-8"))
        self.assertTrue(failed["service_busy"])
        self.assertIn("2 models not probed", failed["error"])

        # Budget exhausted AFTER model 1 is probed -> partial ProbeResult recorded (exit 0)
        self.sent.clear()
        with (
            mock.patch.object(base, "clamp_timeout", return_value=60.0),
            mock.patch.object(gemini, "clamp_timeout", side_effect=[60.0, 60.0, 60.0, None]),
        ):
            self.assertEqual(self.run_main([listing, RESPONSE, RESPONSE]), 0)
        self.assertIn("1 models not probed", (self.queue / "answers" / "P1.md").read_text(encoding="utf-8"))

    def test_skip_briefs_unchanged_from_a_ref(self) -> None:
        def git(*args: str) -> None:
            subprocess.run(["git", "-C", str(self.root), *args], check=True, capture_output=True)

        git("init", "-q", "-b", "main")
        git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "add", "-A")
        git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-m", "main")
        self.assertEqual(self.run_main([], "--skip-same-as", "main"), 0)
        self.assertEqual(self.sent, [])
        (self.queue / "briefs" / "T1.md").write_text(BRIEF + "edited on the branch\n", encoding="utf-8")
        self.assertEqual(self.run_main([RESPONSE], "--skip-same-as", "main"), 0)
        self.assertTrue((self.queue / "answers" / "T1.md").exists())

    def test_bad_brief_is_exit_2_and_others_still_run(self) -> None:
        (self.queue / "briefs" / "T0.md").write_text("---\nfoo: bar\n---\nx\n", encoding="utf-8")
        self.assertEqual(self.run_main([RESPONSE]), 2)
        self.assertTrue((self.queue / "answers" / "T1.md").exists())

    def test_no_key(self) -> None:
        with mock.patch.dict("os.environ", {"GEMINI_API_KEY": ""}):
            self.assertEqual(brief.main(["run", "--root", str(self.root)]), 2)

    def test_probe(self) -> None:
        (self.queue / "briefs" / "T1.md").unlink()
        (self.queue / "briefs" / "P1.md").write_text("---\nmode: probe\n---\n", encoding="utf-8")
        listing = {
            "models": [
                {"name": "models/gemini-3.6-flash", "supportedGenerationMethods": ["generateContent"]},
                {"name": "models/gemini-3.8-flash", "supportedGenerationMethods": ["generateContent"]},
                {"name": "models/gemini-4-argon", "supportedGenerationMethods": ["generateContent"]},
                {"name": "models/gemini-3.8-flash-tts", "supportedGenerationMethods": ["generateContent"]},
                {"name": "models/text-embedding-9", "supportedGenerationMethods": ["embedContent"]},
            ]
        }
        responses = [
            listing,
            ApiError(429, "no free tier"),
            RESPONSE,
            TimeoutError("timed out"),
            RESPONSE,
            RESPONSE,
        ]
        self.assertEqual(self.run_main(responses), 0)
        probed = [s[1].rsplit("/", 1)[1] for s in self.sent[1:]]
        self.assertEqual(
            probed,
            [
                "gemini-4-argon:generateContent",
                "gemini-3.8-flash:generateContent",
                "gemini-3.8-flash:generateContent",
                "gemini-3.6-flash:generateContent",
                "gemini-3.6-flash:generateContent",
            ],
        )
        assert self.sent[2][3] is not None and self.sent[3][3] is not None
        self.assertNotIn("tools", self.sent[2][3])
        self.assertEqual(self.sent[3][3]["tools"], [{"codeExecution": {}}])
        md = (self.queue / "answers" / "P1.md").read_text(encoding="utf-8")
        self.assertIn("| gemini-4-argon | 429 | 0.0 |  |", md)
        self.assertRegex(md, r"\| gemini-3\.8-flash \| 200 \| 0\.0 \| no answer \|")
        self.assertRegex(md, r"\| gemini-3\.6-flash \| 200 \| 0\.0 \| 200 \| True \| True \| 30 \|")

    def test_probe_id_requires_output_directory(self) -> None:
        errors = io.StringIO()
        with mock.patch.dict(os.environ, {}, clear=True), redirect_stderr(errors):
            self.assertEqual(brief.main(["probe", "--id", "P1"]), 2)
        self.assertIn("--id requires --out-dir", errors.getvalue())

    def test_direct_probe_json_without_output_files(self) -> None:
        listing = {
            "models": [
                {"name": "models/gemini-2.5-flash", "supportedGenerationMethods": ["generateContent"]},
            ]
        }
        output = io.StringIO()
        with (
            mock.patch.object(gemini, "call", self.fake_call([listing, RESPONSE, RESPONSE])),
            mock.patch.dict(os.environ, {"GEMINI_API_KEY": "k-test"}, clear=True),
            mock.patch.object(brief, "_atomic_write_text") as write,
            redirect_stdout(output),
        ):
            self.assertEqual(brief.main(["probe", "--json"]), 0)

        data = json.loads(output.getvalue())
        self.assertEqual(set(data), {"provider", "probed_at", "models_listed", "probes"})
        self.assertEqual(data["provider"], "gemini")
        self.assertEqual(len(data["models_listed"]), 1)
        self.assertEqual(len(data["probes"]), 1)
        self.assertNotIn("k-test", output.getvalue())
        write.assert_not_called()

    def test_direct_probe_cli_and_output_files(self) -> None:
        listing = {
            "models": [
                {"name": "models/gemini-2.5-flash", "supportedGenerationMethods": ["generateContent"]},
            ]
        }
        fake = self.fake_call([listing, RESPONSE, RESPONSE])
        out_dir = self.root / "probe-out"
        real_run_direct_probe = brief.run_direct_probe

        def run_direct_probe_no_sleep(*args: object, **kwargs: object) -> int:
            kwargs.setdefault("sleep", lambda _s: None)
            return real_run_direct_probe(*args, **kwargs)  # type: ignore[arg-type]

        with (
            mock.patch.object(gemini, "call", fake),
            mock.patch.object(brief, "run_direct_probe", side_effect=run_direct_probe_no_sleep),
            mock.patch.dict("os.environ", {"GEMINI_API_KEY": "k-test"}),
        ):
            rc = brief.main(["probe", "--out-dir", str(out_dir), "--id", "P-CLI"])
        self.assertEqual(rc, 0)
        self.assertTrue((out_dir / "P-CLI.md").is_file())
        self.assertTrue((out_dir / "P-CLI.response.json").is_file())


class _FakeOkProvider:
    name = "fake"
    api_key_env = "FAKE_KEY"
    default_model_env = "FAKE_MODEL"
    terms_url = "https://example.invalid/terms"

    def __init__(self, *, on_send=None, on_probe=None) -> None:
        self.send_calls: list[str] = []
        self.probe_calls: int = 0
        self._on_send = on_send
        self._on_probe = on_probe

    def send(self, model, meta, prompt, attached, api_key, *, default_system, log, deadline=None, sleep=None):
        self.send_calls.append(model)
        if self._on_send is not None:
            return self._on_send(model, meta, prompt, attached, api_key)
        return ProviderResult(
            chunks=[{"candidates": [{"content": {"parts": [{"text": "OK"}]}, "finishReason": "STOP"}]}],
            request_body={},
            text="OK\n",
            summary={"finish_reason": "STOP"},
            model_version=f"{model}-v1",
            response_id="r1",
            usage={"totalTokenCount": 5},
        )

    def probe(self, meta, api_key, *, log, deadline=None, sleep=None):
        self.probe_calls += 1
        if self._on_probe is not None:
            return self._on_probe(meta, api_key)
        return ProbeResult(
            probed_at="2026-01-01T00:00:00Z",
            models_listed=[],
            probes=[],
            markdown_body="ok\n",
            table="| model |\n|---|\n",
        )


class AgRlBriefRegressionTests(unittest.TestCase):
    """Regression tests for outsider review findings AG-RL-01 through AG-RL-22 (brief & Gemini)."""

    def test_ag_rl_01_direct_probe_validates_id_before_api_and_blocks_traversal(self) -> None:
        self.assertIsNone(brief.BRIEF_ID.match("REV-1\n"))
        self.assertIsNone(brief.BRIEF_ID.fullmatch("REV-1\n"))
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            out_dir = root / "sub" / "out"
            fail_provider = _FakeOkProvider(on_probe=lambda *_: (_ for _ in ()).throw(ApiError(503, "busy")))
            rc = brief.run_direct_probe(
                provider=fail_provider,
                out_dir=out_dir,
                probe_id="../../escaped_probe",
                environ={"FAKE_KEY": "k"},
            )
            self.assertEqual(rc, 2)
            self.assertEqual(fail_provider.probe_calls, 0)
            self.assertFalse((root / "escaped_probe.failed.json").exists())

            ok_provider = _FakeOkProvider()
            rc2 = brief.run_direct_probe(
                provider=ok_provider,
                out_dir=out_dir,
                probe_id="../bad-id",
                environ={"FAKE_KEY": "k"},
            )
            self.assertEqual(rc2, 2)
            self.assertEqual(ok_provider.probe_calls, 0)

    def test_ag_rl_02_deny_attach_case_insensitive_and_git_pointer(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "Secrets").mkdir()
            (root / "dir").mkdir()
            secret_files = [
                ".ENV",
                "server.KEY",
                "cert.PEM",
                "Secrets/tok.txt",
                ".git",
                "dir/.git",
            ]
            for name in secret_files:
                (root / name).write_text("SECRET_CONTENT\n", encoding="utf-8")
                with self.subTest(name=name), self.assertRaises(BriefError):
                    brief.attachments(root, [name], 10_000)
            # Legitimate dotfile like .gitignore remains allowed
            (root / ".gitignore").write_text("*.pyc\n", encoding="utf-8")
            attached, records = brief.attachments(root, [".gitignore"], 10_000)
            self.assertIn("*.pyc", attached)
            self.assertEqual(len(records), 1)

    def test_ag_rl_03_unquoted_inline_comments_and_model_validation(self) -> None:
        repo = Path(__file__).resolve().parents[1]
        for brief_name in ("REV-001.md", "CHK-001.md"):
            raw = (repo / "examples" / "briefs" / brief_name).read_text(encoding="utf-8")
            uncommented = raw.replace("# model: gemini-3.8-flash", "model: gemini-3.8-flash", 1)
            meta, _ = brief.parse_brief(uncommented)
            self.assertEqual(meta["model"], "gemini-3.8-flash")

        meta2, _ = brief.parse_brief(
            "---\n"
            "model: gemini-2.5-pro  # optional inline comment\n"
            "code_execution: true # comment\n"
            "note: issue#123\n"
            'system: "keep # inside quotes" # trailing comment\n'
            "attach: [] # empty list comment\n"
            "---\n"
            "Prompt\n"
        )
        self.assertEqual(meta2["model"], "gemini-2.5-pro")
        self.assertIs(meta2["code_execution"], True)
        self.assertEqual(meta2["note"], "issue#123")
        self.assertEqual(meta2["system"], "keep # inside quotes")
        self.assertEqual(meta2["attach"], [])

        with self.assertRaises(BriefError):
            brief.parse_brief('---\nmodel: "bad model name"\n---\nPrompt\n')
        with self.assertRaises(BriefError):
            GeminiProvider("http://127.0.0.1:9").send(
                "gemini-2.5-pro  # comment",
                {},
                "Prompt",
                "",
                "k",
                default_system="sys",
                log=[],
            )

    def test_long_run_of_spaces_in_front_matter_is_read_quickly(self) -> None:
        # The comment pattern took about half a minute on this line when it also matched the spaces.
        value = "a" + " " * 100_000 + "b"
        started = time.monotonic()
        meta, _ = brief.parse_brief(f"---\nnote: {value}\nmodel: m {' ' * 100_000}# comment\n---\nPrompt\n")
        self.assertLess(time.monotonic() - started, 5)
        self.assertEqual(meta["note"], value)
        self.assertEqual(meta["model"], "m")

    def test_ag_rl_04_render_dynamic_fence_length_for_nested_backticks(self) -> None:
        valid_findings = {
            "schema": "review-findings/1",
            "review_id": "REV-4",
            "reader": "gemini",
            "subject": {"commit": "a1b2c3d", "files": ["a.py"]},
            "findings": [],
        }
        resp = {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {
                                "executableCode": {
                                    "language": "PYTHON",
                                    "code": "print('````nested````')",
                                }
                            },
                            {
                                "codeExecutionResult": {
                                    "outcome": "OUTCOME_OK",
                                    "output": (
                                        "sample:\n```json\n"
                                        '{"schema": "review-findings/1", "bad": true}\n'
                                        "```\n"
                                    ),
                                }
                            },
                            {"text": "```json\n" + json.dumps(valid_findings) + "\n```"},
                        ]
                    },
                    "finishReason": "STOP",
                }
            ]
        }
        md_out, _ = gemini.render(resp)
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "REV-4.md"
            p.write_text(md_out, encoding="utf-8")
            doc, _ = triage.load(p)
            self.assertEqual(doc["review_id"], "REV-4")
            doc2, _ = triage.expect_answer(p, "REV-4", "a1b2c3d")
            self.assertEqual(doc2["review_id"], "REV-4")

    def test_ag_rl_06_negative_and_zero_max_briefs_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "reviews/queue/briefs").mkdir(parents=True)
            for idx in (1, 2, 3):
                (root / f"reviews/queue/briefs/B{idx}.md").write_text(
                    "---\nmodel: m1\n---\nHi\n", encoding="utf-8"
                )
            for bad_max in (-1, 0):
                provider = _FakeOkProvider()
                rc = brief.run_queue(
                    root=root,
                    max_briefs=bad_max,
                    provider=provider,
                    environ={"FAKE_KEY": "k"},
                )
                self.assertEqual(rc, 2)
                self.assertEqual(provider.send_calls, [])

    def test_ag_rl_07_indented_triple_dash_in_block_scalar_does_not_close_front_matter(self) -> None:
        text = (
            "---\n"
            "system: |\n"
            "  Line 1\n"
            "  ---\n"
            "  Line 2\n"
            "model: gemini-2.5-flash\n"
            "---\n"
            "Actual prompt\n"
        )
        meta, prompt = brief.parse_brief(text)
        self.assertEqual(meta["system"], "Line 1\n---\nLine 2\n")
        self.assertEqual(meta["model"], "gemini-2.5-flash")
        self.assertEqual(prompt, "Actual prompt")
        with self.assertRaises(BriefError):
            brief.parse_brief("  ---\nmodel: gemini-2.5-flash\n---\nHi\n")

    def test_ag_rl_08_unicode_superscript_digits_raise_brief_error(self) -> None:
        with self.assertRaises(BriefError):
            brief.parse_brief("---\nmax_output_tokens: ²\n---\nPrompt\n")
        with self.assertRaises(BriefError):
            brief.parse_brief("---\nattach_max_chars: ²\n---\nPrompt\n")
        with self.assertRaises(BriefError):
            gemini.thinking_config("gemini-2.5-flash", "²")

    def test_ag_rl_09_load_config_validates_types_and_unknown_keys(self) -> None:
        bad_configs = [
            {"provider": 123},
            {"provider": "   "},
            {"model": "bad model"},
            {"attach_max_chars": "100"},
            {"attach_max_chars": True},
            {"attach_max_chars": 0},
            {"system": None},
            {"fallback": "gemini-2.5-pro"},
            {"fallback": [123]},
            {"unknown_key": "x"},
        ]
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "reviews/queue/briefs").mkdir(parents=True)
            (root / "reviews/queue/briefs/B1.md").write_text("---\nmodel: m1\n---\nHi\n", encoding="utf-8")
            cfg = root / "reviews/queue/config.json"
            for doc in bad_configs:
                with self.subTest(doc=doc):
                    cfg.write_text(json.dumps(doc), encoding="utf-8")
                    with self.assertRaises(BriefError):
                        brief.load_config(cfg)
                    rc = brief.run_queue(root=root, provider=_FakeOkProvider(), environ={"FAKE_KEY": "k"})
                    self.assertEqual(rc, 2)

    def test_ag_rl_10_non_utf8_or_directory_brief_exits_2_and_continues(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            briefs = root / "reviews/queue/briefs"
            briefs.mkdir(parents=True)
            (briefs / "A_BAD_UTF8.md").write_bytes(b"\xff\xfe\x00invalid")
            (briefs / "B_BAD_DIR.md").mkdir()
            (briefs / "C_GOOD.md").write_text("---\nmodel: m1\n---\nHello\n", encoding="utf-8")
            provider = _FakeOkProvider()
            rc = brief.run_queue(root=root, provider=provider, environ={"FAKE_KEY": "k"})
            self.assertEqual(rc, 2)
            self.assertEqual(provider.send_calls, ["m1"])
            self.assertTrue((root / "reviews/queue/answers/C_GOOD.md").is_file())

    def test_ag_rl_11_gemini_merge_stream_and_null_field_robustness(self) -> None:
        # (a) urlContextMetadata preserved; candidate-less blocked response keeps prompt_feedback
        resp_url = {
            "candidates": [
                {
                    "content": {"parts": [{"text": "ok"}]},
                    "finishReason": "STOP",
                    "urlContextMetadata": {"urlMetadata": [{"retrievedUrl": "https://example.com"}]},
                }
            ]
        }
        _, summary_url = gemini.render(gemini.merge_chunks([resp_url]))
        self.assertTrue(summary_url["url_context"])

        blocked_chunk = {"promptFeedback": {"blockReason": "SAFETY"}}
        merged_blocked = gemini.merge_chunks([blocked_chunk])
        self.assertNotIn("candidates", merged_blocked)
        text_b, summary_b = gemini.render(merged_blocked)
        self.assertEqual(text_b, "")
        self.assertEqual(summary_b["prompt_feedback"], {"blockReason": "SAFETY"})

        # (b) Streamed safety block returns exit 1; string error code maps to HTTP 400 (not 0)
        class _Resp:
            def __init__(self, lines: list[bytes]) -> None:
                self._lines = lines

            def __enter__(self):
                return iter(self._lines)

            def __exit__(self, *args):
                return False

        with mock.patch.object(
            gemini.urllib.request,
            "urlopen",
            return_value=_Resp([b'data: {"promptFeedback": {"blockReason": "SAFETY"}}\n']),
        ):
            chunks = gemini.call_stream("https://x/m:streamGenerateContent", "k", {})
        self.assertEqual(chunks, [blocked_chunk])

        with (
            mock.patch.object(
                gemini.urllib.request,
                "urlopen",
                return_value=_Resp(
                    [b'data: {"error": {"code": "INVALID_ARGUMENT", "message": "bad prompt"}}\n']
                ),
            ),
            self.assertRaises(ApiError) as cm,
        ):
            gemini.call_stream("https://x/m:streamGenerateContent", "k", {})
        self.assertEqual(cm.exception.status, 400)
        self.assertIn("bad prompt", cm.exception.message)

        # (c) null SSE payload, null one-piece payload, parts: null, usageMetadata: null
        with (
            mock.patch.object(gemini.urllib.request, "urlopen", return_value=_Resp([b"data: null\n"])),
            self.assertRaises(ApiError) as cm_null,
        ):
            gemini.call_stream("https://x/m:streamGenerateContent", "k", {})
        self.assertIn("unexpected SSE JSON payload type", cm_null.exception.message)

        class _OnePieceNull:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self) -> bytes:
                return b"null"

        with (
            mock.patch.object(gemini.urllib.request, "urlopen", return_value=_OnePieceNull()),
            self.assertRaises(ApiError) as cm_op,
        ):
            gemini.call("POST", "https://x/m:generateContent", "k", {})
        self.assertIn("unexpected JSON response type", cm_op.exception.message)

        null_parts = {
            "candidates": [{"content": {"parts": None}, "finishReason": "STOP"}],
            "usageMetadata": None,
        }
        merged_np = gemini.merge_chunks([null_parts])
        self.assertEqual(gemini.render(merged_np)[0], "\n")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "reviews/queue/briefs").mkdir(parents=True)
            (root / "reviews/queue/briefs/B1.md").write_text(
                "---\nmodel: gemini-2.5-flash\n---\nHi\n", encoding="utf-8"
            )
            resp_null_usage = {
                "candidates": [{"content": {"parts": [{"text": "Answer."}]}, "finishReason": "STOP"}],
                "usageMetadata": None,
                "modelVersion": "gemini-2.5-flash-001",
            }
            with mock.patch.object(gemini, "call", return_value=resp_null_usage):
                rc = brief.run_queue(root=root, environ={"GEMINI_API_KEY": "k"})
            self.assertEqual(rc, 0)
            self.assertTrue((root / "reviews/queue/answers/B1.md").is_file())

    def test_ag_rl_12_same_as_normalizes_paths_and_verifies_git_ref(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base_dir = Path(td)
            root = base_dir / "repo"
            outside = base_dir / "outside"
            outside.mkdir()
            (outside / "B1.md").write_text("---\nmodel: m1\n---\nHi\n", encoding="utf-8")
            (root / "reviews/queue/briefs").mkdir(parents=True)
            b1 = root / "reviews/queue/briefs/B1.md"
            b1.write_text("---\nmodel: m1\n---\nHi\n", encoding="utf-8")

            def git(*args: str) -> None:
                subprocess.run(
                    [
                        "git",
                        "-C",
                        str(root),
                        "-c",
                        "user.name=t",
                        "-c",
                        "user.email=t@example.invalid",
                        *args,
                    ],
                    check=True,
                    capture_output=True,
                )

            git("init", "-q", "-b", "main")
            git("add", "-A")
            git("commit", "-q", "-m", "init")

            self.assertTrue(brief.same_as(root, root / "reviews/../reviews/queue/briefs/B1.md", "HEAD"))
            self.assertFalse(brief.same_as(root, outside / "B1.md", "HEAD"))

            provider = _FakeOkProvider()
            rc = brief.run_queue(
                root=root,
                skip_same_as="nonexistent-ref",
                provider=provider,
                environ={"FAKE_KEY": "k"},
            )
            self.assertEqual(rc, 2)
            self.assertEqual(provider.send_calls, [])

    def test_same_as_marks_the_revision_as_an_operand(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            path = root / "example.md"
            path.write_bytes(b"example")
            with mock.patch.object(subprocess, "run") as run:
                run.return_value = subprocess.CompletedProcess([], 1)
                self.assertFalse(brief.same_as(root, path, "-draft"))
            command = run.call_args.args[0]
            self.assertEqual(command[-4:], ["cat-file", "--filters", "--end-of-options", "-draft:example.md"])

    def test_ag_rl_13_zero_byte_answer_precall_sha_and_concurrent_lock(self) -> None:
        ok_chunks = [{"candidates": [{"content": {"parts": [{"text": "OK"}]}, "finishReason": "STOP"}]}]
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            queue = root / "reviews/queue"
            (queue / "briefs").mkdir(parents=True)
            (queue / "answers").mkdir(parents=True)
            b1 = queue / "briefs/B1.md"
            original_text = "---\nmodel: m1\n---\nOriginal prompt\n"
            b1.write_text(original_text, encoding="utf-8", newline="\n")
            expected_sha = brief.sha256_bytes(original_text.encode("utf-8"))

            # (a) 0-byte answer file is still due
            (queue / "answers/B1.md").write_text("", encoding="utf-8")
            self.assertEqual(brief.due_briefs(queue, None), [b1])

            # (b) Mutating the brief during provider.send() still records pre-call brief_sha256
            def mutate_during_send(model, meta, prompt, attached, api_key):
                b1.write_text("---\nmodel: m1\n---\nTampered after send\n", encoding="utf-8")
                return ProviderResult(
                    chunks=ok_chunks,
                    request_body={},
                    text="OK\n",
                    summary={"finish_reason": "STOP"},
                    model_version="m1-v1",
                    usage={"totalTokenCount": 3},
                )

            rc = brief.run_queue(
                root=root,
                provider=_FakeOkProvider(on_send=mutate_during_send),
                environ={"FAKE_KEY": "k"},
            )
            self.assertEqual(rc, 0)
            ans_md = (queue / "answers/B1.md").read_text(encoding="utf-8")
            self.assertIn(f'brief_sha256: "{expected_sha}"', ans_md)

            # (c) Concurrent threads targeting the same queue serialize and send only once
            (queue / "answers/B1.md").unlink()
            calls = 0
            calls_lock = threading.Lock()

            def slow_send(model, meta, prompt, attached, api_key):
                nonlocal calls
                time.sleep(0.08)
                with calls_lock:
                    calls += 1
                return ProviderResult(
                    chunks=ok_chunks,
                    request_body={},
                    text="OK\n",
                    summary={"finish_reason": "STOP"},
                    model_version="m1-v1",
                    usage={"totalTokenCount": 3},
                )

            results: list[int] = []
            barrier = threading.Barrier(2)

            def worker() -> None:
                barrier.wait()
                results.append(
                    brief.run_queue(
                        root=root,
                        provider=_FakeOkProvider(on_send=slow_send),
                        environ={"FAKE_KEY": "k"},
                    )
                )

            t1 = threading.Thread(target=worker)
            t2 = threading.Thread(target=worker)
            t1.start()
            t2.start()
            t1.join()
            t2.join()
            self.assertEqual(results, [0, 0])
            self.assertEqual(calls, 1)

    def test_ag_rl_14_non_finite_and_negative_budget_rejected(self) -> None:
        self.assertIsNone(base.clamp_timeout(600.0, float("nan")))
        self.assertIsNone(base.clamp_timeout(600.0, float("-inf")))
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "reviews/queue/briefs").mkdir(parents=True)
            (root / "reviews/queue/briefs/B1.md").write_text("---\nmodel: m1\n---\nHi\n", encoding="utf-8")
            for bad_budget in (float("nan"), float("inf"), float("-inf"), -1.0):
                with self.subTest(budget=bad_budget):
                    provider = _FakeOkProvider()
                    self.assertEqual(
                        brief.run_queue(
                            root=root,
                            budget_minutes=bad_budget,
                            provider=provider,
                            environ={"FAKE_KEY": "k"},
                        ),
                        2,
                    )
                    self.assertEqual(
                        brief.run_direct_probe(
                            budget_minutes=bad_budget,
                            provider=provider,
                            environ={"FAKE_KEY": "k"},
                        ),
                        2,
                    )
                    self.assertEqual(provider.send_calls, [])
                    self.assertEqual(provider.probe_calls, 0)

    def test_ag_rl_15_fallback_validation_and_partial_preservation_on_brief_error(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            briefs = root / "reviews/queue/briefs"
            briefs.mkdir(parents=True)
            # Gemini brief with incompatible fallback thinking: off fails fast before any API call
            (briefs / "B1.md").write_text(
                "---\nmodel: gemini-2.5-flash\nfallback:\n  - gemini-3.0-pro\nthinking: off\n---\nHi\n",
                encoding="utf-8",
            )
            called = 0

            def unexpected_call(*args, **kwargs):
                nonlocal called
                called += 1
                raise AssertionError("should not be called")

            with mock.patch.object(gemini, "call", side_effect=unexpected_call):
                rc = brief.run_queue(root=root, environ={"GEMINI_API_KEY": "k"})
            self.assertEqual(rc, 2)
            self.assertEqual(called, 0)

            # Custom provider raising BriefError on fallback after partial primary failure saves partials
            (briefs / "B1.md").write_text(
                "---\nmodel: m1\nfallback:\n  - m2\n---\nHi\n",
                encoding="utf-8",
            )

            def primary_partial_then_brief_error(model, meta, prompt, attached, api_key):
                if model == "m1":
                    raise ApiError(503, "busy", partial=[{"partial": 1}])
                raise BriefError("m2 rejected option")

            rc2 = brief.run_queue(
                root=root,
                provider=_FakeOkProvider(on_send=primary_partial_then_brief_error),
                environ={"FAKE_KEY": "k"},
            )
            self.assertEqual(rc2, 2)
            failed_path = root / "reviews/queue/answers/B1.failed.json"
            self.assertTrue(failed_path.is_file())
            failed = json.loads(failed_path.read_text(encoding="utf-8"))
            self.assertFalse(failed["service_busy"])
            self.assertEqual(failed["partial_responses"][0]["chunks"], [{"partial": 1}])

    def test_ag_rl_16_lazy_api_key_for_brief_provider_override(self) -> None:
        class _AltProvider(_FakeOkProvider):
            name = "alt"
            api_key_env = "ALT_API_KEY"
            default_model_env = "ALT_MODEL"

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "reviews/queue/briefs").mkdir(parents=True)
            (root / "reviews/queue/briefs/B1.md").write_text(
                "---\nprovider: alt\nmodel: alt-1\n---\nHello\n",
                encoding="utf-8",
            )
            with mock.patch.dict(PROVIDERS, {"alt": _AltProvider}):
                rc = brief.run_queue(root=root, environ={"ALT_API_KEY": "secret"})
            self.assertEqual(rc, 0)
            self.assertTrue((root / "reviews/queue/answers/B1.md").is_file())

    def test_ag_rl_19_probe_table_escapes_pipes_and_newlines(self) -> None:
        listing = {
            "models": [
                {"name": "models/gemini-2.5-flash", "supportedGenerationMethods": ["generateContent"]},
            ]
        }
        provider = GeminiProvider("https://example.invalid")
        err = ApiError(400, "bad | pipe\nand newline")
        with mock.patch.object(gemini, "call", side_effect=[listing, err]):
            res = provider.probe({"mode": "probe"}, "k", log=[], sleep=lambda _s: None)
        data_rows = res.table.splitlines()[2:]
        self.assertEqual(len(data_rows), 1)
        self.assertIn("bad \\| pipe and newline", data_rows[0])

    def test_ag_rl_21_no_mkdir_on_invalid_root_or_missing_key_and_probe_clears_failed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base_dir = Path(td)
            missing_root = base_dir / "does_not_exist"
            rc = brief.run_queue(root=missing_root, environ={"GEMINI_API_KEY": "k"})
            self.assertEqual(rc, 2)
            self.assertFalse(missing_root.exists())

            valid_root = base_dir / "repo"
            (valid_root / "reviews/queue/briefs").mkdir(parents=True)
            (valid_root / "reviews/queue/briefs/B1.md").write_text(
                "---\nmodel: gemini-2.5-flash\n---\nHi\n", encoding="utf-8"
            )
            rc2 = brief.run_queue(root=valid_root, environ={})
            self.assertEqual(rc2, 2)
            self.assertFalse((valid_root / "reviews/queue/answers").exists())

            out_dir = base_dir / "probe-out"
            out_dir.mkdir()
            stale = out_dir / "P1.failed.json"
            stale.write_text('{"error": "old"}\n', encoding="utf-8")
            rc3 = brief.run_direct_probe(
                provider=_FakeOkProvider(),
                out_dir=out_dir,
                probe_id="P1",
                environ={"FAKE_KEY": "k"},
            )
            self.assertEqual(rc3, 0)
            self.assertFalse(stale.exists())
            self.assertTrue((out_dir / "P1.md").is_file())

    def test_ag_rl_22_gha_escaping_empty_note_and_attach_size_precheck(self) -> None:
        # (a) GitHub Actions annotation escaping
        out = io.StringIO()
        with redirect_stdout(out):
            brief.report_error(
                "bad 100%\n::add-mask::secret\r::error::spoofed",
                file=Path("a,b:c.md"),
                environ={"GITHUB_ACTIONS": "true"},
            )
        rendered = out.getvalue()
        self.assertEqual(len(rendered.splitlines()), 1)
        self.assertIn("file=a%2Cb%3Ac.md", rendered)
        self.assertIn("bad 100%25%0A::add-mask::secret%0D::error::spoofed", rendered)

        # (b) Empty unquoted note:
        meta, prompt = brief.parse_brief("---\nnote:\n---\nPrompt\n")
        self.assertEqual(meta["note"], "")
        self.assertEqual(prompt, "Prompt")
        meta_c, _ = brief.parse_brief("---\nnote: # comment only\n---\nPrompt\n")
        self.assertEqual(meta_c["note"], "")

        # (c) Size pre-check prevents reading oversized files into memory
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            big = root / "big.txt"
            big.write_bytes(b"a" * 5000)
            with (
                mock.patch.object(Path, "read_bytes", side_effect=AssertionError("should not read")),
                self.assertRaisesRegex(BriefError, "attach_max_chars"),
            ):
                brief.attachments(root, ["big.txt"], 100)


if __name__ == "__main__":
    unittest.main()
