"""Structured review findings: validate records, pair with checks, and triage escalations.

A reviewer ends its answer with one fenced JSON block holding a ``review-findings/1`` object;
a second reviewer (checker) ends its answer with one fenced JSON block holding a
``review-checks/1`` object giving a verdict on every finding. This module validates recorded
answers (Markdown records or bare ``.json`` files), pairs checks with findings, and renders a
triage report separating:

- **Escalated**: disagreements, unchecked findings, unverifiable findings at or above the
  configured escalation severities, critical and high findings even when both readers agree,
  decision-relevant findings, new findings from the checker,
  and a deterministic SHA-256-seeded random spot-check of findings that would be accepted.
- **Accepted**: findings both reviewers agreed on that were not escalated.
- **Unverified (not escalated)**: low-severity ``cannot_verify`` findings that were not
  escalated, kept distinct from accepted findings.

Immutable historical records that fail schema validation can be pinned by file SHA-256 in a
known-invalid allowlist passed with ``--known``. The list must live outside the repository under
review, so a change being reviewed cannot add its own exceptions.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from collections.abc import Collection
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from review_ledger import accuracy, decisions, importers, pr_comment
from review_ledger._sarif import render_sarif
from review_ledger._security import SecretFilter, checked_path, terminal_text
from review_ledger.brief import _atomic_write_text, _git_file, _revision_files, _verify_git_ref
from review_ledger.providers import BriefError

FINDINGS_SCHEMA = "review-findings/1"
CHECKS_SCHEMA = "review-checks/1"
#: Every record that ``validate()`` accepts. Decisions are read from ``.json`` files only.
SCHEMAS: tuple[str, ...] = (FINDINGS_SCHEMA, CHECKS_SCHEMA, decisions.DECISIONS_SCHEMA)
SCAN_SUMMARY_SCHEMA = "review-ledger-scan-summary/1"
SEVERITIES: tuple[str, ...] = ("critical", "high", "medium", "low", "info")
FINDING_VERDICTS: tuple[str, ...] = ("defect", "gap", "question", "confirmed")
CHECK_VERDICTS: tuple[str, ...] = ("agree", "disagree", "cannot_verify")
ID_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9_.-]{0,63}\Z", re.ASCII)
FILE_LINE_RE = re.compile(
    r"\A(?:none|[^\x00-\x1f:\s](?:[^\x00-\x1f:]*[^\x00-\x1f:\s])?(?::([1-9][0-9]*)(?:-([1-9][0-9]*))?)?)\Z",
    re.ASCII,
)
COMMIT_HEX_RE = re.compile(r"\A[0-9a-f]{7,64}\Z", re.ASCII)
DEFAULT_ESCALATION_SEVERITIES: frozenset[str] = frozenset({"critical", "high", "medium"})
#: A person reads these even when the checker agrees: two readers agreeing is not proof.
AGREED_ESCALATION_SEVERITIES: frozenset[str] = frozenset({"critical", "high"})
DEFAULT_SAMPLE_SIZE: int = 1
#: Where earlier versions looked for the allowlist by default. It is no longer read
#: automatically; ``triage scan`` only prints a note when it finds one.
OLD_DEFAULT_KNOWN = Path("reviews/known-invalid.json")
SHA256_RE = re.compile(r"\A[0-9a-f]{64}\Z", re.ASCII)
JSON_SCHEMA_DRAFT = "https://json-schema.org/draft/2020-12/schema"

_OPEN_FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_CLOSE_FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})[ \t]*$")


class FormatError(ValueError):
    """Raised when a review record, triage input, or known-invalid list violates the schema."""


@dataclass(frozen=True)
class FencedBlock:
    """A complete Markdown fenced code block with its info string, body, and character span."""

    info: str
    lang: str
    content: str
    start: int
    end: int


def _scan_fenced_blocks(text: str) -> tuple[list[FencedBlock], FencedBlock | None]:
    """Scan Markdown fenced code blocks, returning ``(complete_blocks, trailing_unclosed_block)``."""
    blocks: list[FencedBlock] = []
    open_char: str | None = None
    open_len = 0
    open_info = ""
    open_start = 0
    body_lines: list[str] = []

    offset = 0
    for line_with_end in text.splitlines(keepends=True):
        line = line_with_end.rstrip("\r\n")
        line_end = offset + len(line_with_end)

        if open_char is None:
            match = _OPEN_FENCE_RE.match(line)
            if match:
                fence, raw_info = match.group(1), match.group(2)
                char = fence[0]
                # CommonMark: backtick fence info strings cannot contain backticks
                if char == "`" and "`" in raw_info:
                    offset = line_end
                    continue
                open_char = char
                open_len = len(fence)
                open_info = raw_info.strip()
                open_start = offset
                body_lines = []
        else:
            close = _CLOSE_FENCE_RE.match(line)
            if close and close.group(1)[0] == open_char and len(close.group(1)) >= open_len:
                lang = open_info.split()[0].lower() if open_info else ""
                blocks.append(
                    FencedBlock(
                        info=open_info,
                        lang=lang,
                        content="".join(body_lines),
                        start=open_start,
                        end=line_end,
                    )
                )
                open_char = None
                open_len = 0
                open_info = ""
                body_lines = []
            else:
                body_lines.append(line_with_end)
        offset = line_end

    unclosed: FencedBlock | None = None
    if open_char is not None:
        lang = open_info.split()[0].lower() if open_info else ""
        unclosed = FencedBlock(
            info=open_info,
            lang=lang,
            content="".join(body_lines),
            start=open_start,
            end=offset,
        )
    return blocks, unclosed


def iter_fenced_blocks(text: str) -> list[FencedBlock]:
    """Parse complete Markdown fenced code blocks using a line-by-line state machine.

    Tracks opening/closing fence character (backtick or tilde), fence length (>= 3), up to
    3 leading spaces on opening and closing fences, and info strings. Unclosed fences at EOF
    are ignored.
    """
    return _scan_fenced_blocks(text)[0]


def iter_json_blocks(text: str) -> list[FencedBlock]:
    """Return all complete fenced code blocks whose language tag is empty or ``json``."""
    return [b for b in iter_fenced_blocks(text) if b.lang in ("", "json")]


def _unclosed_json_block(text: str) -> FencedBlock | None:
    """Return a trailing unclosed fenced block if its language tag is empty or ``json``."""
    _, unclosed = _scan_fenced_blocks(text)
    if unclosed is not None and unclosed.lang in ("", "json"):
        return unclosed
    return None


def _valid_file_line(value: str) -> bool:
    """Return ``True`` when ``value`` is ``none``, ``path``, ``path:line``, or ``path:start-end``."""
    match = FILE_LINE_RE.fullmatch(value)
    if not match:
        return False
    start_s, end_s = match.group(1), match.group(2)
    return not (start_s is not None and end_s is not None and int(start_s) > int(end_s))


def _need(obj: dict[str, Any], key: str, kind: type | tuple[type, ...], where: str) -> Any:
    if key not in obj:
        raise FormatError(f"{where}: missing {key!r}")
    val = obj[key]
    if not isinstance(val, kind) or (isinstance(val, bool) and kind is not bool):
        raise FormatError(f"{where}: {key!r} has the wrong type")
    return val


FINDING_KEYS = frozenset({
    "finding_id", "file_line", "severity", "claim", "verdict", "patch", "decision_relevant",
})
CHECK_KEYS = frozenset({"finding_id", "verdict", "reason", "file_line"})
SUBJECT_KEYS = frozenset({"commit", "files"})
FINDINGS_DOC_KEYS = frozenset({"schema", "review_id", "reader", "subject", "findings"})
CHECKS_DOC_KEYS = frozenset({
    "schema", "review_id", "reader", "checks_review", "findings_sha256", "subject_commit",
    "checks", "new_findings",
})


def _known_keys(obj: dict[str, Any], allowed: frozenset[str], where: str) -> None:
    """Reject keys the schema does not define, so a typo or an added field is not silently ignored."""
    unknown = sorted(str(key) for key in obj.keys() - allowed)
    if unknown:
        raise FormatError(f"{where}: unknown key(s) {', '.join(map(repr, unknown))}")


def _text(obj: dict[str, Any], key: str, where: str, *, empty: bool = False) -> str:
    val = _need(obj, key, str, where)
    if not empty and not val.strip():
        raise FormatError(f"{where}: {key!r} is empty")
    return val


def _finding(item: Any, where: str) -> dict[str, Any]:
    if not isinstance(item, dict):
        raise FormatError(f"{where}: not an object")
    fid = _text(item, "finding_id", where)
    if not ID_RE.fullmatch(fid):
        raise FormatError(f"{where}: finding_id {fid!r} is not a short id")
    where = f"{where} ({fid})"
    _known_keys(item, FINDING_KEYS, where)
    if not _valid_file_line(_text(item, "file_line", where)):
        raise FormatError(f"{where}: file_line must be path, path:line, path:a-b or none")
    if _text(item, "severity", where) not in SEVERITIES:
        raise FormatError(f"{where}: severity must be one of {', '.join(SEVERITIES)}")
    _text(item, "claim", where)
    if _text(item, "verdict", where) not in FINDING_VERDICTS:
        raise FormatError(f"{where}: verdict must be one of {', '.join(FINDING_VERDICTS)}")
    if "patch" not in item or not (item["patch"] is None or isinstance(item["patch"], str)):
        raise FormatError(f"{where}: patch must be a string or null")
    if not isinstance(item.get("decision_relevant", False), bool):
        raise FormatError(f"{where}: decision_relevant must be true or false")
    return item


def _unique(items: list[dict[str, Any]], where: str) -> None:
    seen: set[str] = set()
    for item in items:
        if item["finding_id"] in seen:
            raise FormatError(f"{where}: finding_id {item['finding_id']!r} appears twice")
        seen.add(item["finding_id"])


def validate(doc: Any, *, legacy: bool = False) -> str:
    """Validate a findings, checks or decisions dict and return its schema name."""
    if not isinstance(doc, dict):
        raise FormatError("not a JSON object")
    schema = _text(doc, "schema", "top")
    if schema == decisions.DECISIONS_SCHEMA:
        try:
            decisions.validate(doc)
        except decisions.DecisionError as exc:
            raise FormatError(str(exc)) from None
        return schema
    review_id = _text(doc, "review_id", "top")
    if not ID_RE.fullmatch(review_id):
        raise FormatError(f"top: review_id {review_id!r} is not a short id")
    _text(doc, "reader", "top")
    if schema == FINDINGS_SCHEMA:
        _known_keys(doc, FINDINGS_DOC_KEYS, "top")
        subject = _need(doc, "subject", dict, "top")
        _known_keys(subject, SUBJECT_KEYS, "subject")
        _text(subject, "commit", "subject")
        files = _need(subject, "files", list, "subject")
        if not files or not all(isinstance(x, str) and x.strip() for x in files):
            raise FormatError("subject: files must be a non-empty list of paths")
        found = [_finding(f, f"findings[{i}]") for i, f in enumerate(_need(doc, "findings", list, "top"))]
        _unique(found, "findings")
        return schema
    if schema == CHECKS_SCHEMA:
        _known_keys(doc, CHECKS_DOC_KEYS, "top")
        checks_review = _text(doc, "checks_review", "top")
        if not ID_RE.fullmatch(checks_review):
            raise FormatError(f"top: checks_review {checks_review!r} is not a short id")
        if not legacy or "findings_sha256" in doc or "subject_commit" in doc:
            if not SHA256_RE.fullmatch(_text(doc, "findings_sha256", "top")):
                raise FormatError("top: findings_sha256 must be 64 lowercase hex digits")
            if not COMMIT_HEX_RE.fullmatch(_text(doc, "subject_commit", "top")):
                raise FormatError("top: subject_commit must be a lowercase Git revision in hex")
        checks = _need(doc, "checks", list, "top")
        for i, check in enumerate(checks):
            where = f"checks[{i}]"
            if not isinstance(check, dict):
                raise FormatError(f"{where}: not an object")
            cfid = _text(check, "finding_id", where)
            if not ID_RE.fullmatch(cfid):
                raise FormatError(f"{where}: finding_id {cfid!r} is not a short id")
            _known_keys(check, CHECK_KEYS, f"{where} ({cfid})")
            if _text(check, "verdict", where) not in CHECK_VERDICTS:
                raise FormatError(f"{where}: verdict must be one of {', '.join(CHECK_VERDICTS)}")
            _text(check, "reason", where)
            if "file_line" in check and not (
                isinstance(check["file_line"], str) and _valid_file_line(check["file_line"])
            ):
                raise FormatError(f"{where}: file_line must be path, path:line, path:a-b or none")
        _unique(checks, "checks")
        new = [
            _finding(f, f"new_findings[{i}]")
            for i, f in enumerate(_need(doc, "new_findings", list, "top"))
        ]
        _unique(new, "new_findings")
        return schema
    raise FormatError(f"schema must be {', '.join(SCHEMAS)}, not {schema!r}")


def _mentions_schema(text: str) -> bool:
    return FINDINGS_SCHEMA in text or CHECKS_SCHEMA in text


def load(path: Path, *, legacy: bool = False) -> tuple[dict[str, Any], str]:
    """Load and validate a review record and return ``(document, file_sha256)``.

    A ``.json`` file must contain the JSON object directly. Any other file (such as Markdown)
    must contain at least one fenced ``json`` or untagged block with a findings or checks schema;
    if more than one is present, the last one is used. Decisions are read from ``.json`` only.
    """
    return _load_snapshot(path, checked_path(path).read_bytes(), legacy=legacy)


def _load_snapshot(
    path: Path, raw: bytes, *, legacy: bool, expected_id: str | None = None,
) -> tuple[dict[str, Any], str]:
    sha = hashlib.sha256(raw).hexdigest()
    text = raw.decode("utf-8").replace("\r\n", "\n")
    SecretFilter().check(text)
    if path.suffix.lower() == ".json":
        try:
            doc = json.loads(text)
        except json.JSONDecodeError as exc:
            raise FormatError(f"{path}: invalid JSON: {exc}") from None
        SecretFilter().check(json.dumps(doc, ensure_ascii=False))
        validate(doc, legacy=legacy)
        if expected_id is not None:
            _expect_id(path, doc, expected_id)
        return doc, sha

    unclosed = _unclosed_json_block(text)
    if unclosed is not None and _mentions_schema(unclosed.content):
        raise FormatError(f"{path}: unclosed fenced JSON block with review schema")

    schema_blocks: list[tuple[dict[str, Any] | None, str | None]] = []
    review_blocks: list[FencedBlock] = []
    for block in iter_json_blocks(text):
        try:
            doc = json.loads(block.content)
        except json.JSONDecodeError as exc:
            if _mentions_schema(block.content):
                schema_blocks.append((None, str(exc)))
                review_blocks.append(block)
            continue
        if isinstance(doc, dict) and doc.get("schema") in (FINDINGS_SCHEMA, CHECKS_SCHEMA):
            schema_blocks.append((doc, None))
            review_blocks.append(block)
    if not schema_blocks:
        raise FormatError(f"{path}: no ```json block with schema {FINDINGS_SCHEMA} or {CHECKS_SCHEMA}")
    last_doc, last_err = schema_blocks[-1]
    if last_doc is None:
        raise FormatError(f"{path}: invalid JSON in final review block: {last_err}")
    SecretFilter().check(json.dumps(last_doc, ensure_ascii=False))
    validate(last_doc, legacy=legacy)
    if expected_id is not None:
        if len(review_blocks) != 1:
            raise FormatError(
                f"{path}: {len(review_blocks)} findings or checks blocks; the brief asks for exactly one"
            )
        if text[review_blocks[0].end :].strip():
            raise FormatError(
                f"{path}: text after the JSON block; the block must be the last thing in the answer"
            )
        _expect_id(path, last_doc, expected_id)
    return last_doc, sha


def _expect_id(path: Path, doc: dict[str, Any], review_id: str) -> None:
    if doc["review_id"] != review_id:
        raise FormatError(f"{path}: review_id {doc['review_id']!r}, expected {review_id!r}")


def expect_answer(
    path: Path, review_id: str, commit: str | None = None, *, legacy: bool = False,
) -> tuple[dict[str, Any], str]:
    """Strictly validate an expected review answer file (Markdown or ``.json``).

    For Markdown files, verifies there is exactly one findings/checks fenced block and no
    non-whitespace text after it. For ``.json`` files, skips Markdown fence checks. Always
    verifies ``review_id`` and, for findings records given ``commit``, verifies the subject
    commit prefix (at least 7 hex characters).
    """
    doc, sha = _load_snapshot(path, checked_path(path).read_bytes(), legacy=legacy, expected_id=review_id)
    if doc["schema"] == decisions.DECISIONS_SCHEMA:
        raise FormatError(f"{path}: a decision record is not the answer of a reviewer")
    if commit and doc["schema"] == FINDINGS_SCHEMA:
        got = str(doc["subject"].get("commit", "")).lower()
        want = commit.lower()
        if (
            not COMMIT_HEX_RE.fullmatch(got)
            or not COMMIT_HEX_RE.fullmatch(want)
            or not (got.startswith(want) or want.startswith(got))
        ):
            raise FormatError(f"{path}: subject commit {got!r}, expected {want!r}")
    return doc, sha


def random_pick(sha: str, n: int) -> int:
    """Return the deterministic 1-based spot-check index ``1 + int(sha[:8], 16) % n``."""
    if n <= 0:
        raise ValueError("n must be positive")
    return 1 + int(sha[:8], 16) % n


def random_picks(sha: str, n: int, sample_size: int = DEFAULT_SAMPLE_SIZE) -> list[int]:
    """Select ``min(sample_size, n)`` distinct 1-based indices deterministically from ``sha``."""
    if sample_size < 0:
        raise FormatError("sample_size must be non-negative")
    if n <= 0 or sample_size == 0:
        return []
    if sample_size >= n:
        return list(range(1, n + 1))

    picks: list[int] = [random_pick(sha, n)]
    seen = set(picks)
    counter = 1
    while len(picks) < sample_size:
        digest = hashlib.sha256(f"{sha}:{counter}".encode()).hexdigest()
        candidate = 1 + int(digest[:8], 16) % n
        if candidate not in seen:
            seen.add(candidate)
            picks.append(candidate)
        counter += 1
    return sorted(picks)


def parse_severities(raw: str) -> frozenset[str]:
    """Parse a comma-separated list of severity names into a validated ``frozenset``."""
    if not raw.strip():
        return frozenset()
    parts = [p.strip().lower() for p in raw.split(",") if p.strip()]
    unknown = [p for p in parts if p not in SEVERITIES]
    if unknown:
        raise FormatError(
            f"unknown severity {', '.join(unknown)!r}; must be in {', '.join(SEVERITIES)}"
        )
    return frozenset(parts)


def triage(
    findings: dict[str, Any],
    f_sha: str,
    checks: dict[str, Any],
    *,
    checks_sha: str | None = None,
    legacy: bool = False,
    escalation_severities: Collection[str] = DEFAULT_ESCALATION_SEVERITIES,
    sample_size: int = DEFAULT_SAMPLE_SIZE,
) -> dict[str, Any]:
    """Combine a findings object and a checks object into a structured triage report."""
    if validate(findings) != FINDINGS_SCHEMA or validate(checks, legacy=legacy) != CHECKS_SCHEMA:
        raise FormatError("triage needs a findings object and a checks object, in that order")
    if checks["checks_review"] != findings["review_id"]:
        raise FormatError(
            f"the checks are of {checks['checks_review']!r}, the findings are {findings['review_id']!r}"
        )
    if "findings_sha256" in checks:
        if checks["findings_sha256"] != f_sha:
            raise FormatError("checks findings_sha256 does not match the findings record")
        if checks["subject_commit"] != findings["subject"]["commit"]:
            raise FormatError("checks subject_commit does not match the findings revision")
        if checks_sha is None or not SHA256_RE.fullmatch(checks_sha):
            raise FormatError("triage needs the exact checks record SHA-256")
    sev_set = frozenset(escalation_severities)
    unknown_sevs = sorted(sev_set - set(SEVERITIES))
    if unknown_sevs:
        raise FormatError(
            f"unknown escalation severities {unknown_sevs!r}; must be in {', '.join(SEVERITIES)}"
        )
    if sample_size < 0:
        raise FormatError("sample_size must be non-negative")

    by_id = {c["finding_id"]: c for c in checks["checks"]}
    known = {f["finding_id"] for f in findings["findings"]}
    unknown = sorted(set(by_id) - known)
    rows: list[dict[str, Any]] = []
    for f in findings["findings"]:
        c = by_id.get(f["finding_id"])
        verdict = c["verdict"] if c else "unchecked"
        reasons: list[str] = []
        if verdict == "disagree":
            reasons.append("disagreement")
        if verdict == "unchecked":
            reasons.append("not checked")
        if verdict == "cannot_verify" and f["severity"] in sev_set:
            reasons.append(f"checker could not verify a {f['severity']} finding")
        if verdict == "agree" and f["severity"] in AGREED_ESCALATION_SEVERITIES:
            reasons.append(f"{f['severity']} finding: a person confirms it even when both readers agree")
        if f.get("decision_relevant"):
            reasons.append("decision relevant")
        rows.append(
            {
                "finding_id": f["finding_id"],
                "severity": f["severity"],
                "file_line": f["file_line"],
                "claim": f["claim"],
                "finding_verdict": f["verdict"],
                "patch": f["patch"],
                "check": verdict,
                "check_reason": c["reason"] if c else "",
                "check_file_line": (c or {}).get("file_line", ""),
                "escalated": reasons,
            }
        )

    # Sample only what no person would read otherwise: the findings about to be accepted.
    to_accept = [n for n, r in enumerate(rows, 1) if r["check"] == "agree" and not r["escalated"]]
    picks = [to_accept[i - 1] for i in random_picks(f_sha, len(to_accept), sample_size=sample_size)]
    for pick in picks:
        rows[pick - 1]["escalated"].append("random spot-check")

    new = [{**f, "escalated": ["new finding of the checker"]} for f in checks.get("new_findings") or []]
    return {
        "findings_review": findings["review_id"],
        "findings_reader": findings["reader"],
        "findings_sha256": f_sha,
        "subject": findings["subject"],
        "checks_review": checks["review_id"],
        "checks_reader": checks["reader"],
        "checks_sha256": checks_sha,
        "checks_bound": "findings_sha256" in checks,
        "escalation_severities": sorted(sev_set, key=SEVERITIES.index),
        "sample_size": sample_size,
        "random_pick": picks[0] if picks else 0,
        "random_picks": picks,
        "unknown_check_ids": unknown,
        "counts": {
            "findings": len(rows),
            "accepted": sum(r["check"] == "agree" and not r["escalated"] for r in rows),
            "escalated": sum(bool(r["escalated"]) for r in rows) + len(new),
            "disagree": sum(r["check"] == "disagree" for r in rows),
            "cannot_verify": sum(r["check"] == "cannot_verify" for r in rows),
            "unchecked": sum(r["check"] == "unchecked" for r in rows),
            "new_findings": len(new),
        },
        "rows": rows,
        "new_findings": new,
    }


def _inline(value: Any) -> str:
    plain = " ".join(str(value if value is not None else "").split())
    plain = "".join(ch if ch.isprintable() else "\ufffd" for ch in plain)
    return re.sub(r"[&<>\[\]`!*~\\]", lambda match: f"&#{ord(match[0])};", plain)


def _cell(value: Any) -> str:
    return _inline(value).replace("|", "\\|")


def render_md(report: dict[str, Any]) -> str:
    """Render a triage report dict as Markdown with separate Escalated, Accepted, and Unverified sections."""
    c = report["counts"]
    picks = report.get("random_picks")
    if picks is None:
        pick = report.get("random_pick", 0)
        picks = [pick] if pick else []
    if picks:
        pick_label = ", ".join(str(p) for p in picks)
        spot_line = f"- Random spot-check: finding {pick_label} of {c['findings']}"
    elif report.get("sample_size") and c["findings"]:
        spot_line = "- Random spot-check: none (no accepted finding to sample)"
    else:
        spot_line = f"- Random spot-check: none (0 of {c['findings']})"

    files_str = ", ".join(_inline(f) for f in report["subject"]["files"])
    out = [
        f"# Triage of {_inline(report['findings_review'])} checked by {_inline(report['checks_review'])}",
        "",
        (
            f"- Findings: {_inline(report['findings_reader'])}, record SHA-256 "
            f"`{_inline(report['findings_sha256'])}`; "
            f"subject {files_str} at {_inline(report['subject']['commit'])}"
        ),
        f"- Checks: {_inline(report['checks_reader'])}, record SHA-256 "
        f"`{_inline(report.get('checks_sha256') or 'unavailable')}`"
        + ("" if report.get("checks_bound") else " (legacy record without a findings digest)"),
        (
            f"- {c['findings']} findings: {c['accepted']} accepted (both readers agree; not verified), "
            f"{c['disagree']} disputed, {c['cannot_verify']} not verifiable, {c['unchecked']} unchecked; "
            f"{c['new_findings']} new from the checker. Escalated: {c['escalated']}."
        ),
        spot_line,
    ]
    if report["unknown_check_ids"]:
        unknown_str = ", ".join(_inline(u) for u in report["unknown_check_ids"])
        out.append(f"- Checks of ids the review does not have: {unknown_str}")
    if report.get("sample_size") == 0 and c["findings"]:
        out.append("- Spot-check turned off (`--sample-size 0`): no agreed finding was sampled for a person.")

    out += [
        "",
        "## Escalated",
        "",
        "| Id | Severity | Where | Claim | Check | Checker's reason | Why |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    for r in report["rows"]:
        if r["escalated"]:
            out.append(
                f"| {_cell(r['finding_id'])} | {_cell(r['severity'])} | {_cell(r['file_line'])} | "
                f"{_cell(r['claim'])} | {_cell(r['check'])} | {_cell(r['check_reason'])} | "
                f"{'; '.join(_cell(x) for x in r['escalated'])} |"
            )
    for f in report["new_findings"]:
        out.append(
            f"| {_cell(f['finding_id'])} | {_cell(f['severity'])} | {_cell(f['file_line'])} | "
            f"{_cell(f['claim'])} | new | | {'; '.join(_cell(x) for x in f['escalated'])} |"
        )

    out += [
        "",
        "## Accepted",
        "",
        "| Id | Severity | Where | Claim |",
        "| --- | --- | --- | --- |",
    ]
    for r in report["rows"]:
        if not r["escalated"] and r["check"] == "agree":
            out.append(
                f"| {_cell(r['finding_id'])} | {_cell(r['severity'])} | "
                f"{_cell(r['file_line'])} | {_cell(r['claim'])} |"
            )

    unverified = [r for r in report["rows"] if not r["escalated"] and r["check"] != "agree"]
    if unverified:
        out += [
            "",
            "## Unverified (not escalated)",
            "",
            "| Id | Severity | Where | Claim | Check | Checker's reason |",
            "| --- | --- | --- | --- | --- | --- |",
        ]
        for r in unverified:
            out.append(
                f"| {_cell(r['finding_id'])} | {_cell(r['severity'])} | {_cell(r['file_line'])} | "
                f"{_cell(r['claim'])} | {_cell(r['check'])} | {_cell(r['check_reason'])} |"
            )

    return "\n".join(out) + "\n"


def load_known(path: Path) -> dict[tuple[Path, str], str]:
    """Load known-invalid allowances keyed by normalized path (relative to cwd) and digest."""
    doc = json.loads(checked_path(path).read_text(encoding="utf-8"))
    records = doc.get("records") if isinstance(doc, dict) else None
    if not isinstance(records, list):
        raise FormatError(f"{path}: needs a list 'records'")
    known: dict[tuple[Path, str], str] = {}
    seen_paths: set[Path] = set()
    for i, rec in enumerate(records):
        where = f"{path}: records[{i}]"
        if not isinstance(rec, dict):
            raise FormatError(f"{where}: not an object")
        sha = _text(rec, "sha256", where)
        if not SHA256_RE.fullmatch(sha):
            raise FormatError(f"{where}: sha256 must be 64 lowercase hex digits")
        normalized = Path(_text(rec, "path", where)).resolve()
        if normalized in seen_paths:
            raise FormatError(f"{where}: duplicate known-invalid path {normalized}")
        seen_paths.add(normalized)
        known[normalized, sha] = _text(rec, "reason", where)
    return known


def _git_toplevel(directory: Path) -> Path | None:
    """Return the Git work tree that contains ``directory``, or ``None`` outside Git."""
    import subprocess  # local: only allowlist checks need it

    probe = directory if directory.is_dir() else directory.parent
    try:
        out = subprocess.run(
            ["git", "-C", str(probe), "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0 or not out.stdout.strip():
        return None
    return Path(out.stdout.strip()).resolve()


def _reviewed_tree_containing(known: Path, dirs: list[Path], root: Path | None) -> Path | None:
    """Return the reviewed tree (``root`` or the Git work tree of a scanned dir) holding ``known``."""
    target = known.resolve()
    trees = [root.resolve()] if root is not None else []
    trees += [top for d in dirs if (top := _git_toplevel(d.resolve())) is not None]
    for tree in trees:
        if target == tree or tree in target.parents:
            return tree
    return None


def _is_scan_summary(path: Path) -> bool:
    """Return ``True`` if ``path`` is a summary file written by an earlier ``scan --summary-json``."""
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(doc, dict) and doc.get("schema") == SCAN_SUMMARY_SCHEMA


def scan(
    dirs: list[Path],
    write: bool,
    known: dict[tuple[Path, str], str] | None = None,
    *,
    legacy: bool = False,
    generated: bool = False,
    escalation_severities: Collection[str] = DEFAULT_ESCALATION_SEVERITIES,
    sample_size: int = DEFAULT_SAMPLE_SIZE,
    root: Path | None = None,
    revision: str | None = None,
    output_dir: Path | None = None,
    summary: dict[str, Any] | None = None,
    summary_path: Path | None = None,
) -> tuple[list[str], list[str]]:
    """Validate and pair all review records under ``dirs``. Returns ``(log_lines, errors)``.

    When ``summary`` is a dict, it is filled with counts of what the scan found (see
    ``SCAN_SUMMARY_SCHEMA``), so a caller can report them without parsing the log lines.
    ``summary_path`` is where the caller will write that summary. The scan refuses to run, before it
    writes anything, if that path is a file it reads or a report it would write.
    """
    sev_set = frozenset(escalation_severities)
    unknown_sevs = sorted(sev_set - set(SEVERITIES))
    if unknown_sevs:
        raise FormatError(
            f"unknown escalation severities {unknown_sevs!r}; must be in {', '.join(SEVERITIES)}"
        )
    if sample_size < 0:
        raise FormatError("sample_size must be non-negative")

    if revision is not None and root is None:
        raise FormatError("a Git revision requires an approved repository root")
    if output_dir is not None and not write:
        raise FormatError("--output-dir requires --write")
    if revision is not None and write and output_dir is None:
        raise FormatError("revision reports must be written to a separate approved output directory")
    if root is not None:
        root = checked_path(root)
    if revision is not None and root is not None:
        revision = _verify_git_ref(root, revision)
    if output_dir is not None:
        output_dir = checked_path(output_dir)
        if revision is not None and root is not None and output_dir.is_relative_to(root):
            raise FormatError("revision report output must be outside the repository")
    secrets = SecretFilter()
    lines: list[str] = []
    errors: list[str] = []
    known_map = known or {}
    used: set[tuple[Path, str]] = set()
    findings: dict[str, tuple[Path, dict[str, Any], str]] = {}
    checks: dict[str, tuple[Path, dict[str, Any], str]] = {}
    decided: dict[str, tuple[Path, dict[str, Any]]] = {}

    seen_paths: set[Path] = set()
    candidates: list[Path] = []
    for d in dirs:
        try:
            directory = checked_path(d, root)
            if revision is not None and root is not None:
                paths = _revision_files(root, revision, directory, None, require_dir=True)
            elif directory.is_dir():
                paths = sorted(d.rglob("*"))
            else:
                errors.append(f"{d}: not a directory")
                continue
            for p in paths:
                if ".runs" in p.relative_to(directory if revision is not None else d).parts:
                    continue
                checked = checked_path(p, directory) if revision is None else p
                if p.suffix.lower() not in (".md", ".json") or (revision is None and not checked.is_file()):
                    continue
                if checked not in seen_paths:
                    seen_paths.add(checked)
                    candidates.append(p)
        except (OSError, ValueError, BriefError) as exc:
            errors.append(f"{d}: {exc}")
    candidates.sort()
    summary_key = summary_path.resolve() if summary_path is not None else None
    if summary_key is not None:
        for path in candidates:
            if path.resolve() == summary_key and not _is_scan_summary(path):
                raise FormatError(f"--summary-json would overwrite the scanned file {path}")

    for path in candidates:
        if path.name.lower().endswith(".triage.md"):
            continue
        try:
            if revision is not None and root is not None:
                snapshot = _git_file(root, revision, path, None)
                if snapshot is None:
                    raise FormatError("not a regular file at the selected revision")
            else:
                snapshot = checked_path(path, root).read_bytes()
            head = snapshot.decode("utf-8", errors="replace").replace("\r\n", "\n")
            secrets.check(head)
        except (OSError, FormatError, BriefError) as exc:
            errors.append(f"{path}: {exc}")
            continue
        is_json = path.suffix.lower() == ".json"
        expected_id = path.stem if generated else None
        if not _mentions_schema(head):
            if decisions.DECISIONS_SCHEMA not in head:
                continue
            if not is_json:
                if any(decisions.DECISIONS_SCHEMA in b.content for b in iter_json_blocks(head)):
                    lines.append(f"ignored {path}: decisions count only in a .json file of their own")
                continue
        if is_json:
            try:
                top = json.loads(head)
            except json.JSONDecodeError:
                top = None
            else:
                if not isinstance(top, dict) or top.get("schema") not in SCHEMAS:
                    continue
                if generated and top["schema"] == decisions.DECISIONS_SCHEMA:
                    expected_id = path.stem.removesuffix(".decisions")
        else:
            unclosed = _unclosed_json_block(head)
            has_unclosed_schema = unclosed is not None and _mentions_schema(unclosed.content)
            has_closed_schema = any(_mentions_schema(b.content) for b in iter_json_blocks(head))
            if not has_unclosed_schema and not has_closed_schema and not generated:
                lines.append(f"no block yet {path}")
                continue
        try:
            doc, sha = _load_snapshot(
                path, snapshot, legacy=legacy, expected_id=expected_id,
            )
        except BriefError as exc:
            errors.append(f"{path}: {exc}")
            continue
        except (FormatError, ValueError) as exc:
            file_sha = hashlib.sha256(snapshot).hexdigest()
            key = (path.resolve(), file_sha)
            if key in known_map:
                used.add(key)
                lines.append(f"known invalid {path} sha256 {file_sha}: {exc} (kept: {known_map[key]})")
            else:
                errors.append(f"{path}: {exc}")
            continue
        if doc["schema"] == FINDINGS_SCHEMA:
            if doc["review_id"] in findings:
                errors.append(
                    f"{path}: review_id {doc['review_id']} is also in {findings[doc['review_id']][0]}"
                )
                continue
            findings[doc["review_id"]] = (path, doc, sha)
        elif doc["schema"] == decisions.DECISIONS_SCHEMA:
            if doc["review_id"] in decided:
                errors.append(
                    f"{path}: decisions about {doc['review_id']} are also in {decided[doc['review_id']][0]}"
                )
                continue
            decided[doc["review_id"]] = (path, doc)
        else:
            review_id = doc["review_id"]
            if review_id in checks:
                errors.append(f"{path}: review_id {review_id} is also in {checks[review_id][0]}")
                continue
            checks[review_id] = (path, doc, sha)
        lines.append(f"ok {path} {doc['schema']} {doc['review_id']}")

    written_outputs: dict[Path, Path] = {}
    pending: list[tuple[Path, str]] = []
    paired = 0
    escalated = 0
    for path, cdoc, csha in checks.values():
        if cdoc["checks_review"] not in findings:
            lines.append(f"waiting {path}: no findings record {cdoc['checks_review']} yet")
            continue
        fpath, fdoc, fsha = findings[cdoc["checks_review"]]
        try:
            report = triage(
                fdoc,
                fsha,
                cdoc,
                checks_sha=csha,
                legacy=legacy,
                escalation_severities=sev_set,
                sample_size=sample_size,
            )
        except FormatError as exc:
            errors.append(f"{path}: {exc}")
            continue
        c = report["counts"]
        paired += 1
        escalated += c["escalated"]
        lines.append(
            f"triage {fdoc['review_id']} x {cdoc['review_id']}: {c['findings']} findings, "
            f"{c['accepted']} accepted, escalated {c['escalated']}"
        )
        if write:
            name = path.name.rsplit(".", 1)[0] + ".triage.md"
            out = output_dir / name if output_dir else path.with_name(name)
            try:
                out_key = checked_path(out, output_dir or path.parent, output=True)
            except (ValueError, OSError) as exc:
                errors.append(f"{path}: {exc}")
                continue
            if out_key in written_outputs:
                errors.append(f"{path}: triage output {out} collides with {written_outputs[out_key]}")
                continue
            if out_key == summary_key:
                raise FormatError(f"--summary-json would overwrite the triage report {out}")
            written_outputs[out_key] = path
            label = f"# Triage ({_inline(fpath.name)} x {_inline(path.name)}) of"
            md = secrets.text(render_md(report).replace("# Triage of", label, 1))
            pending.append((out, md))

    for review_id, (path, ddoc) in decided.items():
        if review_id not in findings:
            lines.append(f"waiting {path}: no findings record {review_id} yet")
            continue
        _, fdoc, fsha = findings[review_id]
        try:
            newest = decisions.match(ddoc, fdoc, fsha)
        except decisions.DecisionError as exc:
            errors.append(f"{path}: {exc}")
            continue
        lines.append(f"decisions {review_id}: {decisions.summary(newest, fdoc)}")

    for path, sha in sorted(set(known_map) - used):
        lines.append(f"known entry not seen sha256 {sha} at {path}")
    if not errors:
        for out, md in pending:
            if not out.exists() or out.read_text(encoding="utf-8") != md:
                _atomic_write_text(out, md)
                lines.append(f"wrote {out}")
    if summary is not None:
        summary.clear()
        summary.update(
            {
                "schema": SCAN_SUMMARY_SCHEMA,
                "records_validated": len(findings) + len(checks) + len(decided),
                "findings_records": len(findings),
                "checks_records": len(checks),
                "decisions_records": len(decided),
                "paired_triages": paired,
                "escalated_items": escalated,
                "known_invalid_matches": len(used),
                "errors": len(errors),
            }
        )
    return lines, errors


def _shared_schema_defs() -> dict[str, Any]:
    """Return shared JSON Schema Draft 2020-12 ``$defs`` matching ``validate()``."""
    return {
        "non_empty_text": {
            "type": "string",
            "pattern": r"\S",
        },
        "short_id": {
            "type": "string",
            "pattern": r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$",
        },
        "file_line": {
            "type": "string",
            "pattern": (
                r"^(?:none|[^\u0000-\u0020:](?:[^\u0000-\u001f:]*[^\u0000-\u0020:])?"
                r"(?::[1-9][0-9]*(?:-[1-9][0-9]*)?)?)$"
            ),
            "description": (
                "File location ('none', 'path', 'path:line', or 'path:start-end'); "
                "when a range is given, start must be <= end."
            ),
        },
        "finding": {
            "type": "object",
            "additionalProperties": False,
            "required": ["finding_id", "file_line", "severity", "claim", "verdict", "patch"],
            "properties": {
                "finding_id": {"$ref": "#/$defs/short_id"},
                "file_line": {"$ref": "#/$defs/file_line"},
                "severity": {"type": "string", "enum": list(SEVERITIES)},
                "claim": {"$ref": "#/$defs/non_empty_text"},
                "verdict": {"type": "string", "enum": list(FINDING_VERDICTS)},
                "patch": {"type": ["string", "null"]},
                "decision_relevant": {"type": "boolean"},
            },
        },
    }


def findings_json_schema() -> dict[str, Any]:
    """Return a JSON Schema Draft 2020-12 definition for ``review-findings/1`` records."""
    return {
        "$schema": JSON_SCHEMA_DRAFT,
        "$id": "urn:review-ledger:schema:review-findings:1",
        "title": FINDINGS_SCHEMA,
        "description": (
            "Structured findings emitted by Reviewer A. "
            "All finding_id entries must be unique and file_line ranges must satisfy start <= end."
        ),
        "type": "object",
        "additionalProperties": False,
        "required": ["schema", "review_id", "reader", "subject", "findings"],
        "properties": {
            "schema": {"const": FINDINGS_SCHEMA},
            "review_id": {"$ref": "#/$defs/short_id"},
            "reader": {"$ref": "#/$defs/non_empty_text"},
            "subject": {
                "type": "object",
                "additionalProperties": False,
                "required": ["commit", "files"],
                "properties": {
                    "commit": {"$ref": "#/$defs/non_empty_text"},
                    "files": {
                        "type": "array",
                        "minItems": 1,
                        "items": {"$ref": "#/$defs/non_empty_text"},
                    },
                },
            },
            "findings": {
                "type": "array",
                "description": "Findings with unique finding_id values.",
                "items": {"$ref": "#/$defs/finding"},
            },
        },
        "$defs": _shared_schema_defs(),
    }


def checks_json_schema(*, legacy: bool = False) -> dict[str, Any]:
    """Return a JSON Schema Draft 2020-12 definition for ``review-checks/1`` records."""
    defs = _shared_schema_defs()
    defs["sha256_hex"] = {"type": "string", "pattern": "^[0-9a-f]{64}$"}
    defs["commit_hex"] = {"type": "string", "pattern": "^[0-9a-f]{7,64}$"}
    defs["check"] = {
        "type": "object",
        "additionalProperties": False,
        "required": ["finding_id", "verdict", "reason"],
        "properties": {
            "finding_id": {"$ref": "#/$defs/short_id"},
            "verdict": {"type": "string", "enum": list(CHECK_VERDICTS)},
            "reason": {"$ref": "#/$defs/non_empty_text"},
            "file_line": {"$ref": "#/$defs/file_line"},
        },
    }
    required = ["schema", "review_id", "reader", "checks_review"]
    if not legacy:
        required.extend(["findings_sha256", "subject_commit"])
    required.extend(["checks", "new_findings"])

    schema: dict[str, Any] = {
        "$schema": JSON_SCHEMA_DRAFT,
        "$id": "urn:review-ledger:schema:review-checks:1",
        "title": CHECKS_SCHEMA,
        "description": (
            "Structured verification checks emitted by Reviewer B. "
            "Entries in checks and new_findings must each have unique finding_id values, "
            "and file_line ranges must satisfy start <= end."
        ),
        "type": "object",
        "additionalProperties": False,
        "required": required,
        "properties": {
            "schema": {"const": CHECKS_SCHEMA},
            "review_id": {"$ref": "#/$defs/short_id"},
            "reader": {"$ref": "#/$defs/non_empty_text"},
            "checks_review": {"$ref": "#/$defs/short_id"},
            "findings_sha256": {"$ref": "#/$defs/sha256_hex"},
            "subject_commit": {"$ref": "#/$defs/commit_hex"},
            "checks": {
                "type": "array",
                "description": "Checks with unique finding_id values.",
                "items": {"$ref": "#/$defs/check"},
            },
            "new_findings": {
                "type": "array",
                "description": "New findings with unique finding_id values.",
                "items": {"$ref": "#/$defs/finding"},
            },
        },
        "$defs": defs,
    }
    if legacy:
        schema["dependentRequired"] = {
            "findings_sha256": ["subject_commit"],
            "subject_commit": ["findings_sha256"],
        }
    return schema


def export_schemas(which: str = "all", *, legacy: bool = False) -> dict[str, Any]:
    """Return exported Draft 2020-12 JSON Schema definitions, one record type or all of them."""
    if which in ("findings", FINDINGS_SCHEMA):
        return findings_json_schema()
    if which in ("checks", CHECKS_SCHEMA):
        return checks_json_schema(legacy=legacy)
    if which in ("decisions", decisions.DECISIONS_SCHEMA):
        return decisions.json_schema()
    if which == "all":
        return {
            FINDINGS_SCHEMA: findings_json_schema(),
            CHECKS_SCHEMA: checks_json_schema(legacy=legacy),
            decisions.DECISIONS_SCHEMA: decisions.json_schema(),
        }
    raise FormatError(f"unknown schema selection {which!r}")


def register_subparsers(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Attach the triage commands, including import-comments and decide."""
    p_check = subparsers.add_parser("check", help="validate one or more review records")
    p_check.add_argument("paths", nargs="+", type=Path)

    p_extract = subparsers.add_parser("extract", help="extract the validated JSON block from a record")
    p_extract.add_argument("path", type=Path)
    p_extract.add_argument("-o", "--out", type=Path, required=True)

    p_triage = subparsers.add_parser("triage", help="triage a findings record against a checks record")
    p_triage.add_argument("findings", type=Path)
    p_triage.add_argument("checks", type=Path)
    p_triage.add_argument("--md", type=Path, help="write Markdown triage report to this path")
    p_triage.add_argument("--sarif", type=Path, help="write SARIF 2.1.0 triage results to this path")
    p_triage.add_argument("--json", type=Path, help="write JSON triage report to this path")
    p_triage.add_argument(
        "--escalate-severities",
        default="critical,high,medium",
        help="comma-separated severities escalated on cannot_verify (default: critical,high,medium)",
    )
    p_triage.add_argument(
        "--sample-size",
        type=int,
        default=DEFAULT_SAMPLE_SIZE,
        help="number of deterministic random spot-checks (default: 1)",
    )

    p_scan = subparsers.add_parser("scan", help="scan directories, validate records, and pair checks")
    p_scan.add_argument("dirs", nargs="+", type=Path)
    p_scan.add_argument("--write", action="store_true", help="write *.triage.md beside checks records")
    p_scan.add_argument("--root", type=Path, help="approved repository root")
    p_scan.add_argument("--revision", help="read records from a resolved Git commit")
    p_scan.add_argument("--output-dir", type=Path, help="approved directory for generated reports")
    p_scan.add_argument(
        "--summary-json",
        type=Path,
        help="write counts of records, pairs, escalations, known-invalid matches and errors as JSON",
    )
    p_scan.add_argument(
        "--known",
        type=Path,
        help="known-invalid JSON allowlist, kept outside the repository under review (default: none)",
    )
    p_scan.add_argument(
        "--escalate-severities",
        default="critical,high,medium",
        help="comma-separated severities escalated on cannot_verify (default: critical,high,medium)",
    )
    p_scan.add_argument(
        "--sample-size",
        type=int,
        default=DEFAULT_SAMPLE_SIZE,
        help="number of deterministic random spot-checks (default: 1)",
    )

    p_answer = subparsers.add_parser("answer", help="strictly validate an expected review answer")
    p_answer.add_argument("path", type=Path)
    p_answer.add_argument("--id", required=True, help="expected review_id")
    p_answer.add_argument("--commit", help="expected subject commit prefix (>= 7 hex chars)")
    p_schema = subparsers.add_parser(
        "schema", help="print JSON Schema Draft 2020-12 definitions of the review records",
    )
    p_schema.add_argument(
        "--schema",
        choices=("all", "findings", "checks", "decisions"),
        default="all",
        help="which schema definition to export (default: all)",
    )
    p_scan.add_argument("--generated", action="store_true", help="strictly validate records by filename ID")
    p_decide = subparsers.add_parser(
        "decide", help="add what a person decided about one finding to the decision record",
    )
    p_decide.add_argument("findings", type=Path, help="the findings record that holds the finding")
    p_decide.add_argument("finding_id")
    p_decide.add_argument("decision", choices=decisions.DECISIONS)
    p_decide.add_argument("--by", required=True, help="name of the person who decided")
    p_decide.add_argument("--reason", help="one sentence; needed for rejected and wont_fix")
    p_decide.add_argument("--duplicate-of", help="the finding that is kept; needed for duplicate")
    p_decide.add_argument("--evidence", help="commit hash or https:// link of the fix")
    p_decide.add_argument(
        "-o", "--out", type=Path,
        help="decision record to add to (default: <review_id>.decisions.json beside the findings)",
    )
    p_accuracy = subparsers.add_parser(
        "accuracy",
        help="show how often each reviewer was right, from the recorded decisions",
        description=(
            "Show how often each reviewer was right, from the recorded decisions. "
            "Divergent decision records for one findings file are left out of the "
            "counts; the findings they decide count as undecided."
        ),
    )
    p_accuracy.add_argument("dir", type=Path, help="folder holding findings and decision records")
    p_accuracy.add_argument("--md", type=Path, help="write the Markdown table to this path")
    p_accuracy.add_argument("--json", type=Path, help="write the counts as JSON to this path")
    pr_comment.register_subparser(subparsers)
    importers.register_subparser(subparsers)
    importers.register_sarif_subparser(subparsers)
    for command in (p_check, p_extract, p_triage, p_scan, p_answer, p_schema):
        command.add_argument("--legacy", action="store_true", help="allow unbound historical checks records")


def _summary_target(args: argparse.Namespace, known_path: Path | None) -> Path | None:
    """Check where ``--summary-json`` may write; return that path, or ``None`` if not requested.

    The path gets the same containment and no-link checks as the Markdown reports: below
    ``--output-dir`` or ``--root`` when one is given, never through a link, never the known-invalid
    list, and, for a revision scan, never inside the repository that is being read.
    """
    if args.summary_json is None:
        return None
    base = args.output_dir or args.root
    target = checked_path(args.summary_json, base, output=True)
    if known_path is not None and target == known_path.resolve():
        raise FormatError("--summary-json must be distinct from the known-invalid list")
    if args.revision and args.root is not None and target.is_relative_to(args.root.resolve()):
        raise FormatError("--summary-json for a revision scan must be outside the repository")
    return target


def _check_distinct_outputs(
    outputs: Collection[tuple[str, Path | None]], inputs: Collection[Path]
) -> None:
    seen = {path.resolve() for path in inputs}
    seen_paths = list(inputs)
    for label, output in outputs:
        if output is None:
            continue
        resolved = output.resolve()
        # samefile catches a different-case spelling of one file on
        # case-insensitive filesystems, and hard links, where resolve differs.
        same = resolved in seen or (
            output.exists()
            and any(other.exists() and os.path.samefile(output, other) for other in seen_paths)
        )
        if same:
            raise FormatError(f"{label} must be distinct from inputs and other outputs")
        seen.add(resolved)
        seen_paths.append(output)


def dispatch(args: argparse.Namespace) -> int:
    """Execute a parsed ``triage`` subcommand."""
    cmd = args.triage_cmd
    if cmd == "comment":
        return pr_comment.dispatch(args)
    if cmd == "import":
        return importers.dispatch_sarif(args)
    if cmd == "import-comments":
        return importers.dispatch(args)
    if cmd == "scan":
        if args.revision and args.known:
            print("error: revision scans do not use a workspace allowlist", file=sys.stderr)
            return 1
        known_path = args.known
        old_default = (args.root / OLD_DEFAULT_KNOWN) if args.root is not None else OLD_DEFAULT_KNOWN
        if known_path is None and not args.revision and old_default.is_file():
            print(
                f"note: {old_default} is not read automatically any more; keep the allowlist outside "
                "the reviewed repository and pass it with --known",
                file=sys.stderr,
            )
        if known_path is not None:
            inside = _reviewed_tree_containing(known_path, list(args.dirs), args.root)
            if inside is not None:
                print(
                    f"error: the known-invalid list {known_path} is inside the reviewed repository "
                    f"{inside}; keep it outside so a change under review cannot add its own exceptions",
                    file=sys.stderr,
                )
                return 1
        try:
            severities = parse_severities(args.escalate_severities)
            if args.sample_size < 0:
                raise FormatError("sample_size must be non-negative")
            known = load_known(checked_path(known_path)) if known_path else {}
            if known_path:
                print(f"known-invalid list {known_path}: {len(known)} records")
            summary_target = _summary_target(args, known_path)
            summary: dict[str, Any] = {}
            lines, errors = scan(
                list(args.dirs),
                args.write,
                known,
                legacy=args.legacy,
                generated=args.generated,
                root=args.root,
                revision=args.revision,
                output_dir=args.output_dir,
                escalation_severities=severities,
                sample_size=args.sample_size,
                summary=summary,
                summary_path=summary_target,
            )
            if summary_target is not None:
                _atomic_write_text(summary_target, json.dumps(summary, indent=2) + "\n")
                lines.append(f"wrote {summary_target}")
        except (FormatError, ValueError, OSError, BriefError) as exc:
            print(terminal_text(f"error {exc}"), file=sys.stderr)
            return 1
        secrets = SecretFilter()
        if lines:
            print(terminal_text(secrets.text("\n".join(lines)), keep="\n"))
        for err in errors:
            print(terminal_text(secrets.text(f"error {err}")), file=sys.stderr)
        return 1 if errors else 0

    try:
        if cmd == "check":
            bad = 0
            for path in args.paths:
                try:
                    doc, sha = load(path, legacy=args.legacy)
                    n = len(doc.get("findings") or doc.get("checks") or doc.get("decisions") or [])
                    ok = f"ok {path} {doc['schema']} {doc['review_id']} {n} items sha256 {sha}"
                    print(terminal_text(ok))
                except (FormatError, ValueError, OSError, BriefError) as exc:
                    bad += 1
                    print(terminal_text(f"error {path}: {exc}"), file=sys.stderr)
            return 1 if bad else 0
        if cmd == "answer":
            doc, sha = expect_answer(args.path, args.id, args.commit, legacy=args.legacy)
            n = len(doc.get("findings") or doc.get("checks") or [])
            print(terminal_text(f"ok {args.path} {doc['schema']} {doc['review_id']} {n} items sha256 {sha}"))
            return 0
        if cmd == "accuracy":
            # Refuse a symlinked input folder, as scan does.
            args.dir = checked_path(args.dir)
            if not args.dir.is_dir():
                raise FormatError(f"{args.dir}: not a folder")
            _check_distinct_outputs([("--md", args.md), ("--json", args.json)], [])
            inputs: list[Path] = []
            report = accuracy.collect(args.dir, load, inputs)
            # Never overwrite a record the report was read from.
            _check_distinct_outputs([("--md", args.md), ("--json", args.json)], inputs)
            secrets = SecretFilter()
            report = secrets.clean(report)
            if args.md:
                _atomic_write_text(args.md, secrets.text(accuracy.render_md(report)))
            if args.json:
                _atomic_write_text(args.json, json.dumps(report, ensure_ascii=False, indent=2) + "\n")
            if not args.md and not args.json:
                sys.stdout.write(terminal_text(secrets.text(accuracy.render_table(report)), keep="\n"))
            return 0
        if cmd == "decide":
            fdoc, fsha = load(args.findings)
            if fdoc["schema"] != FINDINGS_SCHEMA:
                raise FormatError(f"{args.findings}: decisions are about a {FINDINGS_SCHEMA} record")
            target = args.out or args.findings.with_name(f"{fdoc['review_id']}.decisions.json")
            _check_distinct_outputs([("-o", target)], [args.findings])
            given = {
                "finding_id": args.finding_id,
                "decision": args.decision,
                "reason": args.reason,
                "duplicate_of": args.duplicate_of,
                "decided_by": args.by,
                "evidence": args.evidence,
            }
            entry = {key: value for key, value in given.items() if value is not None}
            newest = decisions.add(target, fdoc, fsha, entry)
            print(terminal_text(f"added to {target}: {args.finding_id} {args.decision}"))
            print(f"{fdoc['review_id']}: {decisions.summary(newest, fdoc)}")
            return 0
        if cmd == "extract":
            _check_distinct_outputs([("-o", args.out)], [args.path])
            doc, _ = load(args.path, legacy=args.legacy)
            _atomic_write_text(args.out, json.dumps(doc, ensure_ascii=False, indent=2) + "\n")
            print(f"wrote {args.out}")
            return 0
        if cmd == "triage":
            severities = parse_severities(args.escalate_severities)
            _check_distinct_outputs(
                [("--md", args.md), ("--json", args.json), ("--sarif", args.sarif)],
                [args.findings, args.checks],
            )
            fdoc, fsha = load(args.findings)
            cdoc, csha = load(args.checks, legacy=args.legacy)
            report = triage(
                fdoc,
                fsha,
                cdoc,
                checks_sha=csha,
                legacy=args.legacy,
                escalation_severities=severities,
                sample_size=args.sample_size,
            )
            # Inputs with a recognisable secret are refused on load; outputs still pass the same
            # redaction as scan output, in case a configured key appears in a report.
            secrets = SecretFilter()
            report = secrets.clean(report)
            md = secrets.text(render_md(report))
            if args.sarif:
                checked_path(args.sarif, output=True)
                _atomic_write_text(args.sarif, render_sarif(report))
            if args.md:
                _atomic_write_text(args.md, md)
            if args.json:
                _atomic_write_text(args.json, json.dumps(report, ensure_ascii=False, indent=2) + "\n")
            if not args.md:
                sys.stdout.write(md)
            return 0
        if cmd == "schema":
            payload = export_schemas(args.schema, legacy=args.legacy)
            sys.stdout.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
            return 0
    except (FormatError, ValueError, OSError, BriefError) as exc:
        print(terminal_text(f"error: {exc}"), file=sys.stderr)
        return 1
    raise FormatError(f"unknown triage command {cmd!r}")


def main(argv: list[str] | None = None) -> int:
    """CLI entry point for ``triage`` subcommands."""
    parser = argparse.ArgumentParser(
        description="Validate structured review findings and checks, and triage escalations."
    )
    sub = parser.add_subparsers(dest="triage_cmd", required=True)
    register_subparsers(sub)
    args = parser.parse_args(argv)
    return dispatch(args)
