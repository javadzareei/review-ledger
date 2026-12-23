"""Gemini REST API transport for review-ledger (standard library only).

Provider terms: https://ai.google.dev/gemini-api/terms
API credentials are read from ``GEMINI_API_KEY`` and are never printed or written to disk.
"""

from __future__ import annotations

import http.client
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from typing import Any

from review_ledger.providers.base import (
    MIN_REQUEST_TIMEOUT,
    ApiError,
    BriefError,
    ProbeResult,
    ProviderResult,
    call_with_retry,
    clamp_timeout,
    has_probe_answer,
    response_blocks,
    response_lines,
    transport_busy,
    utc_now,
)

API_BASE = "https://generativelanguage.googleapis.com/v1beta"
TERMS_URL = "https://ai.google.dev/gemini-api/terms"

START_TIMEOUT: float = 600.0    # Streamed answers: max wait for the first output, as for one piece
IDLE_TIMEOUT: float = 240.0     # Streamed answers: max silence between chunks after that
TOTAL_TIMEOUT: float = 1200.0   # Streamed answers: max wall time for one answer
ANSWER_TIMEOUT: float = 600.0   # One-piece answers (default): max wait for the whole answer
PROBE_MAX_MODELS: int = 8
MAX_MODEL_PAGES = 10
PROBE_TIMEOUT: float = 120.0
LIST_TIMEOUT: float = 60.0

_THINKING_LEVELS = frozenset({"minimal", "low", "medium", "high"})
_THINKING_BUDGET_MAP = {"minimal": 0, "low": 1024, "medium": 8192, "high": 24576}
_GEMINI_MODEL_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z", re.ASCII)
_GRPC_STATUS_TO_HTTP: dict[str, int] = {
    "INVALID_ARGUMENT": 400,
    "FAILED_PRECONDITION": 400,
    "OUT_OF_RANGE": 400,
    "UNAUTHENTICATED": 401,
    "PERMISSION_DENIED": 403,
    "NOT_FOUND": 404,
    "ABORTED": 409,
    "ALREADY_EXISTS": 409,
    "RESOURCE_EXHAUSTED": 429,
    "CANCELLED": 499,
    "INTERNAL": 500,
    "UNKNOWN": 500,
    "DATA_LOSS": 500,
    "UNIMPLEMENTED": 501,
    "UNAVAILABLE": 503,
    "DEADLINE_EXCEEDED": 504,
}


def _validate_model(model: str) -> str:
    """Validate that ``model`` is a safe Gemini model identifier."""
    if not isinstance(model, str) or not _GEMINI_MODEL_RE.fullmatch(model):
        raise BriefError(f"invalid Gemini model identifier: {model!r}")
    return model


def _fenced_block(content: str, lang: str = "") -> str:
    """Wrap ``content`` in a backtick fence strictly longer than any backtick run inside it."""
    longest = max((len(m.group(0)) for m in re.finditer(r"`+", content)), default=0)
    fence = "`" * max(3, longest + 1)
    safe_lang = re.sub(r"[`\s]+", "", lang)
    return f"{fence}{safe_lang}\n{content}\n{fence}"


def _md_cell(value: Any) -> str:
    """Collapse whitespace and escape pipe characters for a single Markdown table cell."""
    return " ".join(str(value if value is not None else "").split()).replace("|", "\\|")


def _parse_stream_error_code(err: dict[str, Any]) -> int:
    """Extract an HTTP-like integer status code from a Gemini SSE error payload."""
    raw_code = err.get("code")
    if isinstance(raw_code, int) and not isinstance(raw_code, bool):
        return raw_code
    if isinstance(raw_code, str):
        stripped = raw_code.strip()
        if stripped.isascii() and stripped.isdigit():
            return int(stripped)
        if stripped:
            return _GRPC_STATUS_TO_HTTP.get(stripped.upper(), 400)
    raw_status = err.get("status")
    if isinstance(raw_status, str) and raw_status.strip():
        return _GRPC_STATUS_TO_HTTP.get(raw_status.strip().upper(), 400)
    return 0


def thinking_config(model: str, thinking: str | None) -> dict[str, Any] | None:
    """Translate a brief's ``thinking`` setting into a Gemini ``thinkingConfig`` dict."""
    if thinking is None:
        return None
    if not isinstance(thinking, str) or not thinking.strip():
        raise BriefError("thinking must be minimal, low, medium, high, off or a token budget")
    if thinking == "off":
        if model.startswith("gemini-2."):
            return {"thinkingBudget": 0}
        raise BriefError(f"thinking: off is not possible with {model}; use minimal")
    if thinking.isascii() and thinking.isdigit():
        return {"thinkingBudget": int(thinking)}
    if thinking not in _THINKING_LEVELS:
        raise BriefError("thinking must be minimal, low, medium, high, off or a token budget")
    if model.startswith("gemini-2."):
        return {"thinkingBudget": _THINKING_BUDGET_MAP[thinking]}
    return {"thinkingLevel": thinking}


def build_request(
    meta: dict[str, Any],
    prompt: str,
    attached: str,
    *,
    model: str,
    default_system: str,
) -> dict[str, Any]:
    """Build a Gemini ``generateContent`` / ``streamGenerateContent`` request body."""
    _validate_model(model)
    tools: list[dict[str, Any]] = []
    if meta.get("code_execution", False):
        tools.append({"codeExecution": {}})
    if meta.get("url_context", False):
        tools.append({"urlContext": {}})
    if meta.get("search", False):
        tools.append({"googleSearch": {}})
    gen: dict[str, Any] = {"maxOutputTokens": meta.get("max_output_tokens", 32768)}
    if "temperature" in meta:
        gen["temperature"] = meta["temperature"]
    tc = thinking_config(model, meta.get("thinking", "high"))
    if tc:
        gen["thinkingConfig"] = {**tc, "includeThoughts": True}
    text = prompt if not attached else f"{prompt}\n\n--- Attached repository files ---\n\n{attached}"
    system_text = meta.get("system", default_system)
    if not isinstance(system_text, str) or not system_text.strip():
        raise BriefError("system prompt must be a non-empty string")
    body: dict[str, Any] = {
        "systemInstruction": {"parts": [{"text": system_text}]},
        "contents": [{"role": "user", "parts": [{"text": text}]}],
        "generationConfig": gen,
    }
    if tools:
        body["tools"] = tools
    return body


def _retry_after(payload: str) -> float | None:
    match = re.search(r'"retryDelay":\s*"(\d+(?:\.\d+)?)s"', payload) or re.search(
        r"retry (?:after|in) (\d+(?:\.\d+)?)s", payload
    )
    return float(match.group(1)) if match else None


def http_error(
    err: urllib.error.HTTPError, deadline: float | None = None, timeout: float = ANSWER_TIMEOUT,
) -> ApiError:
    """Convert a ``urllib.error.HTTPError`` from the Gemini API into an ``ApiError``."""
    try:
        payload = b"".join(response_blocks(
            err, deadline if deadline is not None else time.monotonic() + timeout, timeout,
        )).decode(errors="replace")
    except TimeoutError:
        return ApiError(err.code, "error body exceeded its deadline")
    try:
        decoded = json.loads(payload)
    except ValueError:
        decoded = {"body": payload}
    error = decoded.get("error") if isinstance(decoded, dict) else None
    message = error.get("message") if isinstance(error, dict) else None
    return ApiError(
        err.code, str(message or payload[:700]), _retry_after(payload),
        response=[decoded if isinstance(decoded, dict) else {"body": decoded}],
    )


def call(
    method: str,
    url: str,
    key: str,
    body: dict[str, Any] | None = None,
    timeout: float = ANSWER_TIMEOUT,
) -> dict[str, Any]:
    """Perform a single JSON HTTP request against the Gemini REST API."""
    data = None if body is None else json.dumps(body).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        method=method,
        headers={"x-goog-api-key": key, "Content-Type": "application/json"},
    )
    deadline = time.monotonic() + timeout
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            parsed = json.loads(b"".join(response_blocks(resp, deadline, timeout)).decode("utf-8"))
    except urllib.error.HTTPError as err:
        raise http_error(err, deadline, timeout) from None
    if not isinstance(parsed, dict):
        raise ApiError(0, f"unexpected JSON response type: {type(parsed).__name__}")
    return parsed


def call_stream(
    url: str,
    key: str,
    body: dict[str, Any],
    idle_timeout: float = IDLE_TIMEOUT,
    total_timeout: float = TOTAL_TIMEOUT,
    start_timeout: float = START_TIMEOUT,
) -> list[dict[str, Any]]:
    """Call ``streamGenerateContent`` with server-sent events and return all received chunks.

    If an error event, timeout, or connection drop happens mid-stream, any chunks received so
    far are attached to the raised ``ApiError.partial`` so callers can preserve them.
    """
    req = urllib.request.Request(
        f"{url}?alt=sse",
        data=json.dumps(body).encode("utf-8"),
        method="POST",
        headers={"x-goog-api-key": key, "Content-Type": "application/json"},
    )
    chunks: list[dict[str, Any]] = []
    t0 = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=min(start_timeout, total_timeout)) as resp:
            try:
                for raw in response_lines(
                    resp, t0 + total_timeout, idle_timeout,
                    lambda: None if chunks else t0 + start_timeout,
                ):
                    line = raw.decode("utf-8").rstrip("\r\n")
                    if line.startswith("data:"):
                        chunk = json.loads(line[5:].strip())
                        if not isinstance(chunk, dict):
                            raise ApiError(
                                0,
                                f"unexpected SSE JSON payload type: {type(chunk).__name__} "
                                f"(after {len(chunks)} chunks)",
                                partial=chunks,
                            )
                        if "error" in chunk:
                            err = (
                                chunk["error"]
                                if isinstance(chunk["error"], dict)
                                else {"message": str(chunk["error"])}
                            )
                            raise ApiError(
                                _parse_stream_error_code(err),
                                f"in the stream after {len(chunks)} chunks: {err.get('message', '')}",
                                _retry_after(json.dumps(chunk)),
                                partial=chunks,
                                response=[chunk],
                            )
                        chunks.append(chunk)
                    if time.monotonic() - t0 > total_timeout:
                        raise ApiError(
                            0,
                            f"no complete answer within {total_timeout} s ({len(chunks)} chunks)",
                            partial=chunks,
                            busy=True,
                        )
            except (OSError, ValueError, http.client.HTTPException) as exc:
                raise ApiError(
                    0,
                    f"no answer: {type(exc).__name__}: {exc} (after {len(chunks)} chunks)",
                    partial=chunks,
                    busy=transport_busy(exc),
                ) from None
    except urllib.error.HTTPError as err:
        raise http_error(err, t0 + total_timeout, idle_timeout) from None
    has_finish = any(
        isinstance(c, dict) and c.get("finishReason")
        for ch in chunks
        for c in (ch.get("candidates") or [])
    )
    has_block = any(
        isinstance(ch.get("promptFeedback"), dict) and ch["promptFeedback"].get("blockReason")
        for ch in chunks
    )
    if not has_finish and not has_block:
        raise ApiError(
            0,
            f"the stream ended after {len(chunks)} chunks without a finish reason",
            partial=chunks,
            busy=True,
        )
    return chunks


def extract_usage(response: dict[str, Any]) -> dict[str, Any]:
    """Return the token counts of a merged Gemini response, or ``{}`` when it has none."""
    usage = response.get("usageMetadata")
    return usage if isinstance(usage, dict) else {}


def merge_chunks(chunks: list[dict[str, Any]]) -> dict[str, Any]:
    """Merge streamed Gemini chunks into one ``generateContent``-shaped response dict."""
    parts: list[dict[str, Any]] = []
    out: dict[str, Any] = {}
    had_candidate = False
    finish = grounding = url_context = None
    for ch in chunks:
        if not isinstance(ch, dict):
            continue
        for key in ("usageMetadata", "modelVersion", "responseId", "promptFeedback"):
            if key in ch and ch[key] is not None:
                out[key] = ch[key]
        for cand in ch.get("candidates") or []:
            if not isinstance(cand, dict):
                continue
            had_candidate = True
            if cand.get("finishReason") is not None:
                finish = cand["finishReason"]
            grounding = cand.get("groundingMetadata", grounding)
            url_context = cand.get("urlContextMetadata", url_context)
            content = cand.get("content")
            cand_parts = (content.get("parts") if isinstance(content, dict) else None) or []
            for part in cand_parts:
                if not isinstance(part, dict):
                    continue
                prev = parts[-1] if parts else None
                if (
                    "text" in part
                    and isinstance(part.get("text"), str)
                    and prev is not None
                    and "text" in prev
                    and isinstance(prev.get("text"), str)
                    and bool(prev.get("thought")) == bool(part.get("thought"))
                ):
                    prev["text"] += part["text"]
                else:
                    parts.append(dict(part))
    if had_candidate:
        cand_out: dict[str, Any] = {"content": {"role": "model", "parts": parts}}
        if finish:
            cand_out["finishReason"] = finish
        if grounding:
            cand_out["groundingMetadata"] = grounding
        if url_context:
            cand_out["urlContextMetadata"] = url_context
        out["candidates"] = [cand_out]
    return out


def render(response: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """Render a Gemini response dict to Markdown (omitting thought parts) and return its summary."""
    cands = response.get("candidates") or []
    if not cands:
        fb = response.get("promptFeedback")
        return "", {"finish_reason": None, "prompt_feedback": fb if isinstance(fb, dict) else {}}
    cand = cands[0] if isinstance(cands[0], dict) else {}
    content = cand.get("content")
    cand_parts = (content.get("parts") if isinstance(content, dict) else None) or []
    out: list[str] = []
    for part in cand_parts:
        if not isinstance(part, dict) or part.get("thought"):
            continue
        if "text" in part and isinstance(part["text"], str):
            out.append(part["text"])
        elif "executableCode" in part and isinstance(part["executableCode"], dict):
            code = part["executableCode"]
            lang = (code.get("language") or "").lower() or "python"
            out.append(_fenced_block(str(code.get("code") or ""), lang))
        elif "codeExecutionResult" in part and isinstance(part["codeExecutionResult"], dict):
            res = part["codeExecutionResult"]
            out.append(
                f"Code execution result ({res.get('outcome', '?')}):\n"
                + _fenced_block(str(res.get("output") or ""), "text")
            )
    summary = {
        "finish_reason": cand.get("finishReason"),
        "grounding": bool(cand.get("groundingMetadata")),
        "url_context": bool(cand.get("urlContextMetadata")),
    }
    return "\n\n".join(out).strip() + "\n", summary


def _probe_call(
    api_base: str,
    name: str,
    key: str,
    body: dict[str, Any],
    timeout: float,
    deadline: float | None,
) -> tuple[dict[str, Any] | None, object, float, str]:
    """Execute one probe request and return ``(response_or_none, status, seconds, note)``."""
    effective = clamp_timeout(timeout, deadline, min_timeout=MIN_REQUEST_TIMEOUT)
    if effective is None:
        return None, "not sent", 0.0, "the run's time budget is used up"
    quoted = urllib.parse.quote(name, safe="")
    t0 = time.monotonic()
    try:
        resp = call("POST", f"{api_base}/models/{quoted}:generateContent", key, body, timeout=effective)
        return resp, 200, round(time.monotonic() - t0, 1), ""
    except ApiError as exc:
        return None, exc.status, round(time.monotonic() - t0, 1), exc.message[:700]
    except (urllib.error.URLError, OSError, http.client.HTTPException) as exc:
        return None, "no answer", round(time.monotonic() - t0, 1), f"{type(exc).__name__}: {exc}"[:300]


class GeminiProvider:
    """Gemini REST transport implementing the ``Provider`` protocol."""

    name: str = "gemini"
    api_key_env: str = "GEMINI_API_KEY"
    default_model_env: str = "GEMINI_MODEL"
    terms_url: str = TERMS_URL
    reports_cost: bool = False  # The API reports tokens, never a price.

    def __init__(self, api_base: str = API_BASE) -> None:
        """Initialize the Gemini provider with an optional API base URL."""
        self.api_base = api_base.rstrip("/")

    def validate_request(self, model: str, meta: dict[str, Any]) -> None:
        """Validate ``model`` and Gemini-specific brief options before sending any request."""
        _validate_model(model)
        thinking_config(model, meta.get("thinking", "high"))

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
        """Send a brief to ``model`` via Gemini REST (one-piece by default, or streamed).

        If the API rejects the ``thinkingConfig`` with HTTP 400 mentioning thinking, retries
        once without ``thinkingConfig``.
        """
        body = build_request(meta, prompt, attached, model=model, default_system=default_system)
        stream = bool(meta.get("stream", False))
        if not stream and "thinkingConfig" in body["generationConfig"]:
            body["generationConfig"]["thinkingConfig"].pop("includeThoughts", None)
        endpoint = "streamGenerateContent" if stream else "generateContent"
        quoted_model = urllib.parse.quote(model, safe="")
        url = f"{self.api_base}/models/{quoted_model}:{endpoint}"
        desired_timeout = TOTAL_TIMEOUT if stream else ANSWER_TIMEOUT

        def once(effective_timeout: float) -> list[dict[str, Any]]:
            observed_settings = getattr(log, "record_settings", None)
            if observed_settings is not None:
                observed_settings({k: v for k, v in body.items() if k != "contents"})
            if stream:
                idle = min(IDLE_TIMEOUT, effective_timeout)
                return call_stream(url, api_key, body, idle_timeout=idle, total_timeout=effective_timeout)
            return [call("POST", url, api_key, body, timeout=effective_timeout)]

        print(f"  {utc_now()} sending to {model} ({'streamed' if stream else 'one piece'})", flush=True)
        thinking_dropped = False
        try:
            chunks = call_with_retry(
                once,
                log,
                sleep=sleep,
                deadline=deadline,
                timeout=desired_timeout,
            )
        except ApiError as exc:
            if (
                exc.status == 400
                and "thinking" in exc.message.lower()
                and "thinkingConfig" in body["generationConfig"]
            ):
                body["generationConfig"].pop("thinkingConfig")
                thinking_dropped = True
                try:
                    chunks = call_with_retry(
                        once,
                        log,
                        sleep=sleep,
                        deadline=deadline,
                        timeout=desired_timeout,
                    )
                except ApiError as again:
                    carried = (
                        [{"attempt": None, "error": str(exc), "chunks": exc.partial}] if exc.partial else []
                    )
                    again.earlier = [*exc.earlier, *carried, *again.earlier]
                    raise
            else:
                raise

        merged = merge_chunks(chunks)
        text, summary = render(merged)
        prompt_fb = merged.get("promptFeedback")
        block_reason = prompt_fb.get("blockReason") if isinstance(prompt_fb, dict) else None
        usage = extract_usage(merged)
        finish = summary.get("finish_reason")
        if block_reason or finish in {"SAFETY", "RECITATION", "BLOCKLIST", "PROHIBITED_CONTENT", "SPII"}:
            completion = "refused"
        elif finish == "MAX_TOKENS":
            completion = "truncated"
        elif finish == "STOP" and text.strip():
            completion = "complete"
        else:
            completion = "failed"

        return ProviderResult(
            chunks=chunks,
            request_body=body,
            text=text,
            summary=summary,
            model_version=merged.get("modelVersion"),
            response_id=merged.get("responseId"),
            usage=usage,
            tools=[next(iter(t)) for t in body.get("tools", [])],
            generation_config=body["generationConfig"],
            thinking_config_dropped=thinking_dropped,
            block_reason=block_reason,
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
        """List accessible Gemini models and send each candidate a plain and code-execution probe."""
        wanted = [_validate_model(m) for m in (meta.get("attach") or [])]
        sleep_fn = sleep or time.sleep
        models = []
        params = {"pageSize": "1000"}
        for _ in range(MAX_MODEL_PAGES):
            url = f"{self.api_base}/models?{urllib.parse.urlencode(params)}"
            listing = call_with_retry(
                lambda eff, url=url: call("GET", url, api_key, timeout=eff),
                log,
                sleep=sleep_fn,
                deadline=deadline,
                timeout=LIST_TIMEOUT,
            )
            models.extend(
                m for m in (listing.get("models") or [])
                if isinstance(m, dict) and "generateContent" in (m.get("supportedGenerationMethods") or [])
            )
            token = listing.get("nextPageToken")
            if not token:
                break
            params["pageToken"] = token
        else:
            raise ApiError(0, "Gemini model listing exceeded the page limit")
        names = [str(m.get("name", "")).removeprefix("models/") for m in models]
        gem = [
            n
            for n in names
            if n.startswith("gemini-") and not re.search(r"(tts|image|live|embed|transcribe)", n)
        ]
        gem.sort(
            key=lambda n: [int(x) for x in re.findall(r"\d+", n, re.ASCII)][:2],
            reverse=True,
        )
        order = list(dict.fromkeys([*wanted, *gem]))[:PROBE_MAX_MODELS]
        rows: list[dict[str, Any]] = []
        for name in order:
            if clamp_timeout(PROBE_TIMEOUT // 2, deadline, min_timeout=MIN_REQUEST_TIMEOUT) is None:
                if not rows:
                    raise ApiError(
                        0,
                        f"not sent: the run's time budget is used up; {len(order)} models not probed",
                        busy=True,
                    )
                rows.append(
                    {
                        "model": name,
                        "plain_status": "not sent",
                        "plain_seconds": 0,
                        "message": (
                            f"the run's time budget is used up; {len(order) - len(rows)} models not probed"
                        ),
                    }
                )
                break
            row: dict[str, Any] = {"model": name}
            plain = {
                "contents": [{"role": "user", "parts": [{"text": "Reply with the single word OK."}]}],
                "generationConfig": {"maxOutputTokens": 512},
            }
            resp, row["plain_status"], row["plain_seconds"], note = _probe_call(
                self.api_base, name, api_key, plain, PROBE_TIMEOUT // 2, deadline
            )
            if resp is not None:
                row["model_version"] = resp.get("modelVersion")
                code = {
                    "contents": [
                        {"role": "user", "parts": [{"text": "Use code execution to print 2**61 % 97."}]}
                    ],
                    "tools": [{"codeExecution": {}}],
                    "generationConfig": {"maxOutputTokens": 4096},
                }
                sleep_fn(4)
                resp, row["code_status"], row["code_seconds"], note = _probe_call(
                    self.api_base, name, api_key, code, PROBE_TIMEOUT, deadline
                )
                if resp is not None:
                    text, summary = render(resp)
                    row["code_execution_ran"] = any(
                        isinstance(p, dict) and "codeExecutionResult" in p
                        for c in (resp.get("candidates") or [])
                        if isinstance(c, dict)
                        for p in ((c.get("content") or {}).get("parts") or [])
                    )
                    row["correct"] = has_probe_answer(text)
                    row["finish_reason"] = summary.get("finish_reason")
                    usage = resp.get("usageMetadata")
                    row["tokens"] = usage.get("totalTokenCount") if isinstance(usage, dict) else None
            if note:
                row["message"] = note
            rows.append(row)
            sleep_fn(4)

        listed = [
            {
                "model": n,
                "input_token_limit": m.get("inputTokenLimit"),
                "output_token_limit": m.get("outputTokenLimit"),
                "thinking": m.get("thinking"),
            }
            for n, m in zip(names, models, strict=True)
        ]
        table_lines = [
            "| model | plain HTTP | s | code HTTP | code ran | 2**61 % 97 = 44 | tokens | s | note |",
            "|---|---|---|---|---|---|---|---|---|",
        ]
        for r in rows:
            cells = [
                r["model"],
                r["plain_status"],
                r["plain_seconds"],
                r.get("code_status", ""),
                r.get("code_execution_ran", ""),
                r.get("correct", ""),
                r.get("tokens", ""),
                r.get("code_seconds", ""),
                r.get("message") or r.get("model_version") or "",
            ]
            table_lines.append("| " + " | ".join(_md_cell(c) for c in cells) + " |")
        table = "\n".join(table_lines)
        body_md = (
            "Models this key may call with generateContent (listing), then for each of the newest "
            "Gemini models a plain one-word request and, if that answered, one code-execution request.\n\n"
            + table
            + "\n\nListed: "
            + ", ".join(names)
            + "\n"
        )
        return ProbeResult(
            probed_at=utc_now(),
            models_listed=listed,
            probes=rows,
            markdown_body=body_md,
            table=table,
        )
