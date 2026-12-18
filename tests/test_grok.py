"""Tests for review_ledger.providers.grok using synthetic fixtures only (no network access)."""

from __future__ import annotations

import email.message
import http.client
import io
import json
import subprocess
import sys
import tempfile
import unittest
import urllib.error
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from review_ledger import __version__, brief, cli, triage
from review_ledger.providers import (
    PROVIDERS,
    ApiError,
    BriefError,
    GrokProvider,
    base,
    get_provider,
    grok,
)

GROK_BRIEF = """---
id: G1
provider: grok
model: grok-4.7
thinking: high
attach:
  - data/a.txt
max_output_tokens: 1000
---
Audit data/a.txt.
"""

SUCCESS_RESPONSE = {
    "id": "resp_synthetic_001",
    "object": "response",
    "created_at": 1773775156,
    "status": "completed",
    "model": "grok-4.7",
    "output": [
        {
            "id": "rs_001",
            "type": "reasoning",
            "status": "completed",
            "summary": [
                {
                    "type": "summary_text",
                    "text": "Checked both lines of data/a.txt and confirmed no defects.",
                }
            ],
            "encrypted_content": "CIPHERTEXT_MUST_NOT_APPEAR_IN_MARKDOWN",
        },
        {
            "id": "msg_001",
            "type": "message",
            "role": "assistant",
            "status": "completed",
            "content": [
                {
                    "type": "output_text",
                    "text": "Both lines in `data/a.txt` look clean.",
                    "annotations": [],
                }
            ],
        },
    ],
    "usage": {
        "input_tokens": 120,
        "input_tokens_details": {"cached_tokens": 32},
        "output_tokens": 80,
        "output_tokens_details": {"reasoning_tokens": 50},
        "total_tokens": 200,
        "num_sources_used": 0,
        "num_server_side_tools_used": 0,
        "cost_in_usd_ticks": 12500000,
    },
    "incomplete_details": None,
    "error": None,
}

PLAIN_RESPONSE = {
    "id": "resp_synthetic_plain",
    "object": "response",
    "status": "completed",
    "model": "grok-4.6",
    "output": [
        {
            "id": "msg_plain",
            "type": "message",
            "role": "assistant",
            "status": "completed",
            "content": [{"type": "output_text", "text": "OK"}],
        }
    ],
    "usage": {"input_tokens": 10, "output_tokens": 2, "total_tokens": 12, "cost_in_usd_ticks": 500000},
}

CODE_EXEC_RESPONSE = {
    "id": "resp_synthetic_code",
    "object": "response",
    "status": "completed",
    "model": "grok-4.7",
    "output": [
        {
            "id": "ci_001",
            "type": "code_interpreter_call",
            "status": "completed",
            "code": "print(2**61 % 97)\n# ```fence test```",
            "outputs": [{"type": "logs", "logs": "44\n"}],
        },
        {
            "id": "msg_code",
            "type": "message",
            "role": "assistant",
            "status": "completed",
            "content": [{"type": "output_text", "text": "The result is 44."}],
        },
    ],
    "usage": {
        "input_tokens": 40,
        "output_tokens": 25,
        "total_tokens": 65,
        "num_server_side_tools_used": 1,
        "cost_in_usd_ticks": 52000000,
    },
}

MODELS_LIST = {
    "object": "list",
    "data": [
        {
            "id": "grok-4.6",
            "object": "model",
            "created": 1768003200,
            "owned_by": "xai",
            "context_length": 500000,
            "prompt_text_token_price": 20000,
        },
        {
            "id": "grok-4.7",
            "object": "model",
            "created": 1776556800,
            "owned_by": "xai",
            "context_length": 500000,
            "prompt_text_token_price": 20000,
            "capabilities": {"reasoning_effort": ["low", "medium", "high", "xhigh"]},
        },
        {
            "id": "grok-imagine-image",
            "object": "model",
            "created": 1769472000,
            "owned_by": "xai",
            "image_price": 200000000,
        },
        {
            "id": "grok-imagine-video",
            "object": "model",
            "created": 1769472000,
            "owned_by": "xai",
        },
    ],
}


def _http_error(code: int, body: str, headers: dict[str, str] | None = None) -> urllib.error.HTTPError:
    """Create a synthetic ``urllib.error.HTTPError`` for offline tests."""
    hdrs = email.message.Message()
    for k, v in (headers or {}).items():
        hdrs[k] = v
    return urllib.error.HTTPError(
        url="https://api.x.ai/v1/responses",
        code=code,
        msg=f"HTTP {code}",
        hdrs=hdrs,
        fp=io.BytesIO(body.encode("utf-8")),
    )


class _FakeUrlopenResponse:
    """Minimal context-manager stand-in for ``urllib.request.urlopen``."""

    def __init__(self, payload: bytes) -> None:
        self._payload = payload

    def __enter__(self) -> _FakeUrlopenResponse:
        return self

    def __exit__(self, *args: object) -> bool:
        return False

    def read(self) -> bytes:
        return self._payload

    def __iter__(self):
        return iter(self._payload.splitlines(keepends=True))


class GrokUnitTests(unittest.TestCase):
    """Unit tests for GrokProvider configuration, rendering, usage mapping, and error handling."""

    def test_registration_and_metadata(self) -> None:
        self.assertIn("grok", PROVIDERS)
        provider = get_provider("grok")
        self.assertIsInstance(provider, GrokProvider)
        self.assertEqual(provider.name, "grok")
        self.assertEqual(provider.api_key_env, "XAI_API_KEY")
        self.assertEqual(provider.default_model_env, "XAI_MODEL")
        self.assertEqual(provider.terms_url, "https://x.ai/legal/terms-of-service-enterprise")
        self.assertFalse(hasattr(grok, "DEFAULT_MODEL"))

    def test_reasoning_config_and_build_request(self) -> None:
        self.assertIsNone(grok.reasoning_config(None))
        self.assertEqual(grok.reasoning_config("off"), {"effort": "none"})
        self.assertEqual(grok.reasoning_config("none"), {"effort": "none"})
        self.assertEqual(grok.reasoning_config("low"), {"effort": "low"})
        self.assertEqual(grok.reasoning_config("medium"), {"effort": "medium"})
        self.assertEqual(grok.reasoning_config("high"), {"effort": "high"})
        self.assertEqual(grok.reasoning_config("xhigh"), {"effort": "xhigh"})

        for bad in ("", "minimal", "2048", "extreme"):
            with self.subTest(thinking=bad), self.assertRaises(BriefError):
                grok.reasoning_config(bad)

        body = grok.build_request(
            {
                "thinking": "medium",
                "temperature": 0.7,
                "max_output_tokens": 4096,
                "code_execution": True,
                "search": True,
            },
            "Review this.",
            "=== FILE a.py ===",
            model="grok-4.7",
            default_system="System prompt.",
        )
        self.assertEqual(body["model"], "grok-4.7")
        self.assertIs(body["store"], False)
        self.assertEqual(body["max_output_tokens"], 4096)
        self.assertEqual(body["temperature"], 0.7)
        self.assertEqual(body["reasoning"], {"effort": "medium"})
        self.assertEqual(body["tools"], [{"type": "code_interpreter"}, {"type": "web_search"}])
        self.assertEqual(body["include"], ["code_interpreter_call.outputs"])
        self.assertEqual(body["input"][0], {"role": "system", "content": "System prompt."})
        self.assertIn("--- Attached repository files ---", body["input"][1]["content"])

        # Default request omits reasoning and tools
        minimal = grok.build_request({}, "Hello.", "", model="grok-4.7", default_system="Sys.")
        self.assertNotIn("reasoning", minimal)
        self.assertNotIn("tools", minimal)
        self.assertNotIn("include", minimal)

        # url_context is explicitly rejected
        with self.assertRaisesRegex(BriefError, "url_context"):
            grok.build_request({"url_context": True}, "Hello.", "", model="grok-4.7", default_system="Sys.")

        # Invalid model ID rejected
        with self.assertRaises(BriefError):
            grok.build_request({}, "Hello.", "", model="../bad/model", default_system="Sys.")

    def test_render_text_reasoning_summary_and_usage(self) -> None:
        text, summary = grok.render(SUCCESS_RESPONSE)
        self.assertIn("## Reasoning summary", text)
        self.assertIn("Checked both lines of data/a.txt", text)
        self.assertIn("Both lines in `data/a.txt` look clean.", text)
        self.assertNotIn("CIPHERTEXT_MUST_NOT_APPEAR_IN_MARKDOWN", text)
        # Reasoning summary precedes answer text
        self.assertLess(text.index("## Reasoning summary"), text.index("Both lines in `data/a.txt`"))
        self.assertTrue(summary["has_reasoning_summary"])
        self.assertEqual(summary["finish_reason"], "completed")
        self.assertEqual(
            summary["usage"],
            {
                "input_tokens": 120,
                "output_tokens": 80,
                "total_tokens": 200,
                "cached_tokens": 32,
                "reasoning_tokens": 50,
                "num_sources_used": 0,
                "num_server_side_tools_used": 0,
                "cost_in_usd_ticks": 12500000,
                "cost_usd": 0.00125,
            },
        )

    def test_render_plain_without_reasoning_summary(self) -> None:
        text, summary = grok.render(PLAIN_RESPONSE)
        self.assertEqual(text, "OK\n")
        self.assertFalse(summary["has_reasoning_summary"])
        self.assertEqual(summary["usage"]["total_tokens"], 12)
        self.assertEqual(summary["usage"]["cost_usd"], 5e-05)

    def test_render_code_interpreter_with_nested_backticks(self) -> None:
        text, summary = grok.render(CODE_EXEC_RESPONSE)
        self.assertTrue(summary["code_execution_ran"])
        self.assertIn("````python\nprint(2**61 % 97)\n# ```fence test```\n````", text)
        self.assertIn("Code execution result:\n```text\n44\n\n```", text)
        self.assertIn("The result is 44.", text)

    def test_render_triage_compatibility_with_reasoning_summary(self) -> None:
        """A Grok answer with reasoning summary + trailing findings JSON passes triage.expect_answer."""
        findings = {
            "schema": triage.FINDINGS_SCHEMA,
            "review_id": "G1",
            "reader": "grok-4.7",
            "subject": {"commit": "a1b2c3d4e5f60", "files": ["data/a.txt"]},
            "findings": [],
        }
        resp = {
            **SUCCESS_RESPONSE,
            "output": [
                SUCCESS_RESPONSE["output"][0],
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [
                        {
                            "type": "output_text",
                            "text": f"Summary of review.\n\n```json\n{json.dumps(findings, indent=2)}\n```",
                        }
                    ],
                },
            ],
        }
        text, summary = grok.render(resp)
        self.assertTrue(summary["has_reasoning_summary"])
        with tempfile.TemporaryDirectory() as td:
            md_path = Path(td) / "G1.md"
            md_path.write_text(text, encoding="utf-8")
            doc, _sha = triage.expect_answer(md_path, "G1", "a1b2c3d")
            self.assertEqual(doc["review_id"], "G1")

    def test_render_refusal_and_empty_outputs(self) -> None:
        refusal_resp = {
            "id": "resp_refusal",
            "status": "completed",
            "model": "grok-4.7",
            "output": [
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "refusal", "refusal": "I cannot comply with that request."}],
                }
            ],
            "usage": {"input_tokens": 10, "output_tokens": 8, "total_tokens": 18},
        }
        text, summary = grok.render(refusal_resp)
        self.assertEqual(text, "")
        self.assertEqual(summary["finish_reason"], "refusal")
        self.assertEqual(summary["refusal"], "I cannot comply with that request.")

        # Reasoning-only truncation (no assistant output_text) is treated as empty
        reasoning_only = {
            "id": "resp_trunc",
            "status": "incomplete",
            "incomplete_details": {"reason": "max_output_tokens"},
            "model": "grok-4.7",
            "output": [
                {
                    "type": "reasoning",
                    "summary": [{"type": "summary_text", "text": "Still thinking..."}],
                }
            ],
        }
        text2, summary2 = grok.render(reasoning_only)
        self.assertEqual(text2, "")
        self.assertEqual(summary2["finish_reason"], "max_output_tokens")
        self.assertFalse(summary2["has_reasoning_summary"])

        # Completely empty output array
        text3, summary3 = grok.render({"id": "resp_empty", "status": "completed", "output": []})
        self.assertEqual(text3, "")
        self.assertEqual(summary3["finish_reason"], "completed")

    def test_extract_usage_fallback_field_names_and_bool_guard(self) -> None:
        resp = {
            "usage": {
                "prompt_tokens": 32,
                "completion_tokens": 9,
                "prompt_tokens_details": {"cached_tokens": 8},
                "completion_tokens_details": {"reasoning_tokens": 110},
                "cost_in_usd_ticks": True,  # bool must not be accepted as int
            }
        }
        usage = grok.extract_usage(resp)
        self.assertEqual(
            usage,
            {
                "input_tokens": 32,
                "output_tokens": 9,
                "total_tokens": 41,
                "cached_tokens": 8,
                "reasoning_tokens": 110,
            },
        )

    def test_call_malformed_json_and_non_object_json(self) -> None:
        with (
            mock.patch.object(
                grok.urllib.request,
                "urlopen",
                return_value=_FakeUrlopenResponse(b"{not valid json"),
            ),
            self.assertRaises(ApiError) as cm,
        ):
            grok.call("POST", "https://api.x.ai/v1/responses", "xai-key", {"model": "grok-4.7"})
        self.assertEqual(cm.exception.status, 0)
        self.assertIn("malformed JSON response", cm.exception.message)

        with (
            mock.patch.object(
                grok.urllib.request,
                "urlopen",
                return_value=_FakeUrlopenResponse(b"[1, 2, 3]"),
            ),
            self.assertRaises(ApiError) as cm2,
        ):
            grok.call("POST", "https://api.x.ai/v1/responses", "xai-key", {"model": "grok-4.7"})
        self.assertEqual(cm2.exception.status, 0)
        self.assertIn("unexpected JSON response type: list", cm2.exception.message)

    def test_call_stream_parses_events_and_preserves_partials(self) -> None:
        sse = (
            b"event: response.created\n"
            b'data: {"type":"response.created","response":'
            b'{"id":"r1","model":"grok-4.7","status":"in_progress","output":[]}}\n\n'
            b"event: response.reasoning_summary_text.delta\n"
            b'data: {"type":"response.reasoning_summary_text.delta","delta":"Step 1. "}\n\n'
            b"event: response.reasoning_summary_text.delta\n"
            b'data: {"type":"response.reasoning_summary_text.delta","delta":"Step 2."}\n\n'
            b"event: response.output_text.delta\n"
            b'data: {"type":"response.output_text.delta","delta":"Final "}\n\n'
            b"event: response.output_text.delta\n"
            b'data: {"type":"response.output_text.delta","delta":"answer."}\n\n'
            b"event: response.completed\n"
            b'data: {"type":"response.completed","response":{"id":"r1","status":"completed",'
            b'"usage":{"input_tokens":50,"output_tokens":10,"total_tokens":60,'
            b'"cost_in_usd_ticks":1000000}}}\n\n'
        )
        captured_req: list[urllib.request.Request] = []

        def fake_urlopen(req: urllib.request.Request, timeout: float = 0.0):
            captured_req.append(req)
            return _FakeUrlopenResponse(sse)

        with mock.patch.object(grok.urllib.request, "urlopen", side_effect=fake_urlopen):
            events = grok.call_stream("https://api.x.ai/v1/responses", "xai-secret", {"model": "grok-4.7"})
        self.assertEqual(len(events), 6)
        self.assertEqual(captured_req[0].get_header("Authorization"), "Bearer xai-secret")
        self.assertEqual(captured_req[0].get_header("User-agent"), f"review-ledger/{__version__}")
        self.assertTrue(json.loads(captured_req[0].data.decode("utf-8"))["stream"])  # type: ignore[union-attr]
        merged = grok.merge_chunks(events)
        text, summary = grok.render(merged)
        self.assertIn("## Reasoning summary\n\nStep 1. Step 2.", text)
        self.assertIn("Final answer.", text)
        self.assertEqual(merged["model"], "grok-4.7")
        self.assertEqual(summary["usage"]["cost_usd"], 0.0001)

        # Mid-stream malformed JSON preserves earlier events
        broken_sse = (
            b'data: {"type":"response.created","response":{"id":"r2","model":"grok-4.7"}}\n'
            b"data: {broken\n"
        )
        with (
            mock.patch.object(grok.urllib.request, "urlopen", return_value=_FakeUrlopenResponse(broken_sse)),
            self.assertRaises(ApiError) as cm_broken,
        ):
            grok.call_stream("https://api.x.ai/v1/responses", "k", {"model": "grok-4.7"})
        self.assertEqual(cm_broken.exception.status, 0)
        self.assertEqual(len(cm_broken.exception.partial or []), 1)

        # Mid-stream error event surfaces status and partial chunks
        err_sse = (
            b'data: {"type":"response.created","response":{"id":"r3","model":"grok-4.7"}}\n'
            b'data: {"type":"error","error":{"code":"server_error","status":503,"message":"overloaded"}}\n'
        )
        with (
            mock.patch.object(grok.urllib.request, "urlopen", return_value=_FakeUrlopenResponse(err_sse)),
            self.assertRaises(ApiError) as cm_err,
        ):
            grok.call_stream("https://api.x.ai/v1/responses", "k", {"model": "grok-4.7"})
        self.assertEqual(cm_err.exception.status, 503)
        self.assertEqual(len(cm_err.exception.partial or []), 1)

        # Stream ending without response.completed raises ApiError(0, partial=...)
        unfinished_sse = b'data: {"type":"response.created","response":{"id":"r4","model":"grok-4.7"}}\n'
        with (
            mock.patch.object(
                grok.urllib.request, "urlopen", return_value=_FakeUrlopenResponse(unfinished_sse)
            ),
            self.assertRaises(ApiError) as cm_unfin,
        ):
            grok.call_stream("https://api.x.ai/v1/responses", "k", {"model": "grok-4.7"})
        self.assertEqual(cm_unfin.exception.status, 0)
        self.assertEqual(len(cm_unfin.exception.partial or []), 1)


class GrokQueueTests(unittest.TestCase):
    """End-to-end offline tests of Grok through brief.run_queue and brief.run_direct_probe."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "repository"
        self.policy = Path(self.tmp.name) / "policy.json"
        self.policy.write_text('{"attachments":["data/a.txt"]}', encoding="utf-8")
        (self.root / "data").mkdir(parents=True)
        (self.root / "data" / "a.txt").write_text("line one\nline two\n", encoding="utf-8")
        self.queue = self.root / "reviews" / "queue"
        (self.queue / "briefs").mkdir(parents=True)
        (self.queue / "briefs" / "G1.md").write_text(GROK_BRIEF, encoding="utf-8")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _run_with_urlopen(
        self,
        side_effects: list[object],
        *extra: str,
        env: dict[str, str] | None = None,
    ) -> tuple[int, list[urllib.request.Request], list[float]]:
        requests_seen: list[urllib.request.Request] = []
        sleeps: list[float] = []
        it = iter(side_effects)

        def fake_urlopen(req: urllib.request.Request, timeout: float = 0.0):
            requests_seen.append(req)
            nxt = next(it)
            if isinstance(nxt, BaseException):
                raise nxt
            if isinstance(nxt, bytes):
                return _FakeUrlopenResponse(nxt)
            return _FakeUrlopenResponse(json.dumps(nxt).encode("utf-8"))

        environ = {"XAI_API_KEY": "xai-test-secret"}
        if env is not None:
            environ.update(env)

        real_run_queue = brief.run_queue

        def run_queue_with_sleep(*args: object, **kwargs: object) -> int:
            kwargs.setdefault("sleep", sleeps.append)
            return real_run_queue(*args, **kwargs)  # type: ignore[arg-type]

        with (
            mock.patch.object(grok.urllib.request, "urlopen", side_effect=fake_urlopen),
            mock.patch.object(brief, "run_queue", side_effect=run_queue_with_sleep),
            mock.patch.dict("os.environ", environ, clear=True),
        ):
            rc = brief.main(["run", "--root", str(self.root), "--policy", str(self.policy), *extra])
        return rc, requests_seen, sleeps

    def test_success_writes_canonical_response_and_rendered_markdown(self) -> None:
        out = io.StringIO()
        with redirect_stdout(out):
            rc, reqs, _ = self._run_with_urlopen([SUCCESS_RESPONSE])
        self.assertEqual(rc, 0)
        self.assertEqual(len(reqs), 1)
        self.assertEqual(reqs[0].full_url, "https://api.x.ai/v1/responses")
        self.assertEqual(reqs[0].get_method(), "POST")
        self.assertEqual(reqs[0].get_header("Authorization"), "Bearer xai-test-secret")
        sent_body = json.loads(reqs[0].data.decode("utf-8"))  # type: ignore[union-attr]
        self.assertEqual(sent_body["model"], "grok-4.7")
        self.assertEqual(sent_body["reasoning"], {"effort": "high"})
        self.assertIs(sent_body["store"], False)
        self.assertIn("=== FILE data/a.txt", sent_body["input"][1]["content"])

        ans = (self.queue / "answers" / "G1.md").read_text(encoding="utf-8")
        raw = (self.queue / "answers" / "G1.response.json").read_text(encoding="utf-8")
        self.assertEqual(json.loads(raw), [SUCCESS_RESPONSE])
        self.assertIn('provider: "grok"', ans)
        self.assertIn('model_version: "grok-4.7"', ans)
        self.assertIn('response_id: "resp_synthetic_001"', ans)
        self.assertIn('"cost_usd": 0.00125', ans)
        self.assertIn('"reasoning_tokens": 50', ans)
        self.assertIn("## Reasoning summary", ans)
        self.assertIn("Both lines in `data/a.txt` look clean.", ans)
        self.assertNotIn("CIPHERTEXT_MUST_NOT_APPEAR_IN_MARKDOWN", ans)
        self.assertIn("CIPHERTEXT_MUST_NOT_APPEAR_IN_MARKDOWN", raw)
        self.assertNotIn("xai-test-secret", ans + raw)
        self.assertIn("200 tokens, $0.001250", out.getvalue())

    def test_429_then_success_honors_retry_after(self) -> None:
        rate_err = _http_error(
            429,
            json.dumps({"error": {"message": "Rate limit exceeded", "type": "rate_limit_error"}}),
            headers={"Retry-After": "2"},
        )
        rc, reqs, sleeps = self._run_with_urlopen([rate_err, SUCCESS_RESPONSE])
        self.assertEqual(rc, 0)
        self.assertEqual(len(reqs), 2)
        self.assertEqual(sleeps, [2.0])
        ans = (self.queue / "answers" / "G1.md").read_text(encoding="utf-8")
        self.assertIn('"status": 429', ans)
        self.assertIn('"status": 200', ans)

    def test_429_retry_sleep_recording_ignores_slow_git_subprocess(self) -> None:
        rate_err = _http_error(
            429,
            json.dumps({"error": {"message": "Rate limit exceeded", "type": "rate_limit_error"}}),
            headers={"Retry-After": "2"},
        )
        real_run = subprocess.run
        git_calls = 0

        def slow_git_run(
            cmd: list[str], *args: object, **kwargs: object
        ) -> subprocess.CompletedProcess[bytes]:
            nonlocal git_calls
            if cmd and cmd[0] == "git":
                git_calls += 1
                return real_run(
                    [
                        sys.executable,
                        "-c",
                        "import os, time; os.close(1); os.close(2); time.sleep(0.05); raise SystemExit(1)",
                    ],
                    *args,  # type: ignore[arg-type]
                    **kwargs,  # type: ignore[arg-type]
                )
            return real_run(cmd, *args, **kwargs)  # type: ignore[arg-type]

        with mock.patch.object(brief.subprocess, "run", side_effect=slow_git_run):
            rc, reqs, sleeps = self._run_with_urlopen([rate_err, SUCCESS_RESPONSE])

        self.assertGreaterEqual(git_calls, 1)
        self.assertEqual(rc, 0)
        self.assertEqual(len(reqs), 2)
        self.assertEqual(sleeps, [2.0])

    def test_503_retry_then_busy(self) -> None:
        errs = [
            _http_error(503, json.dumps({"error": {"message": "Service temporarily unavailable"}}))
            for _ in range(base.MAX_TRIES)
        ]
        rc, reqs, sleeps = self._run_with_urlopen(errs)
        self.assertEqual(rc, brief.BUSY)
        self.assertEqual(len(reqs), base.MAX_TRIES)
        self.assertEqual(len(sleeps), base.MAX_TRIES - 1)
        failed = json.loads((self.queue / "answers" / "G1.failed.json").read_text(encoding="utf-8"))
        self.assertTrue(failed["service_busy"])
        self.assertEqual(failed["provider"], "grok")

    def test_401_unauthorized_does_not_retry_or_fallback(self) -> None:
        brief_with_fb = GROK_BRIEF.replace(
            "max_output_tokens: 1000\n",
            "max_output_tokens: 1000\nfallback:\n  - grok-4.6\n",
        )
        (self.queue / "briefs" / "G1.md").write_text(brief_with_fb, encoding="utf-8")
        auth_err = _http_error(
            401,
            json.dumps(
                {"error": "Incorrect API key provided", "code": "Client specified an invalid argument"}
            ),
        )
        rc, reqs, sleeps = self._run_with_urlopen([auth_err])
        self.assertEqual(rc, 1)
        self.assertEqual(len(reqs), 1)
        self.assertEqual(sleeps, [])
        failed = json.loads((self.queue / "answers" / "G1.failed.json").read_text(encoding="utf-8"))
        self.assertFalse(failed["service_busy"])
        self.assertIn("401", failed["error"])
        self.assertIn("Incorrect API key provided", failed["error"])
        self.assertNotIn("xai-test-secret", json.dumps(failed))
        self.assertFalse((self.queue / "answers" / "G1.md").exists())

    def test_malformed_json_response_fails_cleanly(self) -> None:
        rc, reqs, _ = self._run_with_urlopen([b'{"id": "trunc'])
        self.assertEqual(rc, 1)
        self.assertEqual(len(reqs), 1)
        failed = json.loads((self.queue / "answers" / "G1.failed.json").read_text(encoding="utf-8"))
        self.assertIn("malformed JSON response", failed["error"])
        self.assertFalse((self.queue / "answers" / "G1.md").exists())

    def test_refusal_and_empty_output_fail_and_preserve_raw(self) -> None:
        refusal = {
            "id": "resp_ref",
            "status": "completed",
            "model": "grok-4.7",
            "output": [
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "refusal", "refusal": "Policy refusal"}],
                }
            ],
        }
        rc, _, _ = self._run_with_urlopen([refusal])
        self.assertEqual(rc, 1)
        failed = json.loads((self.queue / "answers" / "G1.failed.json").read_text(encoding="utf-8"))
        self.assertEqual(failed["error"], "blocked: refusal: Policy refusal")
        self.assertEqual(failed["empty_responses"][0]["response"], [refusal])
        self.assertFalse((self.queue / "answers" / "G1.md").exists())

        # Empty output array also fails
        empty = {"id": "resp_empty", "status": "completed", "model": "grok-4.7", "output": []}
        rc2, _, _ = self._run_with_urlopen([empty])
        self.assertEqual(rc2, 1)
        failed2 = json.loads((self.queue / "answers" / "G1.failed.json").read_text(encoding="utf-8"))
        self.assertEqual(failed2["error"], "empty answer (finish reason completed)")

    def test_reasoning_400_retries_once_without_reasoning(self) -> None:
        bad_reasoning = _http_error(
            400,
            json.dumps({"error": {"message": "Parameter 'reasoning' is not supported for this model"}}),
        )
        rc, reqs, _ = self._run_with_urlopen([bad_reasoning, PLAIN_RESPONSE])
        self.assertEqual(rc, 0)
        self.assertEqual(len(reqs), 2)
        first_body = json.loads(reqs[0].data.decode("utf-8"))  # type: ignore[union-attr]
        second_body = json.loads(reqs[1].data.decode("utf-8"))  # type: ignore[union-attr]
        self.assertIn("reasoning", first_body)
        self.assertNotIn("reasoning", second_body)
        ans = (self.queue / "answers" / "G1.md").read_text(encoding="utf-8")
        self.assertIn("thinking_config_dropped: true", ans)

    def test_model_precedence_with_xai_model_and_config_json(self) -> None:
        no_model_brief = "---\nid: G1\nprovider: grok\n---\nHello.\n"
        (self.queue / "briefs" / "G1.md").write_text(no_model_brief, encoding="utf-8")

        # 1. Missing model everywhere -> exit 2
        rc, reqs, _ = self._run_with_urlopen([])
        self.assertEqual(rc, 2)
        self.assertEqual(reqs, [])

        # 2. XAI_MODEL env var resolves
        rc, reqs, _ = self._run_with_urlopen([PLAIN_RESPONSE], env={"XAI_MODEL": "grok-4.6"})
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(reqs[0].data.decode("utf-8"))["model"], "grok-4.6")  # type: ignore[union-attr]

        # 3. REVIEW_LEDGER_MODEL beats XAI_MODEL
        (self.queue / "answers" / "G1.md").unlink()
        rc, reqs, _ = self._run_with_urlopen(
            [PLAIN_RESPONSE],
            env={"XAI_MODEL": "grok-4.6", "REVIEW_LEDGER_MODEL": "grok-4.7"},
        )
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(reqs[0].data.decode("utf-8"))["model"], "grok-4.7")  # type: ignore[union-attr]

        # 4. config.json with provider: grok resolves model and provider without brief provider/model
        (self.queue / "answers" / "G1.md").unlink()
        (self.queue / "briefs" / "G1.md").write_text("---\nid: G1\n---\nHello.\n", encoding="utf-8")
        (self.queue / "config.json").write_text(
            json.dumps({"provider": "grok", "model": "grok-4.7", "fallback": ["grok-4.6"]}),
            encoding="utf-8",
        )
        rc, reqs, _ = self._run_with_urlopen([PLAIN_RESPONSE])
        self.assertEqual(rc, 0)
        self.assertEqual(reqs[0].full_url, "https://api.x.ai/v1/responses")
        self.assertEqual(json.loads(reqs[0].data.decode("utf-8"))["model"], "grok-4.7")  # type: ignore[union-attr]

        # 5. A changed brief needs a key for a new send.
        (self.queue / "briefs" / "G1.md").write_text("---\nid: G1\n---\nNew prompt.\n", encoding="utf-8")
        rc, reqs, _ = self._run_with_urlopen([], env={"XAI_API_KEY": ""})
        self.assertEqual(rc, 2)
        self.assertEqual(reqs, [])

    def test_probe_with_fake_models_list_and_direct_cli(self) -> None:
        (self.queue / "briefs" / "G1.md").unlink()
        (self.queue / "briefs" / "PG1.md").write_text(
            "---\nprovider: grok\nmode: probe\n---\n",
            encoding="utf-8",
        )

        rate_err = _http_error(429, json.dumps({"error": {"message": "quota | limit\nreached"}}))
        rc, reqs, _ = self._run_with_urlopen([MODELS_LIST, PLAIN_RESPONSE, CODE_EXEC_RESPONSE, rate_err])
        self.assertEqual(rc, 0)
        # First call is GET /v1/models; then grok-4.7 plain + code_interpreter; then grok-4.6 plain (429).
        # Image/video models are excluded from probing.
        self.assertEqual(len(reqs), 4)
        self.assertEqual((reqs[0].get_method(), reqs[0].full_url), ("GET", "https://api.x.ai/v1/models"))
        self.assertEqual(reqs[0].get_header("Authorization"), "Bearer xai-test-secret")
        body_plain_1 = json.loads(reqs[1].data.decode("utf-8"))  # type: ignore[union-attr]
        body_code_1 = json.loads(reqs[2].data.decode("utf-8"))  # type: ignore[union-attr]
        body_plain_2 = json.loads(reqs[3].data.decode("utf-8"))  # type: ignore[union-attr]
        self.assertEqual(body_plain_1["model"], "grok-4.7")
        self.assertNotIn("tools", body_plain_1)
        self.assertIs(body_plain_1["store"], False)
        self.assertEqual(body_code_1["model"], "grok-4.7")
        self.assertEqual(body_code_1["tools"], [{"type": "code_interpreter"}])
        self.assertEqual(body_plain_2["model"], "grok-4.6")

        md = (self.queue / "answers" / "PG1.md").read_text(encoding="utf-8")
        raw = json.loads((self.queue / "answers" / "PG1.response.json").read_text(encoding="utf-8"))
        self.assertEqual(raw["provider"], "grok")
        self.assertEqual(len(raw["models_listed"]), 4)
        self.assertIn("| grok-4.7 | 200 | 0.0 | 200 | True | True | 65 |", md)
        self.assertIn(r"| grok-4.6 | 429 | 0.0 |  |  |  |  |  | quota \| limit reached |", md)
        self.assertNotIn("xai-test-secret", md + json.dumps(raw))

        # Direct CLI probe with --provider grok --out-dir
        out_dir = self.root / "probe-out"
        it = iter([MODELS_LIST, PLAIN_RESPONSE, CODE_EXEC_RESPONSE, PLAIN_RESPONSE, CODE_EXEC_RESPONSE])

        def fake_cli_urlopen(req: urllib.request.Request, timeout: float = 0.0) -> _FakeUrlopenResponse:
            return _FakeUrlopenResponse(json.dumps(next(it)).encode("utf-8"))

        real_run_direct_probe = brief.run_direct_probe

        def run_direct_probe_no_sleep(*args: object, **kwargs: object) -> int:
            kwargs.setdefault("sleep", lambda _s: None)
            return real_run_direct_probe(*args, **kwargs)  # type: ignore[arg-type]

        output = io.StringIO()
        with (
            redirect_stdout(output),
            mock.patch.object(grok.urllib.request, "urlopen", side_effect=fake_cli_urlopen),
            mock.patch.object(brief, "run_direct_probe", side_effect=run_direct_probe_no_sleep),
            mock.patch.dict("os.environ", {"XAI_API_KEY": "xai-test-secret"}, clear=True),
        ):
            cli_rc = cli.main(
                ["brief", "probe", "--provider", "grok", "--out-dir", str(out_dir), "--id", "GP1", "--json"]
            )
        self.assertEqual(cli_rc, 0)
        self.assertTrue((out_dir / "GP1.md").is_file())
        self.assertEqual(output.getvalue(), (out_dir / "GP1.response.json").read_text(encoding="utf-8"))
        self.assertEqual(json.loads(output.getvalue())["provider"], "grok")
        self.assertNotIn("xai-test-secret", output.getvalue())

    def test_probe_malformed_models_list_and_budget_exhaustion(self) -> None:
        (self.queue / "briefs" / "G1.md").unlink()
        (self.queue / "briefs" / "PG1.md").write_text(
            "---\nprovider: grok\nmode: probe\n---\n",
            encoding="utf-8",
        )

        # Missing 'data' key in /v1/models response
        rc, _, _ = self._run_with_urlopen([{"unexpected": True}])
        self.assertEqual(rc, 1)
        failed = json.loads((self.queue / "answers" / "PG1.failed.json").read_text(encoding="utf-8"))
        self.assertIn("missing 'data' list", failed["error"])

        # Budget exhausted before model 1 -> BUSY (exit 3), no PG1.md written
        with (
            mock.patch.object(base, "clamp_timeout", return_value=60.0),
            mock.patch.object(grok, "clamp_timeout", return_value=None),
        ):
            rc_budget, _, _ = self._run_with_urlopen([MODELS_LIST])
        self.assertEqual(rc_budget, brief.BUSY)
        self.assertFalse((self.queue / "answers" / "PG1.md").exists())

    def test_incomplete_read_is_recorded_without_retry(self) -> None:
        rc, reqs, sleeps = self._run_with_urlopen([http.client.IncompleteRead(b"", 10)])
        self.assertEqual(rc, brief.BUSY)
        self.assertEqual(len(reqs), 1)
        self.assertEqual(sleeps, [])

    def test_streamed_queue_brief_and_fallback_after_content_filter(self) -> None:
        streamed = GROK_BRIEF.replace("thinking: high\n", "thinking: high\nstream: true\n")
        (self.queue / "briefs" / "G1.md").write_text(streamed, encoding="utf-8")
        sse = (
            b'data: {"type":"response.created","response":'
            b'{"id":"rs1","model":"grok-4.7","status":"in_progress"}}\n'
            b'data: {"type":"response.output_text.delta","delta":"Streamed ok."}\n'
            b'data: {"type":"response.completed","response":{"id":"rs1","status":"completed",'
            b'"usage":{"input_tokens":10,"output_tokens":3,"total_tokens":13,"cost_in_usd_ticks":200000}}}\n'
        )
        rc, _, _ = self._run_with_urlopen([sse])
        self.assertEqual(rc, 0)
        ans = (self.queue / "answers" / "G1.md").read_text(encoding="utf-8")
        self.assertIn('transport: "streamed"', ans)
        self.assertIn("chunks: 3", ans)
        self.assertIn("Streamed ok.", ans)

        # Fallback after content_filter block on primary model
        (self.queue / "answers" / "G1.md").unlink()
        with_fb = GROK_BRIEF.replace(
            "max_output_tokens: 1000\n",
            "max_output_tokens: 1000\nfallback:\n  - grok-4.6\n",
        )
        (self.queue / "briefs" / "G1.md").write_text(with_fb, encoding="utf-8")
        filtered = {
            "id": "resp_cf",
            "status": "incomplete",
            "incomplete_details": {"reason": "content_filter"},
            "model": "grok-4.7",
            "output": [],
        }
        rc_fb, reqs_fb, _ = self._run_with_urlopen([filtered, PLAIN_RESPONSE])
        self.assertEqual(rc_fb, 0)
        self.assertEqual(len(reqs_fb), 2)
        ans_fb = (self.queue / "answers" / "G1.md").read_text(encoding="utf-8")
        self.assertIn('model_requested: "grok-4.6"', ans_fb)
        self.assertIn("fallback_used: true", ans_fb)

    def test_invalid_grok_thinking_rejected_before_network_call(self) -> None:
        bad_brief = GROK_BRIEF.replace("thinking: high\n", "thinking: 2048\n")
        (self.queue / "briefs" / "G1.md").write_text(bad_brief, encoding="utf-8")
        rc, reqs, _ = self._run_with_urlopen([])
        self.assertEqual(rc, 2)
        self.assertEqual(reqs, [])

    def test_retry_after_http_date_and_plain_text_error_body(self) -> None:
        err = _http_error(502, "<html>502 Bad Gateway</html>", headers={"Retry-After": "3.5"})
        api_err = grok.http_error(err)
        self.assertEqual(api_err.status, 502)
        self.assertEqual(api_err.retry_after, 3.5)
        self.assertIn("502 Bad Gateway", api_err.message)
        # HTTP-date in the past clamps cleanly to 0.0
        self.assertEqual(grok._parse_retry_after_header("Wed, 21 Oct 2015 07:28:00 GMT"), 0.0)


if __name__ == "__main__":
    unittest.main()
