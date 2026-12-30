"""How often each reviewer was right, from findings and the decisions about them.

Reads every findings record and decision record below a folder, pairs decisions with the
findings file they are bound to by SHA-256, and counts per reviewer (the ``reader`` of a
findings record): findings, accepted (``accepted`` plus ``wont_fix``: right, left as it is),
rejected, duplicates and undecided (looked at and left open, or never answered). The share
that was right is taken among the decided findings only (accepted plus rejected; a duplicate
is neither right nor wrong), with a 95% Wilson interval, because 3 of 4 and 75 of 100 are
not the same evidence. A reviewer without a decided finding shows no share, never 0%.

The same findings file copied to two places counts once: records are deduplicated by the
SHA-256 of their exact bytes, and decision records by the findings they belong to. Two
decision records for one findings file that diverge (one holds entries the other lacks)
are all left out of the counts, whichever sorts first; their findings count as undecided.

What this does not show: faults that no reviewer found, findings nobody decided yet, and
whether the person who decided was right. It counts agreement with the recorded decisions.
"""

from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Any

from review_ledger import decisions
from review_ledger._security import terminal_text

NOTE = (
    "Counts agreement with the recorded decisions only. It does not show faults that no "
    "reviewer found, findings nobody has decided yet, or whether a decision itself was right."
)
#: z for a 95% interval.
Z95 = 1.959963984540054


def wilson(right: int, decided: int) -> tuple[float, float] | None:
    """95% Wilson interval for ``right`` of ``decided``, or ``None`` when nothing is decided."""
    if decided <= 0:
        return None
    p = right / decided
    denom = 1 + Z95 * Z95 / decided
    centre = (p + Z95 * Z95 / (2 * decided)) / denom
    half = Z95 * math.sqrt(p * (1 - p) / decided + Z95 * Z95 / (4 * decided * decided)) / denom
    return (max(0.0, centre - half), min(1.0, centre + half))


def collect(
    root: Path, load: Any, inputs: list[Path] | None = None
) -> dict[str, Any]:
    """Count per reviewer below ``root``; ``load(path)`` returns ``(doc, sha256)`` validated.

    Every record read is appended to ``inputs`` when given, so a caller writing a
    report can refuse to overwrite one of them.
    """
    findings_by_sha: dict[str, dict[str, Any]] = {}
    decision_docs: dict[str, list[dict[str, Any]]] = {}
    invalid = 0
    for path in sorted(root.rglob("*")):
        if not path.is_file() or path.suffix.lower() not in (".md", ".json"):
            continue
        try:
            doc, sha = load(path)
        except Exception:
            # Not a review record, or a broken one. Count only files that claim a
            # review schema; scan is the command that reports broken records.
            try:
                text = path.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                text = ""
            # A mere mention of a schema name (a README) is not a record:
            # claim means a "schema" field naming one of ours.
            if re.search(
                r'"schema"\s*:\s*"(?:review-findings/1|review-checks/1|'
                + re.escape(decisions.DECISIONS_SCHEMA) + r')"', text
            ):
                invalid += 1
                if inputs is not None:
                    inputs.append(path)
            continue
        if inputs is not None:
            inputs.append(path)
        if doc.get("schema") == "review-findings/1":
            findings_by_sha.setdefault(sha, doc)
        elif doc.get("schema") == decisions.DECISIONS_SCHEMA:
            decision_docs.setdefault(doc["findings_sha256"], []).append(doc)
    # Two copies of one decision record, or a shorter older copy: entries are only
    # ever added, so the longest copy normally wins. A record holding entries the
    # longest one lacks has diverged. Divergent records are then left out of the
    # counts entirely, together with the kept copy, so the numbers do not depend
    # on which file sorts first; the findings they decide count as undecided.
    # Decision records are paired with the findings file they belong to below,
    # where the findings document is known: records for another review are
    # dropped there (match would refuse them), so they cannot cancel a valid
    # record, and a diverging group is judged with the real findings file.
    skipped = 0
    divergent_files = 0
    divergent = 0
    rows: dict[str, dict[str, Any]] = {}
    for sha, doc in findings_by_sha.items():
        row = rows.setdefault(doc["reader"], {
            "reviewer": doc["reader"], "findings": 0, "accepted": 0, "rejected": 0,
            "duplicates": 0, "undecided": 0,
        })
        newest: dict[str, Any] = {}
        record = None
        docs = decision_docs.get(sha)
        if docs is not None:
            # Records for another review are dropped first and count as skipped,
            # as any record match would refuse: leaving them in would make the
            # divergence check cancel the record that is valid.
            kept_docs = [d for d in docs if d["review_id"] == doc["review_id"]]
            skipped += len(docs) - len(kept_docs)
        else:
            kept_docs = []
        if kept_docs:
            kept = max(kept_docs, key=lambda d: len(d["decisions"]))
            kept_entries = {tuple(sorted(e.items())) for e in kept["decisions"]}
            disagreeing = [
                d for d in kept_docs
                if any(tuple(sorted(e.items())) not in kept_entries for e in d["decisions"])
            ]
            if disagreeing:
                # A harmless exact copy does not diverge: only the records that
                # hold an entry the longest one lacks are counted, so the number
                # does not depend on which file sorts first. All records of the
                # findings file are left out; its findings count as undecided.
                divergent_files += 1
                divergent += len(disagreeing)
            else:
                record = kept
        if record is not None:
            try:
                newest = decisions.match(record, doc, sha)
            except decisions.DecisionError:
                skipped += 1  # mismatched record: skip it, findings stay undecided
        for finding in doc["findings"]:
            row["findings"] += 1
            entry = newest.get(finding["finding_id"])
            decision = entry["decision"] if entry else "undecided"
            if decision in ("accepted", "wont_fix"):
                row["accepted"] += 1
            elif decision == "rejected":
                row["rejected"] += 1
            elif decision == "duplicate":
                row["duplicates"] += 1
            else:
                row["undecided"] += 1
    reviewers = []
    for row in sorted(rows.values(), key=lambda r: r["reviewer"]):
        decided = row["accepted"] + row["rejected"]
        interval = wilson(row["accepted"], decided)
        reviewers.append({
            **row,
            "decided": decided,
            "share_right": (row["accepted"] / decided) if decided else None,
            "wilson95": list(interval) if interval else None,
        })
    return {
        "reviewers": reviewers, "note": NOTE,
        "skipped_decision_records": skipped,
        "divergent_decision_records": divergent,
        "divergent_findings_files": divergent_files,
        "invalid_records": invalid,
    }


def _skip_lines(report: dict[str, Any]) -> list[str]:
    lines = []
    if report.get("skipped_decision_records"):
        lines.append(
            f"Skipped {report['skipped_decision_records']} mismatched decision record(s); "
            "their findings count as undecided."
        )
    if report.get("divergent_decision_records"):
        lines.append(
            f"Left out the decision records of {report['divergent_findings_files']} findings "
            f"file(s), because {report['divergent_decision_records']} of them disagree; "
            "their findings count as undecided."
        )
    if report.get("invalid_records"):
        lines.append(
            f"Skipped {report['invalid_records']} record(s) that fail validation; "
            "run triage scan for details."
        )
    return lines


def _share(row: dict[str, Any]) -> str:
    if row["share_right"] is None:
        return "-"
    lo, hi = row["wilson95"]
    return f"{row['share_right']:.0%} ({lo:.0%}-{hi:.0%})"


def render_table(report: dict[str, Any]) -> str:
    """Plain-text table, one line per reviewer, then what the numbers do not show."""
    lines = [
        f"{'reviewer':<24} {'findings':>8} {'accepted':>8} {'rejected':>8} "
        f"{'duplicates':>10} {'undecided':>9}  share right (95% Wilson)"
    ]
    for row in report["reviewers"]:
        # Escape the name itself: a line break or control character in it must not
        # start a forged row (the table's own line breaks are kept by the caller).
        name = terminal_text(str(row["reviewer"]))
        lines.append(
            f"{name:<24} {row['findings']:>8} {row['accepted']:>8} "
            f"{row['rejected']:>8} {row['duplicates']:>10} {row['undecided']:>9}  {_share(row)}"
        )
    lines += ["", report["note"], *_skip_lines(report)]
    return "\n".join(lines) + "\n"


def render_md(report: dict[str, Any]) -> str:
    """Markdown table, one row per reviewer, then what the numbers do not show."""
    lines = [
        "| reviewer | findings | accepted | rejected | duplicates | undecided | "
        "share right (95% Wilson) |",
        "|---|---:|---:|---:|---:|---:|---|",
    ]
    for row in report["reviewers"]:
        name = "".join(
            ch if ch.isprintable() else " " for ch in str(row["reviewer"])
        ).replace("\\", "\\\\").replace("|", "\\|")
        lines.append(
            f"| {name} | {row['findings']} | {row['accepted']} | {row['rejected']} | "
            f"{row['duplicates']} | {row['undecided']} | {_share(row)} |"
        )
    lines += ["", report["note"], *_skip_lines(report)]
    return "\n".join(lines) + "\n"
