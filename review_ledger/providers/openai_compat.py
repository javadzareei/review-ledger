"""OpenAI-compatible REST transport for review-ledger (standard library only).

Provider terms: https://openai.com/policies/terms-of-use
API credentials are read from OPENAI_API_KEY and are never printed or written to disk.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from collections.abc import Callable
from typing import Any

from review_ledger.providers.base import (
    MIN_REQUEST_TIMEOUT,
    ApiError,
    BriefError,
    ProbeResult,
    ProviderResult,
    utc_now,
)


def _parse_retry_after_header(value: str | None) -> float | None:
    """Parse an HTTP Retry-After header (delta-seconds or HTTP-date) into seconds."""
    if not value or not isinstance(value, str):
        return None
    stripped = value.strip()
    if not stripped:
        return None
    try:
        secs = float(stripped)
        if secs >= 0 and secs == secs:
            return secs
    except ValueError:
        pass
    try:
        import email.utils
        when = email.utils.parsedate_to_datetime(stripped)
    except Exception:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=__import__("datetime").timezone.utc)
    return max(0.0, (when - __import__("datetime").datetime.now(__import__("datetime").timezone.utc)).total_seconds())


class OpenAIProvider:
    """Minimal OpenAI-compatible provider."""

    name: str = "openai"
    api_key_env: str = "OPENAI_API_KEY"
    default_model_env: str = "OPENAI_MODEL"
    terms_url: str = "https://openai.com/policies/terms-of-use"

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
        system_prompt = meta.get("system", default_system)
        if not isinstance(system_prompt, str) or not system_prompt.strip():
            raise BriefError("system prompt must be a non-empty string")
        user_content = prompt if not attached else f"{prompt}\n\n--- Attached repository files ---\n\n{attached}"
        body: dict[str, Any] = {
            "model": model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_content},
            ],
            "stream": False,
        }
        if "max_output_tokens" in meta:
            body["max_tokens"] = meta["max_output_tokens"]
        if "temperature" in meta:
            body["temperature"] = meta["temperature"]

        base = meta.get("openai_base_url", "https://api.openai.com")
        url = f"{base.rstrip('/')}/v1/chat/completions"
        data = json.dumps(body).encode("utf-8")
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "User-Agent": "review-ledger/0.1.1",
        }
        request = urllib.request.Request(url, data=data, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=MIN_REQUEST_TIMEOUT) as resp:
                raw = resp.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            try:
                payload = exc.read().decode("utf-8")
                parsed = json.loads(payload)
                message = parsed.get("error", {}).get("message", exc.reason)
            except Exception:
                message = exc.reason
            retry_after = _parse_retry_after_header(exc.headers.get("Retry-After"))
            raise ApiError(exc.code, message, retry_after=retry_after) from None
        except urllib.error.URLError as exc:
            raise ApiError(0, str(exc.reason)) from None

        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ApiError(0, f"invalid JSON response: {exc}") from None

        choices = payload.get("choices", [])
        if not choices:
            raise ApiError(0, "no choices returned by OpenAI API")
        message_obj = choices[0].get("message", {})
        content = message_obj.get("content", "")

        return ProviderResult(
            chunks=choices,
            request_body=body,
            text=content,
            summary={},
            model_version=payload.get("model"),
            response_id=payload.get("id"),
            usage=payload.get("usage", {}),
            completion="complete",
        )

    def probe(
        self,
        meta: dict[str, Any],
        api_key: str,
        *,
        log: list[dict[str, Any]],
        deadline: float | None = None,
        sleep: Callable[[float], None] | None = None,
    ) -> ProbeResult:
        base = meta.get("openai_base_url", "https://api.openai.com")
        url = f"{base.rstrip('/')}/v1/models"
        headers = {
            "Authorization": f"Bearer {api_key}",
            "User-Agent": "review-ledger/0.1.1",
        }
        request = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(request, timeout=MIN_REQUEST_TIMEOUT) as resp:
                raw = resp.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            try:
                payload = exc.read().decode("utf-8")
                parsed = json.loads(payload)
                message = parsed.get("error", {}).get("message", exc.reason)
            except Exception:
                message = exc.reason
            retry_after = _parse_retry_after_header(exc.headers.get("Retry-After"))
            raise ApiError(exc.code, message, retry_after=retry_after) from None
        except urllib.error.URLError as exc:
            raise ApiError(0, str(exc.reason)) from None

        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ApiError(0, f"invalid JSON from /v1/models: {exc}") from None

        models = data.get("data", [])
        rows = ["| Model ID |", "|---|"]
        for m in models:
            model_id = m.get("id", "?")
            rows.append(f"| {model_id} |")
        table_md = "\n".join(rows)
        markdown_body = f"# OpenAI models available\n\n{table_md}\n"
        return ProbeResult(
            probed_at=utc_now(),
            models_listed=models,
            probes=[],
            markdown_body=markdown_body,
            table=table_md,
        )
