"""Grok (xAI) Responses API transport for review-ledger (standard library only).

Uses the xAI Responses API (``POST /v1/responses``) recommended by xAI for new
integrations, and ``GET /v1/models`` for capability probing.

Provider terms: https://x.ai/legal/terms-of-service-enterprise
Acceptable use: https://x.ai/legal/acceptable-use-policy
API credentials are read from ``XAI_API_KEY`` and are never printed or written to disk.
"""

from __future__ import annotations

import datetime as dt
import email.utils
import http.client
import json
import math
import re
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from typing import Any

from review_ledger import __version__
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

API_BASE = "https://api.x.ai/v1"
TERMS_URL = "https://x.ai/legal/terms-of-service-enterprise"
USER_AGENT = f"review-ledger/{__version__}"
USD_TICKS_PER_DOLLAR: float = 1e10

START_TIMEOUT: float = 600.0    # Streamed answers: max wait for the first output, as for one piece
IDLE_TIMEOUT: float = 240.0     # Streamed answers: max silence between SSE events after that
TOTAL_TIMEOUT: float = 1200.0   # Streamed answers: max wall time for one answer
ANSWER_TIMEOUT: float = 600.0   # One-piece answers (default): max wait for the whole answer
PROBE_MAX_MODELS: int = 8
PROBE_TIMEOUT: float = 120.0
LIST_TIMEOUT: float = 60.0
# Events that only acknowledge the request; the model has not produced anything yet.
NO_OUTPUT_YET: frozenset[str] = frozenset({"response.created", "response.queued", "response.in_progress"})

_REASONING_EFFORTS = frozenset({"none", "low", "medium", "high", "xhigh"})
_GROK_MODEL_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z", re.ASCII)
_NON_TEXT_MODEL_RE = re.compile(
    r"(image|video|imagine|tts|voice|embed|audio|speech|whisper)",
    re.IGNORECASE,
)


def _validate_model(model: str) -> str:
    """Validate that ``model`` is a safe Grok/xAI model identifier."""
    if not isinstance(model, str) or not _GROK_MODEL_RE.fullmatch(model):
        raise BriefError(f"invalid Grok model identifier: {model!r}")
    return model


def _is_int(value: Any) -> bool:
    """Return ``True`` if ``value`` is an ``int`` and not a ``bool``."""
    return isinstance(value, int) and not isinstance(value, bool)


def _is_finite_number(value: Any) -> bool:
    """Return ``True`` if ``value`` is a finite ``int`` or ``float`` (excluding ``bool``)."""
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _fenced_block(content: str, lang: str = "") -> str:
    """Wrap ``content`` in a backtick fence strictly longer than any backtick run inside it."""
    longest = max((len(m.group(0)) for m in re.finditer(r"`+", content)), default=0)
    fence = "`" * max(3, longest + 1)
    safe_lang = re.sub(r"[`\s]+", "", lang)
    return f"{fence}{safe_lang}\n{content}\n{fence}"


def _md_cell(value: Any) -> str:
    """Collapse whitespace and escape pipe characters for a single Markdown table cell."""
    return " ".join(str(value if value is not None else "").split()).replace("|", "\\|")


def reasoning_config(thinking: str | None) -> dict[str, Any] | None:
    """Translate a brief's ``thinking`` setting into an xAI Responses ``reasoning`` dict.

    Returns ``None`` when ``thinking`` is omitted so the model uses its own default.
    Accepts ``"none"`` (or alias ``"off"``), ``"low"``, ``"medium"``, ``"high"``, and ``"xhigh"``.
    """
    if thinking is None:
        return None
    if not isinstance(thinking, str) or not thinking.strip():
        raise BriefError("thinking for grok must be none, off, low, medium, high, or xhigh")
    level = thinking.strip().lower()
    if level == "off":
        level = "none"
    if level not in _REASONING_EFFORTS:
        raise BriefError(
            f"unsupported thinking value {thinking!r} for grok; "
            "use none, off, low, medium, high, or xhigh"
        )
    return {"effort": level}


def build_request(
    meta: dict[str, Any],
    prompt: str,
    attached: str,
    *,
    model: str,
    default_system: str,
) -> dict[str, Any]:
    """Build an xAI ``POST /v1/responses`` request body."""
    _validate_model(model)
    if meta.get("url_context", False):
        raise BriefError("url_context is not supported by the grok provider")

    tools: list[dict[str, Any]] = []
    include: list[str] = []
    if meta.get("code_execution", False):
        tools.append({"type": "code_interpreter"})
        include.append("code_interpreter_call.outputs")
    if meta.get("search", False):
        tools.append({"type": "web_search"})

    text = prompt if not attached else f"{prompt}\n\n--- Attached repository files ---\n\n{attached}"
    system_text = meta.get("system", default_system)
    if not isinstance(system_text, str) or not system_text.strip():
        raise BriefError("system prompt must be a non-empty string")

    body: dict[str, Any] = {
        "model": model,
        "input": [
            {"role": "system", "content": system_text},
            {"role": "user", "content": text},
        ],
        "max_output_tokens": meta.get("max_output_tokens", 32768),
        "store": False,
    }
    if "temperature" in meta:
        body["temperature"] = meta["temperature"]
    rc = reasoning_config(meta.get("thinking"))
    if rc is not None:
        body["reasoning"] = rc
    if tools:
        body["tools"] = tools
    if include:
        body["include"] = include
    return body


def _parse_retry_after_header(value: str | None) -> float | None:
    """Parse an HTTP ``Retry-After`` header (delta-seconds or HTTP-date) into seconds."""
    if not value or not isinstance(value, str):
        return None
    stripped = value.strip()
    if not stripped:
        return None
    try:
        secs = float(stripped)
        if math.isfinite(secs) and secs >= 0:
            return secs
        return None
    except ValueError:
        pass
    try:
        when = email.utils.parsedate_to_datetime(stripped)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=dt.UTC)
    delta = (when - dt.datetime.now(dt.UTC)).total_seconds()
    return max(0.0, delta) if math.isfinite(delta) else None


def _retry_after(payload: str, header_value: str | None = None) -> float | None:
    """Extract a retry delay in seconds from ``Retry-After`` header or error body."""
    from_header = _parse_retry_after_header(header_value)
    if from_header is not None:
        return from_header
    match = re.search(r'"retry_after":\s*(\d+(?:\.\d+)?)', payload) or re.search(
        r"retry (?:after|in) (\d+(?:\.\d+)?)s?", payload, re.IGNORECASE
    )
    if not match:
        return None
    val = float(match.group(1))
    return val if math.isfinite(val) and val >= 0 else None


def _extract_error_message(payload: str) -> str:
    """Extract a readable error message from an xAI JSON or plain-text error response."""
    try:
        parsed = json.loads(payload)
    except ValueError:
        return payload[:700]
    if isinstance(parsed, dict):
        err = parsed.get("error")
        if isinstance(err, dict):
            msg = err.get("message")
            if isinstance(msg, str) and msg.strip():
                return msg[:700]
            code = err.get("code")
            if isinstance(code, str) and code.strip():
                return code[:700]
        elif isinstance(err, str) and err.strip():
            return err[:700]
        msg = parsed.get("message")
        if isinstance(msg, str) and msg.strip():
            return msg[:700]
    return payload[:700]


def http_error(
    err: urllib.error.HTTPError, deadline: float | None = None, timeout: float = ANSWER_TIMEOUT,
) -> ApiError:
    """Convert a ``urllib.error.HTTPError`` from the xAI API into an ``ApiError``."""
    try:
        payload = b"".join(response_blocks(
            err, deadline if deadline is not None else time.monotonic() + timeout, timeout,
        )).decode(errors="replace")
    except TimeoutError:
        return ApiError(err.code, "error body exceeded its deadline")
    header_ra = err.headers.get("Retry-After") if err.headers is not None else None
    message = _extract_error_message(payload) or str(err.reason or "")
    try:
        decoded = json.loads(payload)
    except ValueError:
        decoded = {"body": payload}
    return ApiError(
        err.code, message, _retry_after(payload, header_ra),
        response=[decoded if isinstance(decoded, dict) else {"body": decoded}],
    )


def _headers(key: str, *, accept: str = "application/json") -> dict[str, str]:
    """Build standard xAI Bearer authentication and JSON headers."""
    return {
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
        "Accept": accept,
        "User-Agent": USER_AGENT,
    }


def call(
    method: str,
    url: str,
    key: str,
    body: dict[str, Any] | None = None,
    timeout: float = ANSWER_TIMEOUT,
) -> dict[str, Any]:
    """Perform a single JSON HTTP request against the xAI REST API."""
    data = None if body is None else json.dumps(body).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        method=method,
        headers=_headers(key),
    )
    deadline = time.monotonic() + timeout
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = b"".join(response_blocks(resp, deadline, timeout)).decode("utf-8")
    except urllib.error.HTTPError as err:
        raise http_error(err, deadline, timeout) from None
    except UnicodeDecodeError as exc:
        raise ApiError(0, f"malformed response encoding: {exc}") from None
    try:
        parsed = json.loads(raw)
    except ValueError as exc:
        raise ApiError(0, f"malformed JSON response: {exc}") from None
    if not isinstance(parsed, dict):
        raise ApiError(0, f"unexpected JSON response type: {type(parsed).__name__}")
    return parsed


def _parse_stream_error_status(err: dict[str, Any]) -> int:
    """Extract an HTTP-like integer status code from a streamed Responses API error payload."""
    for key in ("status", "http_status", "code"):
        val = err.get(key)
        if _is_int(val):
            return int(val)
        if isinstance(val, str):
            stripped = val.strip()
            if stripped.isascii() and stripped.isdigit():
                return int(stripped)
            lowered = stripped.lower()
            if "rate_limit" in lowered or "too_many_requests" in lowered:
                return 429
            if "unauthorized" in lowered or "invalid_api_key" in lowered:
                return 401
            if "server_error" in lowered or "internal" in lowered:
                return 500
            if "unavailable" in lowered or "overloaded" in lowered:
                return 503
    return 0


def call_stream(
    url: str,
    key: str,
    body: dict[str, Any],
    idle_timeout: float = IDLE_TIMEOUT,
    total_timeout: float = TOTAL_TIMEOUT,
    start_timeout: float = START_TIMEOUT,
) -> list[dict[str, Any]]:
    """Call ``POST /v1/responses`` with ``stream: true`` and return all received SSE events.

    If an error event, timeout, or connection drop happens mid-stream, any events received so
    far are attached to the raised ``ApiError.partial`` so callers can preserve them.
    """
    stream_body = {**body, "stream": True}
    req = urllib.request.Request(
        url,
        data=json.dumps(stream_body).encode("utf-8"),
        method="POST",
        headers=_headers(key, accept="text/event-stream"),
    )
    chunks: list[dict[str, Any]] = []
    t0 = time.monotonic()
    terminal_seen = False
    try:
        with urllib.request.urlopen(req, timeout=min(start_timeout, total_timeout)) as resp:
            try:
                for raw in response_lines(
                    resp, t0 + total_timeout, idle_timeout,
                    lambda: t0 + start_timeout
                    if all(c.get("type") in NO_OUTPUT_YET for c in chunks) else None,
                ):
                    line = raw.decode("utf-8").rstrip("\r\n")
                    if line.startswith("data:"):
                        data_str = line[5:].strip()
                        if not data_str or data_str == "[DONE]":
                            continue
                        event = json.loads(data_str)
                        if not isinstance(event, dict):
                            raise ApiError(
                                0,
                                f"unexpected SSE JSON payload type: {type(event).__name__} "
                                f"(after {len(chunks)} chunks)",
                                partial=chunks,
                            )
                        ev_type = event.get("type")
                        if ev_type == "error" or ("error" in event and event["error"] is not None):
                            err_obj = event.get("error")
                            err_dict = err_obj if isinstance(err_obj, dict) else {"message": str(err_obj)}
                            if not err_dict.get("message") and isinstance(event.get("message"), str):
                                err_dict["message"] = event["message"]
                            raise ApiError(
                                _parse_stream_error_status(err_dict),
                                f"in the stream after {len(chunks)} chunks: {err_dict.get('message', '')}",
                                _retry_after(json.dumps(event)),
                                partial=chunks,
                                response=[event],
                            )
                        if ev_type == "response.failed":
                            resp_obj = event.get("response")
                            err_obj = resp_obj.get("error") if isinstance(resp_obj, dict) else None
                            err_dict = (
                                err_obj if isinstance(err_obj, dict) else {"message": "response failed"}
                            )
                            chunks.append(event)
                            raise ApiError(
                                _parse_stream_error_status(err_dict),
                                f"in the stream after {len(chunks)} chunks: {err_dict.get('message', '')}",
                                _retry_after(json.dumps(event)),
                                partial=chunks,
                            )
                        chunks.append(event)
                        if ev_type in ("response.completed", "response.incomplete"):
                            terminal_seen = True
                    if time.monotonic() - t0 > total_timeout:
                        raise ApiError(
                            0,
                            f"no complete answer within {total_timeout} s ({len(chunks)} chunks)",
                            partial=chunks,
                            busy=True,
                        )
            except ApiError:
                raise
            except (OSError, ValueError, http.client.HTTPException) as exc:
                raise ApiError(
                    0,
                    f"no answer: {type(exc).__name__}: {exc} (after {len(chunks)} chunks)",
                    partial=chunks,
                    busy=transport_busy(exc),
                ) from None
    except urllib.error.HTTPError as err:
        raise http_error(err, t0 + total_timeout, idle_timeout) from None

    if not terminal_seen:
        raise ApiError(
            0,
            f"the stream ended after {len(chunks)} chunks without a terminal response event",
            partial=chunks,
            busy=True,
        )
    return chunks


def merge_chunks(chunks: list[dict[str, Any]]) -> dict[str, Any]:
    """Merge one-piece or streamed xAI Responses API chunks into one response dict."""
    if (
        len(chunks) == 1
        and isinstance(chunks[0], dict)
        and not str(chunks[0].get("type", "")).startswith("response.")
    ):
        return chunks[0]

    merged: dict[str, Any] = {}
    done_items: list[dict[str, Any]] = []
    reasoning_deltas: list[str] = []
    text_deltas: list[str] = []
    refusal_deltas: list[str] = []

    lifecycle_events = {
        "response.created",
        "response.in_progress",
        "response.completed",
        "response.incomplete",
    }
    for ev in chunks:
        if not isinstance(ev, dict):
            continue
        ev_type = ev.get("type")
        if ev_type in lifecycle_events:
            resp = ev.get("response")
            if isinstance(resp, dict):
                for key, val in resp.items():
                    if val is not None:
                        merged[key] = val
        elif ev_type == "response.output_item.done":
            item = ev.get("item")
            if isinstance(item, dict):
                done_items.append(item)
        elif ev_type == "response.reasoning_summary_text.delta":
            delta = ev.get("delta")
            if isinstance(delta, str):
                reasoning_deltas.append(delta)
        elif ev_type == "response.output_text.delta":
            delta = ev.get("delta")
            if isinstance(delta, str):
                text_deltas.append(delta)
        elif ev_type == "response.refusal.delta":
            delta = ev.get("delta")
            if isinstance(delta, str):
                refusal_deltas.append(delta)

    if not merged.get("output"):
        if done_items:
            merged["output"] = done_items
        else:
            rebuilt: list[dict[str, Any]] = []
            if reasoning_deltas:
                rebuilt.append(
                    {
                        "type": "reasoning",
                        "summary": [{"type": "summary_text", "text": "".join(reasoning_deltas)}],
                    }
                )
            msg_content: list[dict[str, Any]] = []
            if text_deltas:
                msg_content.append({"type": "output_text", "text": "".join(text_deltas)})
            if refusal_deltas:
                msg_content.append({"type": "refusal", "refusal": "".join(refusal_deltas)})
            if msg_content:
                rebuilt.append({"type": "message", "role": "assistant", "content": msg_content})
            merged["output"] = rebuilt
    return merged


def extract_usage(response: dict[str, Any]) -> dict[str, Any]:
    """Normalize token and cost usage fields from an xAI Responses API response dict."""
    raw = response.get("usage")
    if not isinstance(raw, dict):
        return {}

    out: dict[str, Any] = {}
    in_tok = raw.get("input_tokens") if _is_int(raw.get("input_tokens")) else raw.get("prompt_tokens")
    out_tok = raw.get("output_tokens") if _is_int(raw.get("output_tokens")) else raw.get("completion_tokens")
    tot_tok = raw.get("total_tokens")

    if _is_int(in_tok):
        out["input_tokens"] = in_tok
    if _is_int(out_tok):
        out["output_tokens"] = out_tok
    if _is_int(tot_tok):
        out["total_tokens"] = tot_tok
    elif _is_int(in_tok) and _is_int(out_tok):
        out["total_tokens"] = in_tok + out_tok

    in_details = raw.get("input_tokens_details")
    if not isinstance(in_details, dict):
        in_details = raw.get("prompt_tokens_details")
    if isinstance(in_details, dict) and _is_int(in_details.get("cached_tokens")):
        out["cached_tokens"] = in_details["cached_tokens"]

    out_details = raw.get("output_tokens_details")
    if not isinstance(out_details, dict):
        out_details = raw.get("completion_tokens_details")
    if isinstance(out_details, dict) and _is_int(out_details.get("reasoning_tokens")):
        out["reasoning_tokens"] = out_details["reasoning_tokens"]

    for extra_key in ("num_sources_used", "num_server_side_tools_used"):
        if _is_int(raw.get(extra_key)):
            out[extra_key] = raw[extra_key]

    ticks = raw.get("cost_in_usd_ticks")
    if _is_int(ticks):
        out["cost_in_usd_ticks"] = ticks
        out["cost_usd"] = round(ticks / USD_TICKS_PER_DOLLAR, 10)
    elif _is_finite_number(raw.get("cost_usd")):
        out["cost_usd"] = float(raw["cost_usd"])

    return out


def _render_code_interpreter_item(item: dict[str, Any]) -> list[str]:
    """Render a Responses API ``code_interpreter_call`` output item to Markdown blocks."""
    blocks: list[str] = []
    code = item.get("code")
    if isinstance(code, str) and code.strip():
        blocks.append(_fenced_block(code, "python"))
    outputs = item.get("outputs") if isinstance(item.get("outputs"), list) else item.get("results")
    if isinstance(outputs, list):
        for entry in outputs:
            if not isinstance(entry, dict):
                continue
            logs = entry.get("logs") if isinstance(entry.get("logs"), str) else entry.get("text")
            if isinstance(logs, str) and logs:
                blocks.append("Code execution result:\n" + _fenced_block(logs, "text"))
    return blocks


def render(response: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """Render an xAI Responses API response dict to Markdown and return ``(text, summary)``.

    Includes any reasoning summary (before the final answer so structured JSON blocks at the end
    of the answer remain last for ``triage answer``). Returns an empty string when the response
    contains no visible answer text (for example, refusal, error, or reasoning-only truncation).
    """
    usage = extract_usage(response)
    status = response.get("status")
    incomplete = response.get("incomplete_details")
    incomplete_reason = incomplete.get("reason") if isinstance(incomplete, dict) else None
    error_obj = response.get("error")

    reasoning_parts: list[str] = []
    answer_parts: list[str] = []
    refusals: list[str] = []
    code_ran = False

    output_items = response.get("output")
    if isinstance(output_items, list):
        for item in output_items:
            if not isinstance(item, dict):
                continue
            item_type = item.get("type")
            if item_type == "reasoning":
                summary_list = item.get("summary")
                if isinstance(summary_list, list):
                    for part in summary_list:
                        if isinstance(part, dict):
                            part_text = part.get("text")
                            if isinstance(part_text, str) and part_text.strip():
                                reasoning_parts.append(part_text.strip())
                        elif isinstance(part, str) and part.strip():
                            reasoning_parts.append(part.strip())
            elif item_type == "message":
                content_list = item.get("content")
                if isinstance(content_list, list):
                    for part in content_list:
                        if not isinstance(part, dict):
                            continue
                        ptype = part.get("type")
                        if ptype in ("output_text", "text") and isinstance(part.get("text"), str):
                            if part["text"].strip():
                                answer_parts.append(part["text"])
                        elif ptype == "refusal":
                            ref_text = part.get("refusal") or part.get("text")
                            if isinstance(ref_text, str) and ref_text.strip():
                                refusals.append(ref_text.strip())
            elif item_type == "code_interpreter_call":
                code_ran = True
                answer_parts.extend(_render_code_interpreter_item(item))

    finish_reason: str | None
    if incomplete_reason:
        finish_reason = str(incomplete_reason)
    elif refusals and not answer_parts:
        finish_reason = "refusal"
    elif isinstance(status, str) and status:
        finish_reason = status
    elif error_obj:
        finish_reason = "failed"
    else:
        finish_reason = None

    summary: dict[str, Any] = {
        "finish_reason": finish_reason,
        "status": status,
        "usage": usage,
        "has_reasoning_summary": False,
        "code_execution_ran": code_ran,
    }
    if incomplete and isinstance(incomplete, dict):
        summary["incomplete_details"] = incomplete
    if refusals:
        summary["refusal"] = "\n".join(refusals)
    if error_obj is not None:
        summary["error"] = error_obj

    if not answer_parts:
        return "", summary

    body_text = "\n\n".join(answer_parts).strip()
    if reasoning_parts:
        summary["has_reasoning_summary"] = True
        reasoning_md = "\n\n".join(reasoning_parts).strip()
        rendered = f"## Reasoning summary\n\n{reasoning_md}\n\n---\n\n{body_text}\n"
    else:
        rendered = body_text + "\n"
    return rendered, summary


def _block_reason_from(response: dict[str, Any], summary: dict[str, Any]) -> str | None:
    """Derive a ``block_reason`` string for refusals, content-filter stops, or failed responses."""
    refusal = summary.get("refusal")
    if isinstance(refusal, str) and refusal.strip():
        return f"refusal: {refusal.strip()[:500]}"
    incomplete = response.get("incomplete_details")
    if isinstance(incomplete, dict) and incomplete.get("reason") == "content_filter":
        return "content_filter"
    err = response.get("error")
    if isinstance(err, dict):
        msg = err.get("message") or err.get("code")
        if msg:
            return f"error: {str(msg)[:500]}"
    elif isinstance(err, str) and err.strip():
        return f"error: {err.strip()[:500]}"
    if response.get("status") == "failed":
        return "response failed"
    return None


def _probe_call(
    api_base: str,
    key: str,
    body: dict[str, Any],
    timeout: float,
    deadline: float | None,
) -> tuple[dict[str, Any] | None, object, float, str]:
    """Execute one probe request to ``POST /v1/responses`` and return ``(resp, status, s, note)``."""
    effective = clamp_timeout(timeout, deadline, min_timeout=MIN_REQUEST_TIMEOUT)
    if effective is None:
        return None, "not sent", 0.0, "the run's time budget is used up"
    t0 = time.monotonic()
    try:
        resp = call("POST", f"{api_base}/responses", key, body, timeout=effective)
        return resp, 200, round(time.monotonic() - t0, 1), ""
    except ApiError as exc:
        return None, exc.status, round(time.monotonic() - t0, 1), exc.message[:700]
    except (urllib.error.URLError, OSError, http.client.HTTPException) as exc:
        return None, "no answer", round(time.monotonic() - t0, 1), f"{type(exc).__name__}: {exc}"[:300]


class GrokProvider:
    """Grok (xAI) Responses API transport implementing the ``Provider`` protocol."""

    name: str = "grok"
    api_key_env: str = "XAI_API_KEY"
    default_model_env: str = "XAI_MODEL"
    terms_url: str = TERMS_URL
    reports_cost: bool = True  # ``cost_in_usd_ticks`` in the usage of an answer.

    def __init__(self, api_base: str = API_BASE) -> None:
        """Initialize the Grok provider with an optional API base URL (default ``https://api.x.ai/v1``)."""
        self.api_base = api_base.rstrip("/")

    def validate_request(self, model: str, meta: dict[str, Any]) -> None:
        """Validate ``model`` and Grok-specific brief options before sending any request."""
        _validate_model(model)
        if meta.get("url_context", False):
            raise BriefError("url_context is not supported by the grok provider")
        reasoning_config(meta.get("thinking"))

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
        """Send a brief to ``model`` via xAI ``POST /v1/responses`` (one-piece or streamed).

        If the API rejects ``reasoning`` with HTTP 400 mentioning reasoning, retries once without
        ``reasoning``.
        """
        body = build_request(meta, prompt, attached, model=model, default_system=default_system)
        stream = bool(meta.get("stream", False))
        url = f"{self.api_base}/responses"
        desired_timeout = TOTAL_TIMEOUT if stream else ANSWER_TIMEOUT

        def once(effective_timeout: float) -> list[dict[str, Any]]:
            observed_settings = getattr(log, "record_settings", None)
            if observed_settings is not None:
                observed_settings({k: v for k, v in body.items() if k != "input"})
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
            if exc.status == 400 and "reasoning" in exc.message.lower() and "reasoning" in body:
                body.pop("reasoning")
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
        usage = summary.get("usage") if isinstance(summary.get("usage"), dict) else {}
        block_reason = None if text.strip() else _block_reason_from(merged, summary)
        gen_cfg: dict[str, Any] = {
            "max_output_tokens": body["max_output_tokens"],
            "store": body["store"],
        }
        if "temperature" in body:
            gen_cfg["temperature"] = body["temperature"]
        if "reasoning" in body:
            gen_cfg["reasoning"] = body["reasoning"]

        if summary.get("refusal") or summary.get("finish_reason") == "content_filter":
            completion = "refused"
        elif summary.get("status") == "incomplete":
            completion = "truncated"
        elif summary.get("status") == "completed" and text.strip():
            completion = "complete"
        else:
            completion = "failed"

        return ProviderResult(
            chunks=chunks,
            request_body=body,
            text=text,
            summary=summary,
            model_version=merged.get("model") if isinstance(merged.get("model"), str) else None,
            response_id=merged.get("id") if isinstance(merged.get("id"), str) else None,
            usage=usage,
            tools=[str(t["type"]) for t in body.get("tools", []) if isinstance(t, dict) and "type" in t],
            generation_config=gen_cfg,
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
        """List accessible xAI models via ``GET /v1/models`` and probe text and code-interpreter support."""
        wanted = [_validate_model(m) for m in (meta.get("attach") or [])]
        sleep_fn = sleep or time.sleep
        listing = call_with_retry(
            lambda eff: call("GET", f"{self.api_base}/models", api_key, timeout=eff),
            log,
            sleep=sleep_fn,
            deadline=deadline,
            timeout=LIST_TIMEOUT,
        )
        raw_models = listing.get("data")
        if not isinstance(raw_models, list):
            raise ApiError(0, "unexpected models list response: missing 'data' list")

        models = [
            m
            for m in raw_models
            if isinstance(m, dict) and isinstance(m.get("id"), str) and m["id"].strip()
        ]
        names = [m["id"].strip() for m in models]
        text_candidates = [
            m["id"].strip()
            for m in models
            if _GROK_MODEL_RE.fullmatch(m["id"].strip())
            and not _NON_TEXT_MODEL_RE.search(m["id"].strip())
            and not ("image_price" in m and "prompt_text_token_price" not in m)
        ]
        text_candidates.sort(
            key=lambda n: (
                1 if n.startswith("grok-") else 0,
                [int(x) for x in re.findall(r"\d+", n, re.ASCII)][:2],
                n,
            ),
            reverse=True,
        )
        order = list(dict.fromkeys([*wanted, *text_candidates]))[:PROBE_MAX_MODELS]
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
                "model": name,
                "input": [{"role": "user", "content": "Reply with the single word OK."}],
                "max_output_tokens": 512,
                "store": False,
            }
            resp, row["plain_status"], row["plain_seconds"], note = _probe_call(
                self.api_base, api_key, plain, PROBE_TIMEOUT // 2, deadline
            )
            if resp is not None:
                row["model_version"] = resp.get("model")
                code = {
                    "model": name,
                    "input": [{"role": "user", "content": "Use code execution to print 2**61 % 97."}],
                    "tools": [{"type": "code_interpreter"}],
                    "include": ["code_interpreter_call.outputs"],
                    "max_output_tokens": 4096,
                    "store": False,
                }
                sleep_fn(4)
                resp, row["code_status"], row["code_seconds"], note = _probe_call(
                    self.api_base, api_key, code, PROBE_TIMEOUT, deadline
                )
                if resp is not None:
                    text, summary = render(resp)
                    row["code_execution_ran"] = bool(summary.get("code_execution_ran"))
                    row["correct"] = has_probe_answer(text)
                    row["finish_reason"] = summary.get("finish_reason")
                    usage = summary.get("usage") if isinstance(summary.get("usage"), dict) else {}
                    row["tokens"] = usage.get("total_tokens")
                    if "cost_usd" in usage:
                        row["cost_usd"] = usage["cost_usd"]
            if note:
                row["message"] = note
            rows.append(row)
            sleep_fn(4)

        listed = [
            {
                "model": m["id"].strip(),
                "owned_by": m.get("owned_by"),
                "created": m.get("created"),
                "context_length": m.get("context_length"),
                "capabilities": m.get("capabilities"),
            }
            for m in models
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
            "Models returned by GET /v1/models, then for each candidate text model a plain one-word "
            "request and, if that answered, one code-interpreter request via POST /v1/responses.\n\n"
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
