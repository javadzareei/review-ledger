"""What a person decided about each finding of a review: the ``review-decisions/1`` record.

A reviewer reports findings, a second reviewer checks them, and a person decides. This module holds
the record of that last step. One JSON file belongs to one findings file, bound by the SHA-256 of
its exact bytes, and holds a list of decisions in the order in which they were made. An entry is
only ever added. A changed mind is a new entry, and the newest entry of a finding counts.

Nothing here judges a finding. ``triage decide`` writes down what a person says, and no model
answer is read as a decision: the record is a ``.json`` file, never a block in a Markdown answer.
"""

from __future__ import annotations

import datetime as dt
import json
import re
import time
from pathlib import Path
from typing import Any

from review_ledger._security import SecretFilter, checked_path
from review_ledger.brief import _atomic_write_text, _git, _git_file, _queue_lock

DECISIONS_SCHEMA = "review-decisions/1"
#: ``accepted``: right. ``wont_fix``: right, and left as it is on purpose. ``rejected``: wrong.
#: ``duplicate``: the same fault as another finding of the same file. ``undecided``: looked at, open.
DECISIONS: tuple[str, ...] = ("accepted", "wont_fix", "rejected", "duplicate", "undecided")
#: Decisions that say something a reader cannot see from the finding alone.
NEEDS_REASON: tuple[str, ...] = ("wont_fix", "rejected")
DOC_KEYS = frozenset({"schema", "review_id", "findings_sha256", "decisions"})
ENTRY_KEYS = frozenset({
    "finding_id", "decision", "reason", "duplicate_of", "decided_by", "decided_at", "evidence",
})
#: How long ``triage decide`` waits for another one that writes in the same folder.
LOCK_SECONDS = 10.0

_ID = r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}"
_SHA256 = r"[0-9a-f]{64}"
_TIME = r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z"
_EVIDENCE = r"(?:[0-9a-f]{7,64}|https://[A-Za-z0-9._~:/?#=&%+,;@-]{1,2000})"
# One line with something on it. Only spaces come before the first other sign, so there is one way to
# read a text and a long one is refused as fast as a short one.
_LINE = r" *[^\u0000-\u0020\u007f][^\u0000-\u001f\u007f]*"
_TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"


class DecisionError(ValueError):
    """A decision record, or an entry for one, that breaks a rule of ``review-decisions/1``."""


def _string(obj: dict[str, Any], key: str, pattern: str, where: str, rule: str) -> str:
    if key not in obj:
        raise DecisionError(f"{where}: missing {key!r}")
    value = obj[key]
    if not isinstance(value, str) or not re.fullmatch(pattern, value, re.ASCII):
        raise DecisionError(f"{where}: {key} must be {rule}")
    return value


def _known_keys(obj: dict[str, Any], allowed: frozenset[str], where: str) -> None:
    unknown = sorted(str(key) for key in obj.keys() - allowed)
    if unknown:
        raise DecisionError(f"{where}: unknown key(s) {', '.join(map(repr, unknown))}")


def _entry(item: Any, where: str) -> dict[str, Any]:
    if not isinstance(item, dict):
        raise DecisionError(f"{where}: not an object")
    finding_id = _string(item, "finding_id", _ID, where, "a short id")
    where = f"{where} ({finding_id})"
    _known_keys(item, ENTRY_KEYS, where)
    decision = item.get("decision")
    if decision not in DECISIONS:
        raise DecisionError(f"{where}: decision must be one of {', '.join(DECISIONS)}")
    if decision in NEEDS_REASON and "reason" not in item:
        raise DecisionError(f"{where}: {decision} needs a reason")
    if "reason" in item:
        _string(item, "reason", _LINE, where, "text on one line")
    if (decision == "duplicate") != ("duplicate_of" in item):
        raise DecisionError(f"{where}: duplicate_of belongs to a duplicate, and a duplicate needs it")
    if "duplicate_of" in item and _string(item, "duplicate_of", _ID, where, "a short id") == finding_id:
        raise DecisionError(f"{where}: a finding cannot be a duplicate of itself")
    _string(item, "decided_by", _LINE, where, "a name on one line")
    decided_at = _string(item, "decided_at", _TIME, where, "a UTC time like 2026-12-25T09:30:00Z")
    try:
        dt.datetime.strptime(decided_at, _TIME_FORMAT)
    except ValueError:
        raise DecisionError(f"{where}: decided_at {decided_at} is not a real time") from None
    if "evidence" in item:
        _string(item, "evidence", _EVIDENCE, where, "a commit hash or an https:// link")
    return item


def validate(doc: Any) -> dict[str, dict[str, Any]]:
    """Check a ``review-decisions/1`` object by itself and return the entry that counts per finding."""
    if not isinstance(doc, dict):
        raise DecisionError("not a JSON object")
    if doc.get("schema") != DECISIONS_SCHEMA:
        raise DecisionError(f"schema must be {DECISIONS_SCHEMA}, not {doc.get('schema')!r}")
    _known_keys(doc, DOC_KEYS, "top")
    _string(doc, "review_id", _ID, "top", "a short id")
    _string(doc, "findings_sha256", _SHA256, "top", "64 lowercase hex digits")
    entries = doc.get("decisions")
    if not isinstance(entries, list) or not entries:
        raise DecisionError("top: decisions must be a list with at least one entry")
    newest: dict[str, dict[str, Any]] = {}
    last = ""
    for i, item in enumerate(entries):
        entry = _entry(item, f"decisions[{i}]")
        # The format has a fixed width, so text order is time order.
        if entry["decided_at"] < last:
            raise DecisionError(
                f"decisions[{i}] ({entry['finding_id']}): decided_at is earlier than the entry before it; "
                "decisions are only added at the end"
            )
        last = entry["decided_at"]
        newest[entry["finding_id"]] = entry
    for finding_id, entry in newest.items():
        kept = newest.get(entry.get("duplicate_of", ""))
        if kept is not None and kept["decision"] == "duplicate":
            raise DecisionError(
                f"{finding_id} is a duplicate of {kept['finding_id']}, which is a duplicate itself; "
                "name the finding that is kept"
            )
    return newest


def match(doc: dict[str, Any], findings: dict[str, Any], findings_sha: str) -> dict[str, dict[str, Any]]:
    """Check that valid decisions belong to exactly this findings file; return the entries that count."""
    newest = validate(doc)
    if doc["review_id"] != findings["review_id"]:
        raise DecisionError(
            f"the decisions are about {doc['review_id']!r}, the findings are {findings['review_id']!r}"
        )
    if doc["findings_sha256"] != findings_sha:
        raise DecisionError(
            f"findings_sha256 does not match the findings file of {doc['review_id']}: "
            "the file has changed since the decisions were made"
        )
    known = {f["finding_id"] for f in findings["findings"]}
    named = {e["finding_id"] for e in doc["decisions"]}
    named |= {e["duplicate_of"] for e in doc["decisions"] if "duplicate_of" in e}
    if named - known:
        raise DecisionError(f"{doc['review_id']} has no finding {', '.join(sorted(named - known))}")
    return newest


def summary(newest: dict[str, dict[str, Any]], findings: dict[str, Any]) -> str:
    """Count the findings by the decision that counts; ``open`` is undecided or never answered."""
    given = [entry["decision"] for entry in newest.values()]
    total = len(findings["findings"])
    parts = [f"{given.count(name)} {name}" for name in DECISIONS if name != "undecided"]
    still_open = total - len(given) + given.count("undecided")
    return f"{total} findings: {', '.join(parts)}, {still_open} open"


def _read(path: Path) -> dict[str, Any] | None:
    """Return the record at ``path``, or ``None`` when there is none yet."""
    target = checked_path(path, output=True)
    if not target.exists():
        return None
    try:
        doc = json.loads(target.read_bytes().decode("utf-8"))
    except ValueError as exc:
        raise DecisionError(f"{path}: invalid JSON: {exc}") from None
    validate(doc)
    return doc


def _check_history(path: Path, doc: dict[str, Any] | None) -> None:
    """Refuse a record that lost or changed an entry that the current commit holds."""
    if not path.parent.is_dir():
        return
    top = _git(path.parent, ["rev-parse", "--show-toplevel"], None)
    raw = _git_file(Path(top.decode("utf-8").strip()), "HEAD", path.resolve(), None) if top else None
    if raw is None:
        return
    try:
        committed = json.loads(raw)
    except ValueError:
        return
    before = committed.get("decisions") if isinstance(committed, dict) else None
    if not isinstance(before, list) or not before:
        return
    if doc is None or doc["decisions"][: len(before)] != before:
        raise DecisionError(
            f"{path}: decisions of the last commit are missing or changed; restore the file from Git first"
        )


def add(
    path: Path,
    findings: dict[str, Any],
    findings_sha: str,
    entry: dict[str, Any],
    *,
    now: dt.datetime | None = None,
) -> dict[str, dict[str, Any]]:
    """Add one entry at the end of the record at ``path`` and return the entries that count.

    The record is created when it does not exist. Everything is checked before the file is written:
    the old entries, the findings file they belong to, the new entry, and that no text looks like a
    credential. ``decided_at`` is the current UTC time, or the time of the last entry when that is
    later, so an entry from a computer whose clock was ahead does not block the record.
    """
    if path.suffix.lower() != ".json":
        raise DecisionError(f"{path}: a decision record is a .json file")
    with _queue_lock(path.absolute().parent, time.monotonic() + LOCK_SECONDS) as locked:
        if not locked:
            raise DecisionError(f"{path}: another command is writing decisions here; try again")
        doc = _read(path)
        _check_history(path, doc)
        if doc is None:
            doc = {
                "schema": DECISIONS_SCHEMA,
                "review_id": findings["review_id"],
                "findings_sha256": findings_sha,
                "decisions": [],
            }
        else:
            match(doc, findings, findings_sha)
        moment = (now or dt.datetime.now(dt.UTC)).astimezone(dt.UTC).strftime(_TIME_FORMAT)
        if doc["decisions"]:
            moment = max(moment, doc["decisions"][-1]["decided_at"])
        doc["decisions"].append({**entry, "decided_at": moment})
        newest = match(doc, findings, findings_sha)
        text = json.dumps(doc, ensure_ascii=False, indent=2) + "\n"
        SecretFilter().check(text)
        _atomic_write_text(path, text)
    return newest


def json_schema() -> dict[str, Any]:
    """Return a JSON Schema Draft 2020-12 definition for ``review-decisions/1`` records."""
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": "urn:review-ledger:schema:review-decisions:1",
        "title": DECISIONS_SCHEMA,
        "description": (
            "What a person decided about the findings of one findings file. Entries are only added, "
            "decided_at never goes backwards, and the last entry of a finding counts. A finding is not "
            "a duplicate of itself or of a finding that is a duplicate."
        ),
        "type": "object",
        "additionalProperties": False,
        "required": ["schema", "review_id", "findings_sha256", "decisions"],
        "properties": {
            "schema": {"const": DECISIONS_SCHEMA},
            "review_id": {"$ref": "#/$defs/short_id"},
            "findings_sha256": {
                "type": "string",
                "pattern": f"^{_SHA256}$",
                "description": "SHA-256 of the exact bytes of the findings file.",
            },
            "decisions": {"type": "array", "minItems": 1, "items": {"$ref": "#/$defs/decision"}},
        },
        "$defs": {
            "short_id": {"type": "string", "pattern": f"^{_ID}$"},
            "line": {"type": "string", "pattern": f"^{_LINE}$"},
            "decision": {
                "type": "object",
                "additionalProperties": False,
                "required": ["finding_id", "decision", "decided_by", "decided_at"],
                "properties": {
                    "finding_id": {"$ref": "#/$defs/short_id"},
                    "decision": {"type": "string", "enum": list(DECISIONS)},
                    "reason": {"$ref": "#/$defs/line"},
                    "duplicate_of": {"$ref": "#/$defs/short_id"},
                    "decided_by": {"$ref": "#/$defs/line"},
                    "decided_at": {"type": "string", "pattern": f"^{_TIME}$"},
                    "evidence": {"type": "string", "pattern": f"^{_EVIDENCE}$"},
                },
                "allOf": [
                    {
                        "if": {"properties": {"decision": {"enum": list(NEEDS_REASON)}}},
                        "then": {"required": ["reason"]},
                    },
                    {
                        "if": {"properties": {"decision": {"const": "duplicate"}}},
                        "then": {"required": ["duplicate_of"]},
                        "else": {"not": {"required": ["duplicate_of"]}},
                    },
                ],
            },
        },
    }
