"""Offline tests for the OpenAI-compatible provider."""

from __future__ import annotations

import json
import urllib.error
import email.message
import io
import unittest
from unittest import mock

from review_ledger.providers import (
    OpenAIProvider,
    PROVIDERS,
    ApiError,
    BriefError,
    get_provider,
)


def _http_error(code: int, body: str, headers: dict[str, str] | None = None) -> urllib.error.HTTPError:
    hdrs = email.message.Message()
    for k, v in (headers or {}).items():
        hdrs[k] = v
    return urllib.error.HTTPError(
        url="https://api.openai.com/v1/chat/completions",
        code=code,
        msg=f"HTTP {code}",
        hdrs=hdrs,
        fp=io.BytesIO(body.encode("utf-8")),
    )


class _FakeUrlopenResponse:
    def __init__(self, payload: bytes) -> None:
        self._payload = payload

    def __enter__(self) -> _FakeUrlopenResponse:
        return self

    def __exit__(self, *exc: object) -> bool:
        return False

    def read(self) -> bytes:
        return self._payload

    def __iter__(self):
        return iter(self._payload.splitlines(keepends=True))


class OpenAIProviderTests(unittest.TestCase):
    def test_registration_and_metadata(self) -> None:
        self.assertIn("openai", PROVIDERS)
        provider = get_provider("openai")
        self.assertIsInstance(provider, OpenAIProvider)
        self.assertEqual(provider.name, "openai")
        self.assertEqual(provider.api_key_env, "OPENAI_API_KEY")
        self.assertEqual(provider.default_model_env, "OPENAI_MODEL")
        self.assertEqual(provider.terms_url, "https://openai.com/policies/terms-of-use")

    @mock.patch("urllib.request.urlopen")
    def test_successful_send(self, mock_urlopen):
        payload = json.dumps(
            {
                "id": "chatcmpl-123",
                "object": "chat.completion",
                "created": 1700000000,
                "model": "gpt-4o-mini",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "All good!"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12},
            }
        ).encode("utf-8")
        mock_urlopen.return_value = _FakeUrlopenResponse(payload)
        provider = OpenAIProvider()
        result = provider.send(
            model="gpt-4o-mini",
            meta={"max_output_tokens": 100},
            prompt="Check this.",
            attached="",
            api_key="sk-fake",
            default_system="You are a helpful assistant.",
            log=[],
        )
        self.assertEqual(result.text, "All good!")
        self.assertEqual(result.model_version, "gpt-4o-mini")
        self.assertEqual(result.response_id, "chatcmpl-123")
        self.assertEqual(result.usage["total_tokens"], 12)
        self.assertEqual(result.completion, "complete")
        self.assertIsInstance(result.chunks, list)
        self.assertEqual(result.chunks[0]["message"].get("content"), "All good!")

    @mock.patch("urllib.request.urlopen")
    def test_error_with_retry_after(self, mock_urlopen):
        err_body = json.dumps({"error": {"message": "Rate limit exceeded"}})
        mock_urlopen.side_effect = _http_error(429, err_body, {"Retry-After": "5"})
        provider = OpenAIProvider()
        with self.assertRaises(ApiError) as cm:
            provider.send(
                model="gpt-4o-mini",
                meta={},
                prompt="test",
                attached="",
                api_key="sk-fake",
                default_system="system",
                log=[],
            )
        exc = cm.exception
        self.assertEqual(exc.status, 429)
        self.assertIn("Rate limit exceeded", exc.message)
        self.assertEqual(exc.retry_after, 5.0)

    @mock.patch("urllib.request.urlopen")
    def test_probe_models(self, mock_urlopen):
        payload = json.dumps(
            {
                "object": "list",
                "data": [
                    {"id": "gpt-4o-mini", "object": "model"},
                    {"id": "gpt-4o", "object": "model"},
                ],
            }
        ).encode("utf-8")
        mock_urlopen.return_value = _FakeUrlopenResponse(payload)
        provider = OpenAIProvider()
        probe = provider.probe(meta={}, api_key="sk-fake", log=[])
        self.assertIn("gpt-4o-mini", probe.table)
        self.assertIn("gpt-4o", probe.table)
        self.assertEqual(len(probe.models_listed), 2)
        self.assertEqual(probe.models_listed[0].get("id"), "gpt-4o-mini")

    def test_invalid_system_prompt(self):
        provider = OpenAIProvider()
        with self.assertRaises(BriefError):
            provider.send(
                model="gpt-4o-mini",
                meta={},
                prompt="test",
                attached="",
                api_key="sk-fake",
                default_system="   ",
                log=[],
            )
