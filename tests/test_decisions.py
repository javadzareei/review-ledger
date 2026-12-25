"""``review-decisions/1``: what a person decided about each finding, and ``triage decide``."""

from __future__ import annotations

import copy
import datetime as dt
import hashlib
import json
import os
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from review_ledger import decisions, triage

REPO = Path(__file__).resolve().parent.parent
EXAMPLES = REPO / "examples" / "records"
F1, F2, F3, F4 = (f"REV-001-F{n}" for n in range(1, 5))


def schema_errors(doc: object) -> list:
    """Validate against the exported schema with the ``jsonschema`` package of the dev extra."""
    from jsonschema import Draft202012Validator

    Draft202012Validator.check_schema(decisions.json_schema())
    return list(Draft202012Validator(decisions.json_schema()).iter_errors(doc))


def example() -> dict:
    """Return the committed example record."""
    return json.loads((EXAMPLES / "REV-001.decisions.json").read_text(encoding="utf-8"))


@pytest.fixture
def findings(tmp_path: Path) -> Path:
    """Copy the example findings into their own folder; the bytes are the ones that Git keeps."""
    path = tmp_path / "REV-001.findings.md"
    path.write_bytes((EXAMPLES / "REV-001.findings.md").read_bytes().replace(b"\r\n", b"\n"))
    return path


def decide(findings: Path, *args: str) -> int:
    return triage.main(["decide", str(findings), *args])


def record(findings: Path) -> Path:
    return findings.with_name("REV-001.decisions.json")


def git(directory: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(directory), "-c", "user.name=t", "-c", "user.email=t@example.com",
         "-c", "commit.gpgsign=false", *args],
        check=True, capture_output=True,
    )


# ---------------------------------------------------------------- the record


def test_the_example_is_valid_in_the_code_and_in_the_schema() -> None:
    doc = example()
    assert triage.validate(doc) == "review-decisions/1"
    assert schema_errors(doc) == []
    doc["decisions"].append({
        "finding_id": F4, "decision": "duplicate", "duplicate_of": F1,
        "decided_by": "Ada", "decided_at": "2026-12-03T09:00:00Z",
    })
    assert triage.validate(doc) == "review-decisions/1"
    assert schema_errors(doc) == []


def _set(key: str, value: object):
    return lambda doc: doc["decisions"][0].__setitem__(key, value)


BROKEN = {
    "unknown top key": lambda d: d.__setitem__("reader", "model-a"),
    "missing review_id": lambda d: d.pop("review_id"),
    "short digest": lambda d: d.__setitem__("findings_sha256", "abc"),
    "missing digest": lambda d: d.pop("findings_sha256"),
    "no entry": lambda d: d.__setitem__("decisions", []),
    "entry is not an object": lambda d: d["decisions"].__setitem__(0, "accepted"),
    "unknown entry key": _set("score", 1),
    "finding_id with a space": _set("finding_id", "F 1"),
    "unknown decision": _set("decision", "maybe"),
    "decision is a list": _set("decision", ["accepted"]),
    "rejected without a reason": lambda d: d["decisions"].__setitem__(
        0, {"finding_id": F1, "decision": "rejected", "decided_by": "a", "decided_at": "2026-12-01T09:00:00Z"}
    ),
    "wont_fix without a reason": lambda d: d["decisions"].__setitem__(
        0, {"finding_id": F1, "decision": "wont_fix", "decided_by": "a", "decided_at": "2026-12-01T09:00:00Z"}
    ),
    "blank reason": _set("reason", "  "),
    "reason on two lines": _set("reason", "one\ntwo"),
    "duplicate without the finding it repeats": _set("decision", "duplicate"),
    "duplicate_of without a duplicate": _set("duplicate_of", F2),
    "nobody decided": lambda d: d["decisions"][0].pop("decided_by"),
    "blank name": _set("decided_by", " "),
    "no time": lambda d: d["decisions"][0].pop("decided_at"),
    "time without a zone": _set("decided_at", "2026-12-01T09:00:00"),
    "time in another zone": _set("decided_at", "2026-12-01T09:00:00+01:00"),
    "evidence is not a link or a commit": _set("evidence", "fixed it"),
    "evidence over http": _set("evidence", "http://example.com/1"),
    "evidence with a line break": _set("evidence", "a1b2c3d\na1b2c3d"),
}


@pytest.mark.parametrize("change", BROKEN.values(), ids=BROKEN.keys())
def test_a_broken_record_is_refused_by_the_code_and_by_the_schema(change) -> None:
    doc = example()
    change(doc)
    with pytest.raises(triage.FormatError):
        triage.validate(doc)
    assert schema_errors(doc)


# Rules that JSON Schema cannot express; the schema names them in its description.
ORDER_AND_LINKS = {
    "an entry before the last one": (
        lambda d: d["decisions"][-1].__setitem__("decided_at", "2026-01-01T00:00:00Z"),
        "only added at the end",
    ),
    "a day that does not exist": (_set("decided_at", "2026-02-30T00:00:00Z"), "not a real time"),
    "a duplicate of itself": (
        lambda d: d["decisions"][-1].update(finding_id=F1, decision="duplicate", duplicate_of=F1),
        "of itself",
    ),
    "a duplicate of a duplicate": (
        lambda d: d["decisions"][-1].update(finding_id=F1, decision="duplicate", duplicate_of=F2),
        "a duplicate itself",
    ),
}


@pytest.mark.parametrize(("change", "message"), ORDER_AND_LINKS.values(), ids=ORDER_AND_LINKS.keys())
def test_order_and_links_between_entries_are_checked(change, message: str) -> None:
    doc = {
        "schema": "review-decisions/1", "review_id": "REV-001", "findings_sha256": "a" * 64,
        "decisions": [
            {"finding_id": F2, "decision": "duplicate", "duplicate_of": F1, "decided_by": "a",
             "decided_at": "2026-02-01T00:00:00Z"},
            {"finding_id": F3, "decision": "accepted", "decided_by": "a",
             "decided_at": "2026-02-01T00:00:00Z"},
        ],
    }
    decisions.validate(copy.deepcopy(doc))
    change(doc)
    with pytest.raises(decisions.DecisionError, match=message):
        decisions.validate(doc)


def test_the_newest_entry_of_a_finding_counts() -> None:
    doc = example()
    history = [e["decision"] for e in doc["decisions"] if e["finding_id"] == F3]
    assert history == ["undecided", "wont_fix"]
    assert decisions.validate(doc)[F3]["decision"] == "wont_fix"


# ---------------------------------------------------------------- triage decide


def test_decide_adds_entries_and_never_changes_an_older_one(
    findings: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert decide(findings, F1, "accepted", "--by", "Ada", "--evidence", "f" * 40) == 0
    first = json.loads(record(findings).read_text(encoding="utf-8"))
    assert first["findings_sha256"] == hashlib.sha256(findings.read_bytes()).hexdigest()
    assert decide(findings, F1, "rejected", "--by", "Bo", "--reason", "The caller already retries") == 0
    second = json.loads(record(findings).read_text(encoding="utf-8"))
    assert second["decisions"][:1] == first["decisions"]
    assert [e["decision"] for e in second["decisions"]] == ["accepted", "rejected"]
    out = capsys.readouterr().out
    assert "REV-001: 4 findings: 0 accepted, 0 wont_fix, 1 rejected, 0 duplicate, 3 open" in out
    assert triage.main(["check", str(record(findings))]) == 0


@pytest.mark.parametrize(
    ("args", "message"),
    [
        ((F1, "rejected"), "needs a reason"),
        ((F1, "wont_fix"), "needs a reason"),
        ((F1, "duplicate"), "needs it"),
        ((F1, "accepted", "--duplicate-of", F2), "belongs to a duplicate"),
        ((F1, "duplicate", "--duplicate-of", F1), "of itself"),
        ((F1, "duplicate", "--duplicate-of", "REV-001-F9"), "has no finding REV-001-F9"),
        (("REV-001-F9", "accepted"), "has no finding REV-001-F9"),
        ((F1, "accepted", "--evidence", "see chat"), "commit hash or an https"),
        ((F1, "accepted", "--reason", "token ghp_" + "a1B2" * 9), "potential credential"),
        ((F1, "accepted", "-o", "decisions.md"), "is a .json file"),
    ],
)
def test_decide_refuses_and_writes_nothing(
    findings: Path, args: tuple[str, ...], message: str,
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(findings.parent)
    before = sorted(findings.parent.iterdir())
    assert decide(findings, *args, "--by", "Ada") == 1
    err = capsys.readouterr().err
    assert message in err
    assert "ghp_" not in err
    assert sorted(findings.parent.iterdir()) == before


def test_decide_refuses_a_findings_file_that_changed(
    findings: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert decide(findings, F1, "accepted", "--by", "Ada") == 0
    kept = record(findings).read_bytes()
    findings.write_bytes(findings.read_bytes().replace(b"60s", b"61s"))
    assert decide(findings, F2, "accepted", "--by", "Ada") == 1
    assert "the file has changed since the decisions were made" in capsys.readouterr().err
    assert record(findings).read_bytes() == kept


def test_decide_refuses_checks_and_a_target_that_is_the_findings_file(
    findings: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert decide(EXAMPLES / "CHK-001.checks.md", F1, "accepted", "--by", "Ada") == 1
    assert "decisions are about a review-findings/1 record" in capsys.readouterr().err
    assert decide(findings, F1, "accepted", "--by", "Ada", "-o", str(findings)) == 1


def test_decide_refuses_when_a_committed_decision_was_changed_or_dropped(
    findings: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert decide(findings, F1, "accepted", "--by", "Ada") == 0
    git(findings.parent, "init", "-q")
    git(findings.parent, "add", ".")
    git(findings.parent, "commit", "-qm", "review")
    committed = record(findings).read_text(encoding="utf-8")
    assert decide(findings, F2, "accepted", "--by", "Ada") == 0  # adding to it is fine

    record(findings).write_text(committed.replace("accepted", "undecided"), encoding="utf-8")
    assert decide(findings, F2, "accepted", "--by", "Ada") == 1
    record(findings).unlink()
    assert decide(findings, F2, "accepted", "--by", "Ada") == 1
    assert capsys.readouterr().err.count("decisions of the last commit are missing or changed") == 2
    assert not record(findings).exists()


@pytest.mark.skipif(os.name == "nt", reason="creating links needs a privilege on Windows")
def test_decide_follows_no_link_and_no_parent_path(
    findings: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    outside = findings.parent / "outside.json"
    outside.write_text("{}", encoding="utf-8")
    record(findings).symlink_to(outside)
    assert decide(findings, F1, "accepted", "--by", "Ada") == 1
    assert "symbolic links are not allowed" in capsys.readouterr().err
    escape = findings.parent / "x" / ".." / "escape.json"
    assert decide(findings, F1, "accepted", "--by", "Ada", "-o", str(escape)) == 1
    assert "parent traversal is not allowed" in capsys.readouterr().err
    assert outside.read_text(encoding="utf-8") == "{}"


def test_an_entry_from_a_clock_that_was_ahead_does_not_block_the_record(findings: Path) -> None:
    doc, sha = triage.load(findings)
    entry = {"finding_id": F1, "decision": "accepted", "decided_by": "Ada"}
    noon = dt.datetime(2026, 12, 1, 12, tzinfo=dt.UTC)
    decisions.add(record(findings), doc, sha, entry, now=noon)
    later = {**entry, "decision": "rejected", "reason": "Not a fault"}
    newest = decisions.add(record(findings), doc, sha, later, now=noon - dt.timedelta(days=30))
    assert newest[F1]["decision"] == "rejected"
    entries = json.loads(record(findings).read_text(encoding="utf-8"))["decisions"]
    assert [item["decided_at"] for item in entries] == ["2026-12-01T12:00:00Z"] * 2


def test_a_long_text_on_two_lines_is_refused_at_once() -> None:
    doc = example()
    doc["decisions"][0]["reason"] = "a" * 1_000_000 + "\n"
    started = time.monotonic()
    with pytest.raises(decisions.DecisionError, match="text on one line"):
        decisions.validate(doc)
    # The first pattern needed 10 seconds for 40,000 letters and would need hours here.
    assert time.monotonic() - started < 5


# ---------------------------------------------------------------- scan and the other commands


def scan(directory: Path, *args: str) -> int:
    return triage.main(["scan", str(directory), *args])


def test_scan_pairs_decisions_with_their_findings(
    findings: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert decide(findings, F1, "accepted", "--by", "Ada") == 0
    summary = findings.parent.parent / f"{findings.parent.name}-summary.json"
    assert scan(findings.parent, "--summary-json", str(summary)) == 0
    assert "decisions REV-001: 4 findings: 1 accepted" in capsys.readouterr().out
    assert json.loads(summary.read_text(encoding="utf-8"))["decisions_records"] == 1


def test_scan_refuses_changed_findings_unknown_ids_and_a_second_record(
    findings: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert decide(findings, F1, "accepted", "--by", "Ada") == 0
    good = record(findings).read_text(encoding="utf-8")

    record(findings).write_text(good.replace(F1, "REV-001-F9"), encoding="utf-8")
    assert scan(findings.parent) == 1
    assert "REV-001 has no finding REV-001-F9" in capsys.readouterr().err

    record(findings).write_text(good, encoding="utf-8")
    second = findings.with_name("again.json")
    second.write_text(good, encoding="utf-8")
    assert scan(findings.parent) == 1
    assert "are also in" in capsys.readouterr().err
    second.unlink()

    findings.write_bytes(findings.read_bytes() + b"\n")
    assert scan(findings.parent) == 1
    assert "the file has changed since the decisions were made" in capsys.readouterr().err


def test_scan_names_decisions_without_findings_and_broken_records(
    findings: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert decide(findings, F1, "accepted", "--by", "Ada") == 0
    findings.unlink()
    assert scan(findings.parent) == 0
    assert "no findings record REV-001 yet" in capsys.readouterr().out
    record(findings).write_text('{"schema": "review-decisions/1", BROKEN', encoding="utf-8")
    assert scan(findings.parent) == 1
    assert "invalid JSON" in capsys.readouterr().err


def test_a_model_answer_cannot_carry_decisions(findings: Path, capsys: pytest.CaptureFixture[str]) -> None:
    answer = findings.with_name("CHK-9.md")
    answer.write_text("I decided:\n```json\n" + json.dumps(example()) + "\n```\n", encoding="utf-8")
    assert scan(findings.parent) == 0
    out = capsys.readouterr().out
    assert f"ignored {answer}" in out
    assert "decisions REV-001" not in out
    assert triage.main(["check", str(answer)]) == 1
    with pytest.raises(triage.FormatError, match="not the answer of a reviewer"):
        triage.expect_answer(EXAMPLES / "REV-001.decisions.json", "REV-001")


def test_scan_generated_accepts_the_default_name(findings: Path) -> None:
    answers = findings.parent / "answers"
    answers.mkdir()
    answer = answers / "REV-001.md"
    answer.write_bytes(findings.read_bytes())
    assert decide(answer, F1, "accepted", "--by", "Ada") == 0
    assert (answers / "REV-001.decisions.json").is_file()
    assert scan(answers, "--generated") == 0
    (answers / "REV-001.decisions.json").rename(answers / "REV-002.decisions.json")
    assert scan(answers, "--generated") == 1


def test_schema_command_prints_the_decisions_schema(capsys: pytest.CaptureFixture[str]) -> None:
    assert triage.main(["schema", "--schema", "decisions"]) == 0
    assert json.loads(capsys.readouterr().out) == decisions.json_schema()
    assert triage.main(["schema"]) == 0
    assert json.loads(capsys.readouterr().out)["review-decisions/1"] == decisions.json_schema()


def test_two_people_deciding_at_once_lose_nothing(findings: Path) -> None:
    doc, sha = triage.load(findings)

    def add(name: str) -> None:
        entry = {"finding_id": F1, "decision": "accepted", "decided_by": name}
        decisions.add(record(findings), doc, sha, entry)

    names = [f"person-{n}" for n in range(8)]
    with ThreadPoolExecutor(8) as pool:
        list(pool.map(add, names))
    kept = json.loads(record(findings).read_text(encoding="utf-8"))["decisions"]
    assert sorted(entry["decided_by"] for entry in kept) == names
