"""``triage accuracy``: how often each reviewer was right, from made-up records."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from review_ledger import accuracy, triage


def findings_doc(review_id: str, reader: str, n: int) -> dict:
    return {
        "schema": "review-findings/1",
        "review_id": review_id,
        "reader": reader,
        "subject": {"commit": "abc1234", "files": ["x.py"]},
        "findings": [
            {
                "finding_id": f"{review_id}-F{i}",
                "file_line": "x.py:1",
                "severity": "low",
                "claim": f"claim {i}",
                "verdict": "defect", "patch": None,
            }
            for i in range(1, n + 1)
        ],
    }


def write_findings(folder: Path, name: str, doc: dict) -> str:
    raw = (json.dumps(doc, indent=2) + "\n").encode()
    (folder / name).write_bytes(raw)
    return hashlib.sha256(raw).hexdigest()


def write_decisions(folder: Path, name: str, review_id: str, sha: str, entries: list) -> None:
    doc = {
        "schema": "review-decisions/1",
        "review_id": review_id,
        "findings_sha256": sha,
        "decisions": [
            {"finding_id": fid, "decision": decision, "decided_by": "Ada",
             "decided_at": f"2026-12-2{i}T09:00:00Z", **extra}
            for i, (fid, decision, extra) in enumerate(entries)
        ],
    }
    (folder / name).write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")


@pytest.fixture
def records(tmp_path: Path) -> Path:
    # ada-model: 4 findings, 3 accepted (one wont_fix), 1 rejected -> 3 of 4 right.
    sha = write_findings(tmp_path, "REV-1.findings.json", findings_doc("REV-1", "ada-model", 4))
    write_decisions(tmp_path, "REV-1.decisions.json", "REV-1", sha, [
        ("REV-1-F1", "accepted", {}),
        ("REV-1-F2", "wont_fix", {"reason": "real, left as it is"}),
        ("REV-1-F3", "accepted", {}),
        ("REV-1-F4", "rejected", {"reason": "not a fault"}),
    ])
    # The same findings file copied elsewhere must not count twice.
    (tmp_path / "copy").mkdir()
    (tmp_path / "copy" / "REV-1.findings.json").write_bytes(
        (tmp_path / "REV-1.findings.json").read_bytes()
    )
    # bob-model: 3 findings, one duplicate, one undecided, one never answered.
    sha = write_findings(tmp_path, "REV-2.findings.json", findings_doc("REV-2", "bob-model", 3))
    write_decisions(tmp_path, "REV-2.decisions.json", "REV-2", sha, [
        ("REV-2-F1", "duplicate", {"duplicate_of": "REV-2-F2"}),
        ("REV-2-F2", "undecided", {}),
    ])
    return tmp_path


def test_counts_share_and_interval(records: Path) -> None:
    report = accuracy.collect(records, triage.load)
    ada, bob = report["reviewers"]
    assert ada == {
        "reviewer": "ada-model", "findings": 4, "accepted": 3, "rejected": 1,
        "duplicates": 0, "undecided": 0, "decided": 4, "share_right": 0.75,
        # Wilson 95% for 3 of 4, checked against the standard formula values.
        "wilson95": pytest.approx([0.30064184258240184, 0.9544127391902995]),
    }
    assert bob["findings"] == 3
    assert bob["duplicates"] == 1 and bob["undecided"] == 2
    # No decided finding: no share, not 0%.
    assert bob["share_right"] is None and bob["wilson95"] is None
    assert "no reviewer found" in report["note"]


def test_wilson_known_values() -> None:
    assert accuracy.wilson(75, 100) == pytest.approx(
        (0.656955364519384, 0.8245478863771232)
    )
    assert accuracy.wilson(0, 0) is None


def test_cli_table_markdown_and_json(records: Path, tmp_path: Path, capsys) -> None:
    assert triage.main(["accuracy", str(records)]) == 0
    out = capsys.readouterr().out
    assert "ada-model" in out and "75% (30%-95%)" in out
    assert "bob-model" in out and " -" in out
    md, js = tmp_path / "acc.md", tmp_path / "acc.json"
    assert triage.main(["accuracy", str(records), "--md", str(md), "--json", str(js)]) == 0
    assert "| ada-model | 4 | 3 | 1 | 0 | 0 | 75% (30%-95%) |" in md.read_text()
    payload = json.loads(js.read_text())
    assert payload["reviewers"][0]["share_right"] == 0.75
    assert "note" in payload


def test_reviewer_name_escaped_terminal_and_markdown(tmp_path: Path, capsys) -> None:
    evil = "ada\x1b[31m\n| fake | row"
    write_findings(tmp_path, "REV-9.findings.json", findings_doc("REV-9", evil, 1))
    assert triage.main(["accuracy", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert "\x1b" not in out and "\\x1b" in out
    # The line break in the name is escaped too: exactly one row for this
    # reviewer, and no line that reads as a fake second row.
    assert "\\x0a" in out
    assert not any(line.startswith("| fake") for line in out.splitlines())
    rows = [line for line in out.splitlines() if line.startswith("ada")]
    assert len(rows) == 1
    report = accuracy.collect(tmp_path, triage.load)
    table_rows = [
        line for line in accuracy.render_table(report).splitlines()
        if line.startswith("ada")
    ]
    assert len(table_rows) == 1 and "\\x0a" in table_rows[0]
    md = accuracy.render_md(report)
    assert "\x1b" not in md
    rows = [line for line in md.splitlines() if line.startswith("| ada")]
    assert len(rows) == 1 and "\\| fake \\| row" in rows[0]


def test_mismatched_decision_record_skipped(tmp_path: Path, capsys) -> None:
    sha = write_findings(tmp_path, "REV-3.findings.json", findings_doc("REV-3", "ada-model", 2))
    # Decisions bound to the findings hash but naming another review: mismatch.
    write_decisions(tmp_path, "REV-3.decisions.json", "REV-OTHER", sha, [
        ("REV-3-F1", "accepted", {}),
    ])
    report = accuracy.collect(tmp_path, triage.load)
    assert report["skipped_decision_records"] == 1
    row = report["reviewers"][0]
    assert row["accepted"] == 0 and row["undecided"] == 2
    assert "Skipped 1 mismatched decision record(s)" in accuracy.render_table(report)
    assert "Skipped 1 mismatched decision record(s)" in accuracy.render_md(report)
    assert triage.main(["accuracy", str(tmp_path)]) == 0
    assert "Skipped 1 mismatched" in capsys.readouterr().out


@pytest.mark.parametrize("option", ["--md", "--json"])
@pytest.mark.parametrize("target", ["REV-1.findings.json", "REV-1.decisions.json"])
def test_output_refuses_to_overwrite_a_record(
    records: Path, option: str, target: str, capsys
) -> None:
    path = records / target
    before = path.read_bytes()
    assert triage.main(["accuracy", str(records), option, str(path)]) == 1
    assert "must be distinct" in capsys.readouterr().err
    assert path.read_bytes() == before


def test_divergent_and_invalid_records_counted(tmp_path: Path) -> None:
    sha = write_findings(tmp_path, "REV-4.findings.json", findings_doc("REV-4", "ada-model", 2))
    write_decisions(tmp_path, "REV-4.decisions.json", "REV-4", sha, [
        ("REV-4-F1", "accepted", {}),
    ])
    (tmp_path / "other").mkdir()
    # Same findings, a decision the kept record does not hold: divergent.
    write_decisions(tmp_path / "other", "REV-4.decisions.json", "REV-4", sha, [
        ("REV-4-F2", "rejected", {"reason": "not a fault"}),
    ])
    # Claims a review schema but fails validation.
    (tmp_path / "broken.json").write_text(
        json.dumps({"schema": "review-findings/1", "review_id": "REV-X"}) + "\n"
    )
    # Not a record at all: not counted.
    (tmp_path / "notes.md").write_text("# notes\n")
    report = accuracy.collect(tmp_path, triage.load)
    assert report["divergent_decision_records"] == 1
    assert report["invalid_records"] == 1
    # Divergent records are left out of the counts: the findings count as undecided.
    assert report["reviewers"][0]["accepted"] == 0
    assert report["reviewers"][0]["undecided"] == 2
    assert (
        "Left out the decision records of 1 findings file(s), because 1 of them "
        "disagree; their findings count as undecided."
    ) in accuracy.render_table(report)
    assert "Skipped 1 record(s) that fail validation" in accuracy.render_md(report)


def test_equal_length_divergent_records_count_independent_of_names(tmp_path: Path) -> None:
    # Two records of the same length that disagree on one finding: whichever file
    # sorts first, the pair is divergent and its findings count as undecided.
    sha = write_findings(tmp_path, "REV-5.findings.json", findings_doc("REV-5", "ada-model", 2))
    write_decisions(tmp_path, "REV-5.a-decisions.json", "REV-5", sha, [
        ("REV-5-F1", "accepted", {}),
        ("REV-5-F2", "rejected", {"reason": "not a fault"}),
    ])
    write_decisions(tmp_path, "REV-5.b-decisions.json", "REV-5", sha, [
        ("REV-5-F1", "accepted", {}),
        ("REV-5-F2", "accepted", {}),
    ])
    report = accuracy.collect(tmp_path, triage.load)
    assert report["divergent_decision_records"] == 1
    row = report["reviewers"][0]
    assert row["accepted"] == 0 and row["rejected"] == 0 and row["undecided"] == 2
    assert row["share_right"] is None


def test_unequal_length_divergent_records_left_out(tmp_path: Path) -> None:
    # A shorter older copy that holds an entry the longer one lacks: divergent
    # too, so none of the decisions count even though the longer one "won" before.
    sha = write_findings(tmp_path, "REV-6.findings.json", findings_doc("REV-6", "ada-model", 2))
    write_decisions(tmp_path, "REV-6.decisions.json", "REV-6", sha, [
        ("REV-6-F1", "accepted", {}),
        ("REV-6-F2", "rejected", {"reason": "not a fault"}),
    ])
    write_decisions(tmp_path, "REV-6.old-decisions.json", "REV-6", sha, [
        ("REV-6-F1", "rejected", {"reason": "not a fault"}),
    ])
    report = accuracy.collect(tmp_path, triage.load)
    assert report["divergent_decision_records"] == 1
    row = report["reviewers"][0]
    assert row["undecided"] == 2 and row["share_right"] is None


def test_exact_copy_beside_one_disagreeing_counts_one_divergent(tmp_path: Path) -> None:
    # Records A, an exact copy of A, and B that disagrees: only B holds an entry
    # the longest record lacks, so the divergent count is 1, not 2.
    sha = write_findings(tmp_path, "REV-8.findings.json", findings_doc("REV-8", "ada-model", 2))
    write_decisions(tmp_path, "REV-8.decisions.json", "REV-8", sha, [
        ("REV-8-F1", "accepted", {}),
    ])
    (tmp_path / "copy").mkdir()
    (tmp_path / "copy" / "REV-8.decisions.json").write_bytes(
        (tmp_path / "REV-8.decisions.json").read_bytes()
    )
    (tmp_path / "other").mkdir()
    write_decisions(tmp_path / "other", "REV-8.decisions.json", "REV-8", sha, [
        ("REV-8-F2", "rejected", {"reason": "not a fault"}),
    ])
    report = accuracy.collect(tmp_path, triage.load)
    assert report["divergent_decision_records"] == 1
    assert report["divergent_findings_files"] == 1
    row = report["reviewers"][0]
    assert row["accepted"] == 0 and row["undecided"] == 2


def test_record_of_another_review_does_not_cancel_a_valid_one(tmp_path: Path) -> None:
    # A decision record that names another review_id is dropped and counted as
    # skipped, as match would refuse it; the valid record still counts.
    sha = write_findings(tmp_path, "REV-9.findings.json", findings_doc("REV-9", "ada-model", 2))
    write_decisions(tmp_path, "REV-9.decisions.json", "REV-9", sha, [
        ("REV-9-F1", "accepted", {}),
        ("REV-9-F2", "rejected", {"reason": "not a fault"}),
    ])
    write_decisions(tmp_path, "REV-8.stray-decisions.json", "REV-8", sha, [
        ("REV-8-F1", "accepted", {}),
    ])
    report = accuracy.collect(tmp_path, triage.load)
    assert report["skipped_decision_records"] == 1
    assert report["divergent_decision_records"] == 0
    row = report["reviewers"][0]
    assert row["accepted"] == 1 and row["rejected"] == 1 and row["undecided"] == 0


def test_identical_copy_of_a_decision_record_counts_once(tmp_path: Path) -> None:
    # An exact copy of a decision record is not divergent; the decisions count once.
    sha = write_findings(tmp_path, "REV-7.findings.json", findings_doc("REV-7", "ada-model", 1))
    write_decisions(tmp_path, "REV-7.decisions.json", "REV-7", sha, [
        ("REV-7-F1", "accepted", {}),
    ])
    (tmp_path / "copy").mkdir()
    (tmp_path / "copy" / "REV-7.decisions.json").write_bytes(
        (tmp_path / "REV-7.decisions.json").read_bytes()
    )
    report = accuracy.collect(tmp_path, triage.load)
    assert report["divergent_decision_records"] == 0
    row = report["reviewers"][0]
    assert row["accepted"] == 1 and row["undecided"] == 0


@pytest.mark.parametrize("option", ["--md", "--json"])
def test_output_refuses_to_overwrite_an_invalid_record(
    tmp_path: Path, option: str, capsys
) -> None:
    broken = tmp_path / "broken.json"
    broken.write_text(json.dumps({"schema": "review-findings/1", "review_id": "REV-X"}) + "\n")
    before = broken.read_bytes()
    assert triage.main(["accuracy", str(tmp_path), option, str(broken)]) == 1
    assert "must be distinct" in capsys.readouterr().err
    assert broken.read_bytes() == before


def test_output_same_file_under_another_name_refused(records: Path, capsys) -> None:
    # A hard link (or a different-case spelling on macOS/Windows) resolves to
    # another path but is the same file: samefile must catch it.
    link = records / "alias.json"
    link.hardlink_to(records / "REV-1.findings.json")
    before = link.read_bytes()
    assert triage.main(["accuracy", str(records), "--json", str(link)]) == 1
    assert "must be distinct" in capsys.readouterr().err
    assert link.read_bytes() == before


def test_markdown_escapes_backslash_before_pipe(tmp_path: Path) -> None:
    write_findings(tmp_path, "REV-8.findings.json", findings_doc("REV-8", "alice\\| 9 | 9", 1))
    md = accuracy.render_md(accuracy.collect(tmp_path, triage.load))
    rows = [line for line in md.splitlines() if line.startswith("| alice")]
    assert len(rows) == 1
    assert "alice\\\\\\| 9 \\| 9" in rows[0]


def test_symlinked_input_folder_refused(records: Path, tmp_path: Path, capsys) -> None:
    link = tmp_path / "linked"
    link.symlink_to(records, target_is_directory=True)
    assert triage.main(["accuracy", str(link)]) == 1
    assert capsys.readouterr().err != ""


def test_readme_mentioning_schema_not_invalid(tmp_path: Path) -> None:
    (tmp_path / "README.md").write_text(
        "# Records\n\nFindings use the review-findings/1 schema; decisions use "
        "review-decisions/1.\n"
    )
    report = accuracy.collect(tmp_path, triage.load)
    assert report["invalid_records"] == 0


def test_exact_copy_beside_a_disagreeing_record_counts_one_whichever_sorts_first(
    tmp_path: Path,
) -> None:
    # Records A, an exact copy of A, and B of the same length, with B sorting
    # first this time: the divergent count is 1 either way, because contents
    # are counted, not file names.
    sha = write_findings(tmp_path, "REV-10.findings.json", findings_doc("REV-10", "ada-model", 2))
    (tmp_path / "b").mkdir()
    write_decisions(tmp_path / "b", "REV-10.decisions.json", "REV-10", sha, [
        ("REV-10-F2", "rejected", {"reason": "not a fault"}),
    ])
    (tmp_path / "a").mkdir()
    write_decisions(tmp_path / "a", "REV-10.decisions.json", "REV-10", sha, [
        ("REV-10-F1", "accepted", {}),
    ])
    (tmp_path / "a" / "copy").mkdir()
    (tmp_path / "a" / "copy" / "REV-10.decisions.json").write_bytes(
        (tmp_path / "a" / "REV-10.decisions.json").read_bytes()
    )
    report = accuracy.collect(tmp_path, triage.load)
    assert report["divergent_decision_records"] == 1
    assert report["divergent_findings_files"] == 1
    row = report["reviewers"][0]
    assert row["accepted"] == 0 and row["undecided"] == 2


def test_record_with_an_unknown_finding_does_not_cancel_a_valid_one(tmp_path: Path) -> None:
    # A record whose only entry names a finding the findings file does not hold
    # is refused by match and counted as skipped; the valid record still counts.
    sha = write_findings(tmp_path, "REV-11.findings.json", findings_doc("REV-11", "ada-model", 2))
    write_decisions(tmp_path, "REV-11.decisions.json", "REV-11", sha, [
        ("REV-11-F1", "accepted", {}),
        ("REV-11-F2", "rejected", {"reason": "not a fault"}),
    ])
    write_decisions(tmp_path, "REV-11.stray-decisions.json", "REV-11", sha, [
        ("REV-11-F77", "accepted", {}),
    ])
    report = accuracy.collect(tmp_path, triage.load)
    assert report["skipped_decision_records"] == 1
    assert report["divergent_decision_records"] == 0
    row = report["reviewers"][0]
    assert row["accepted"] == 1 and row["rejected"] == 1 and row["undecided"] == 0
