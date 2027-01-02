"""OpenAI-compatible REST transport for review-ledger (standard library only).

Provider terms: https://openai.com/policies/terms-of-use
API credentials are read from OPENAI_API_KEY and are never printed or written to disk.
"""

from __future__ import annotations

import json
import math
import urllib.error
import urllib.request
from collections.abc import Callable
from typing import Any

import os
from review_ledger.providers.base import (
    MIN_REQUEST_TIMEOUT,
    ApiError,
    BriefError,
    ProbeResult,
    ProviderResult,
    call_with_retry,
    clamp_timeout,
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
        if secs >= 0 and math.isfinite(secs):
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

        raw_base = meta.get("openai_base_url") or os.environ.get("OPENAI_BASE_URL") or "https://api.openai.com"
        base = raw_base.rstrip("/")
        if base.endswith("/v1"):
            url = f"{base}/chat/completions"
        else:
            url = f"{base}/v1/chat/completions"

        data = json.dumps(body).encode("utf-8")
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "User-Agent": "review-ledger/0.1.1",
        }

        def do_request() -> str:
            timeout = clamp_timeout(deadline)
            req = urllib.request.Request(url, data=data, headers=headers, method="POST")
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    return resp.read().decode("utf-8")
            except urllib.error.HTTPError as exc:
                try:
                    payload = exc.read().decode("utf-8")
                    parsed = json.loads(payload)
                    message = parsed.get("error", {}).get("message", exc.reason)
                except Exception:
                    message = exc.reason
                headers_obj = getattr(exc, "headers", None)
                retry_after = _parse_retry_after_header(headers_obj.get("Retry-After") if headers_obj else None)
                raise ApiError(exc.code, message, retry_after=retry_after) from None
            except urllib.error.URLError as exc:
                raise ApiError(0, str(exc.reason)) from None

        raw = call_with_retry(do_request, log=log, deadline=deadline, sleep=sleep)

        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ApiError(0, f"invalid JSON response: {exc}") from None

        if not isinstance(payload, dict):
            raise ApiError(0, "unexpected response shape from OpenAI API")

        choices = payload.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise ApiError(0, "no choices returned by OpenAI API")

        message_obj = choices[0].get("message", {})
        if not isinstance(message_obj, dict):
            raise ApiError(0, "invalid message format in response")

        content = message_obj.get("content")
        if not isinstance(content, str):
            raise ApiError(0, "unexpected content type in OpenAI response")
        finish_reason = choices[0].get("finish_reason")
        completion = "truncated" if finish_reason == "length" else "complete"

        return ProviderResult(
            chunks=choices,
            request_body=body,
            text=content,
            summary={},
            model_version=payload.get("model"),
            response_id=payload.get("id"),
            usage=payload.get("usage", {}),
            completion=completion,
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
        raw_base = meta.get("openai_base_url") or os.environ.get("OPENAI_BASE_URL") or "https://api.openai.com"
        base = raw_base.rstrip("/")
        if base.endswith("/v1"):
            url = f"{base}/models"
        else:
            url = f"{base}/v1/models"

        headers = {
            "Authorization": f"Bearer {api_key}",
            "User-Agent": "review-ledger/0.1.1",
        }

        def do_request() -> str:
            timeout = clamp_timeout(deadline)
            req = urllib.request.Request(url, headers=headers, method="GET")
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    return resp.read().decode("utf-8")
            except urllib.error.HTTPError as exc:
                try:
                    payload = exc.read().decode("utf-8")
                    parsed = json.loads(payload)
                    message = parsed.get("error", {}).get("message", exc.reason)
                except Exception:
                    message = exc.reason
                headers_obj = getattr(exc, "headers", None)
                retry_after = _parse_retry_after_header(headers_obj.get("Retry-After") if headers_obj else None)
                raise ApiError(exc.code, message, retry_after=retry_after) from None
            except urllib.error.URLError as exc:
                raise ApiError(0, str(exc.reason)) from None

        raw = call_with_retry(do_request, log=log, deadline=deadline, sleep=sleep)
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ApiError(0, f"invalid JSON response: {exc}") from None

        if not isinstance(payload, dict):
            raise ApiError(0, "unexpected response shape from OpenAI API")

        data = payload.get("data")
        if not isinstance(data, list):
            raise ApiError(0, "no models list returned by OpenAI API")

        models_listed: list[dict[str, Any]] = []
        for item in data:
            if isinstance(item, dict):
                model_id = item.get("id")
                if isinstance(model_id, str) and model_id:
                    models_listed.append(item)

        table = {m["id"]: m for m in models_listed if "id" in m}
        return ProbeResult(models_listed=models_listed, table=table)
