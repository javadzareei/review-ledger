"""``review-ledger triage scan --summary-json``: counts of what a scan found, written as JSON."""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
from pathlib import Path

import pytest

from review_ledger import triage

REPO = Path(__file__).resolve().parent.parent
EXAMPLES = REPO / "examples" / "records"

EXPECTED_EXAMPLE_SUMMARY = {
    "schema": "review-ledger-scan-summary/1",
    "records_validated": 2,
    "findings_records": 1,
    "checks_records": 1,
    "decisions_records": 0,
    "paired_triages": 1,
    "escalated_items": 4,
    "known_invalid_matches": 0,
    "errors": 0,
}


def copy_examples(directory: Path) -> Path:
    """Copy the two valid example records into ``directory`` and return it."""
    directory.mkdir(parents=True, exist_ok=True)
    for source in EXAMPLES.glob("*.md"):
        # Git on Windows may check the examples out with CRLF; the checks record pins LF bytes.
        (directory / source.name).write_bytes(source.read_bytes().replace(b"\r\n", b"\n"))
    return directory


def broken_record(path: Path) -> Path:
    """Write a findings record that names the review schema but is missing its ``reader``."""
    text = (EXAMPLES / "REV-001.findings.md").read_text(encoding="utf-8")
    block = json.loads(text.split("```json", 1)[1].split("```", 1)[0])
    del block["reader"]
    block["review_id"] = "REV-002"
    text = "Broken on purpose.\n```json\n" + json.dumps(block) + "\n```\n"
    path.write_bytes(text.encode("utf-8"))
    return path


def read_summary(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def test_summary_counts_a_clean_scan(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    records = copy_examples(tmp_path / "records")
    out = tmp_path / "out" / "summary.json"
    assert triage.main(["scan", str(records), "--summary-json", str(out)]) == 0
    assert read_summary(out) == EXPECTED_EXAMPLE_SUMMARY
    assert out.read_text(encoding="utf-8").endswith("}\n")
    assert f"wrote {out}" in capsys.readouterr().out


def test_no_summary_file_unless_asked(tmp_path: Path) -> None:
    records = copy_examples(tmp_path / "records")
    assert triage.main(["scan", str(records)]) == 0
    assert sorted(p.name for p in tmp_path.iterdir()) == ["records"]
    assert not list(records.glob("*.json"))


def test_scan_fills_a_summary_dict_and_keeps_its_return_value(tmp_path: Path) -> None:
    records = copy_examples(tmp_path / "records")
    summary: dict = {"stale": True}
    lines, errors = triage.scan([records], False, summary=summary)
    assert errors == []
    assert summary == EXPECTED_EXAMPLE_SUMMARY
    assert (lines, errors) == triage.scan([records], False)


def test_summary_is_written_and_counts_errors_when_a_record_is_invalid(tmp_path: Path) -> None:
    records = copy_examples(tmp_path / "records")
    broken_record(records / "REV-002.md")
    out = tmp_path / "summary.json"
    assert triage.main(["scan", str(records), "--summary-json", str(out)]) == 1
    summary = read_summary(out)
    assert summary["errors"] == 1
    assert summary["records_validated"] == 2
    assert summary["paired_triages"] == 1


def test_summary_counts_known_invalid_matches(tmp_path: Path) -> None:
    records = copy_examples(tmp_path / "records")
    bad = broken_record(records / "REV-002.md")
    sha = hashlib.sha256(bad.read_bytes()).hexdigest()
    known = tmp_path / "known.json"
    known.write_text(
        json.dumps({"records": [{"sha256": sha, "path": str(bad), "reason": "kept as recorded"}]}),
        encoding="utf-8",
    )
    out = tmp_path / "summary.json"
    args = ["scan", str(records), "--known", str(known), "--summary-json", str(out)]
    assert triage.main(args) == 0
    summary = read_summary(out)
    assert summary["known_invalid_matches"] == 1
    assert summary["errors"] == 0


def test_no_summary_is_written_when_the_scan_itself_fails(tmp_path: Path) -> None:
    records = copy_examples(tmp_path / "records")
    out = tmp_path / "summary.json"
    args = ["scan", str(records), "--escalate-severities", "urgent", "--summary-json", str(out)]
    assert triage.main(args) == 1
    assert not out.exists()


def test_summary_must_stay_below_root_when_one_is_given(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    records = copy_examples(root / "records")
    outside = tmp_path / "summary.json"
    assert triage.main(["scan", str(records), "--root", str(root), "--summary-json", str(outside)]) == 1
    assert not outside.exists()
    inside = root / "reports" / "summary.json"
    assert triage.main(["scan", str(records), "--root", str(root), "--summary-json", str(inside)]) == 0
    assert read_summary(inside) == EXPECTED_EXAMPLE_SUMMARY


def test_summary_must_stay_below_output_dir_when_one_is_given(tmp_path: Path) -> None:
    records = copy_examples(tmp_path / "records")
    reports = tmp_path / "reports"
    outside = tmp_path / "summary.json"
    base = ["scan", str(records), "--write", "--output-dir", str(reports)]
    assert triage.main([*base, "--summary-json", str(outside)]) == 1
    assert not outside.exists()
    assert triage.main([*base, "--summary-json", str(reports / "summary.json")]) == 0
    assert (reports / "summary.json").is_file()


def test_summary_is_not_written_through_a_link(tmp_path: Path) -> None:
    records = copy_examples(tmp_path / "records")
    precious = tmp_path / "precious.txt"
    precious.write_text("leave unchanged", encoding="utf-8")
    link = tmp_path / "summary.json"
    try:
        link.symlink_to(precious)
    except (OSError, NotImplementedError):
        pytest.skip("this system does not allow creating links")
    assert triage.main(["scan", str(records), "--summary-json", str(link)]) == 1
    assert precious.read_text(encoding="utf-8") == "leave unchanged"


def test_summary_cannot_overwrite_the_known_invalid_list(tmp_path: Path) -> None:
    records = copy_examples(tmp_path / "records")
    known = tmp_path / "known.json"
    known.write_text('{"records": []}', encoding="utf-8")
    args = ["scan", str(records), "--known", str(known), "--summary-json", str(known)]
    assert triage.main(args) == 1
    assert known.read_text(encoding="utf-8") == '{"records": []}'


def test_revision_scan_does_not_write_its_summary_into_the_repository(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    records = copy_examples(repo / "records")

    def git(*args: str) -> None:
        cmd = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args]
        subprocess.run(cmd, check=True, capture_output=True)

    git("init", "-q", "-b", "main")
    git("add", "-A")
    git("commit", "-q", "-m", "records")
    inside = repo / "summary.json"
    args = ["scan", str(records), "--root", str(repo), "--revision", "HEAD", "--summary-json", str(inside)]
    assert triage.main(args) == 1
    assert not inside.exists()


@pytest.mark.parametrize("name", ["REV-001.md", "CHK-001.md", "notes.md", "data.json"])
def test_summary_never_overwrites_a_scanned_file(tmp_path: Path, name: str) -> None:
    records = copy_examples(tmp_path / "records")
    for source in list(records.glob("*.md")):
        source.rename(records / source.name.replace(".findings", "").replace(".checks", ""))
    target = records / name
    if not target.exists():
        target.write_text("not a review record\n", encoding="utf-8")
    before = {p.name: p.read_bytes() for p in records.iterdir()}
    assert triage.main(["scan", str(records), "--summary-json", str(target)]) == 1
    assert {p.name: p.read_bytes() for p in records.iterdir()} == before


def test_summary_never_overwrites_a_scanned_file_through_root(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    records = copy_examples(root / "records")
    record = next(records.glob("REV-001*.md"))
    before = record.read_bytes()
    args = ["scan", str(records), "--root", str(root), "--summary-json", str(record)]
    assert triage.main(args) == 1
    assert record.read_bytes() == before


def test_summary_never_overwrites_a_report_that_write_would_produce(tmp_path: Path) -> None:
    records = copy_examples(tmp_path / "records")
    report = records / "CHK-001.checks.triage.md"
    assert not report.exists()
    args = ["scan", str(records), "--write", "--summary-json", str(report)]
    assert triage.main(args) == 1
    assert not report.exists()
    assert sorted(p.name for p in records.iterdir()) == ["CHK-001.checks.md", "REV-001.findings.md"]


def test_a_refused_summary_path_leaves_other_reports_unwritten(tmp_path: Path) -> None:
    records = copy_examples(tmp_path / "records")
    record = next(records.glob("REV-001*.md"))
    args = ["scan", str(records), "--write", "--summary-json", str(record)]
    assert triage.main(args) == 1
    assert not list(records.glob("*.triage.md"))


def test_a_second_run_may_replace_the_summary_kept_in_the_scanned_folder(tmp_path: Path) -> None:
    records = copy_examples(tmp_path / "records")
    out = records / "s.json"
    args = ["scan", str(records), "--summary-json", str(out)]
    assert triage.main(args) == 0
    first = read_summary(out)
    assert first["records_validated"] == 2
    assert triage.main(args) == 0
    assert read_summary(out) == first


@pytest.mark.parametrize(
    "content",
    ['{"schema": "something-else/1"}', "[1, 2]", "not json at all", '{"no_schema": true}'],
)
def test_only_a_real_earlier_summary_may_be_replaced(tmp_path: Path, content: str) -> None:
    records = copy_examples(tmp_path / "records")
    target = records / "data.json"
    target.write_text(content, encoding="utf-8")
    assert triage.main(["scan", str(records), "--summary-json", str(target)]) == 1
    assert target.read_text(encoding="utf-8") == content


def test_a_record_is_still_refused_after_summaries_become_replaceable(tmp_path: Path) -> None:
    records = copy_examples(tmp_path / "records")
    record = next(records.glob("REV-001*.md"))
    before = record.read_bytes()
    assert triage.main(["scan", str(records), "--summary-json", str(record)]) == 1
    assert record.read_bytes() == before


def test_summary_counts_match_the_scan_output(tmp_path: Path) -> None:
    records = copy_examples(tmp_path / "records")
    summary: dict = {}
    lines, _ = triage.scan([records], False, summary=summary)
    printed = next(x for x in lines if x.startswith("triage "))
    found = re.search(r": (\d+) findings, (\d+) accepted, escalated (\d+)", printed)
    assert found is not None
    assert summary["escalated_items"] == int(found.group(3))
