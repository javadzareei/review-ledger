"""Offline SARIF import regression coverage."""
import json
from pathlib import Path

import pytest

from review_ledger import cli, triage
from review_ledger._sarif import render_sarif
from review_ledger.importers import build_sarif_document


def location(uri, start=2, end=4):
    return {"physicalLocation": {
        "artifactLocation": {"uri": uri}, "region": {"startLine": start, "endLine": end},
    }}


def fixture():
    return {"version": "2.1.0", "runs": [{
        "tool": {"driver": {"name": "Scanner", "semanticVersion": "1.2",
                            "rules": [{"id": "R1", "defaultConfiguration": {"level": "error"},
                                       "messageStrings": {"m": {"text": "Check {0}"}}}]}},
        "versionControlProvenance": [{"revisionId": "a" * 40}],
        "results": [
            {"ruleId": "R1", "message": {"id": "m", "arguments": ["input"]},
             "locations": [location("src/a%20b.py")]},
            {"ruleId": "R2", "kind": "open", "level": "note", "message": {"text": "Question"},
             "locations": [location("src/c.py", 5, 5)]},
            {"ruleId": "R3", "kind": "review", "level": "none", "message": {"text": "Review"},
             "locations": [location("%2e%2e/private.py")]},
            {"ruleId": "R4", "kind": "pass"},
            {"ruleId": "R5", "kind": "notApplicable"},
            {"ruleId": "R6", "kind": "informational"},
            {"ruleId": "R7", "suppressions": [{"kind": "external"}]},
            {"ruleId": "R8", "message": {"text": "No location"}},
        ],
    }]}


def test_import_mapping_and_summary():
    doc, suppressed, skipped = build_sarif_document(fixture(), review_id="REV-1", files=["extra.py"])
    assert (suppressed, skipped) == (1, 3)
    assert doc == {
        "schema": "review-findings/1", "review_id": "REV-1", "reader": "Scanner 1.2",
        "subject": {"commit": "a" * 40, "files": ["extra.py", "src/a b.py", "src/c.py"]},
        "findings": [
            {"finding_id": "F001", "file_line": "src/a b.py:2-4", "severity": "high",
             "claim": "[R1] Check input", "verdict": "defect", "patch": None},
            {"finding_id": "F002", "file_line": "src/c.py:5", "severity": "low",
             "claim": "[R2] Question", "verdict": "question", "patch": None},
            {"finding_id": "F003", "file_line": "none", "severity": "info",
             "claim": "[R3] Review", "verdict": "question", "patch": None},
            {"finding_id": "F004", "file_line": "none", "severity": "medium",
             "claim": "[R8] No location", "verdict": "defect", "patch": None},
        ],
    }


def test_cli_refuses_overwrite_and_accepts_run(tmp_path: Path, capsys):
    data = fixture()
    data["runs"] *= 2
    src = tmp_path / "input.sarif"
    src.write_text(json.dumps(data))
    out = tmp_path / "findings.json"
    args = ["triage", "import", str(src), "--id", "REV-2", "-o", str(out)]
    assert cli.main(args) == 1
    assert "--run" in capsys.readouterr().err
    assert cli.main([*args, "--run", "2", "--reader", "Override", "--commit", "abc1234"]) == 0
    assert "1 suppressed" in capsys.readouterr().out
    before = out.read_bytes()
    doc = json.loads(before)
    assert doc["reader"] == "Override"
    assert doc["subject"]["commit"] == "abc1234"
    assert cli.main([*args, "--run", "1"]) == 1
    assert out.read_bytes() == before
    assert cli.main(["triage", "check", str(out)]) == 0


@pytest.mark.parametrize("uri", ["/abs.py", "file:///a.py", "C:/x.py", "%2e%2e/x.py", "a%00.py"])
def test_unsafe_locations(uri):
    data = fixture()
    data["runs"][0]["results"] = [{"ruleId": "R", "message": {"text": "bad"}, "locations": [location(uri)]}]
    doc, *_ = build_sarif_document(data, review_id="X", files=["safe.py"])
    assert doc["findings"][0]["file_line"] == "none"
    assert doc["subject"]["files"] == ["safe.py"]


def test_rendered_report_roundtrip():
    report = {"rows": [
        {"finding_id": "A", "severity": "high", "finding_verdict": "defect",
         "file_line": "src/a.py:2-4", "claim": "Fix", "check": "agree", "escalated": False},
        {"finding_id": "B", "severity": "low", "finding_verdict": "defect",
         "file_line": "src/b.py:6", "claim": "Fix", "check": "agree", "escalated": False},
    ], "new_findings": []}
    doc, *_ = build_sarif_document(json.loads(render_sarif(report)), review_id="X", commit="abcdef0")
    assert [(f["file_line"], f["severity"]) for f in doc["findings"]] == [
        ("src/a.py:2-4", "high"), ("src/b.py:6", "low"),
    ]
    assert triage.validate(doc) == "review-findings/1"


@pytest.mark.parametrize("data", ["not json", "{}", '{"version":"2.1.0","runs":[]}'])
def test_bad_cli_inputs(tmp_path, capsys, data):
    p = tmp_path / "bad.sarif"
    p.write_text(data)
    out = tmp_path / "findings.json"
    assert cli.main(["triage", "import", str(p), "--id", "X", "-o", str(out)]) == 1
    assert "error:" in capsys.readouterr().err
    assert not out.exists()


def test_missing_message():
    data = fixture()
    del data["runs"][0]["results"][0]["message"]
    with pytest.raises(triage.FormatError, match=r"results\[0\].message"):
        build_sarif_document(data, review_id="X")


@pytest.mark.parametrize("bad_run", [None, {}, {"tool": {"driver": []}}])
def test_explicit_run_ignores_malformed_unselected_run(bad_run):
    data = fixture()
    data["runs"].insert(0, bad_run)
    with pytest.raises(triage.FormatError, match=r"choose --run N \(1: \?, 2: Scanner\)"):
        build_sarif_document(data, review_id="X")
    doc, *_ = build_sarif_document(data, review_id="X", run_number=2)
    assert doc["reader"] == "Scanner 1.2"
    with pytest.raises(triage.FormatError, match=r"runs\[0\]"):
        build_sarif_document(data, review_id="X", run_number=1)


@pytest.mark.parametrize("failure", ["write", "close"])
def test_cli_removes_partial_output_and_can_retry(tmp_path, capsys, monkeypatch, failure):
    src = tmp_path / "input.sarif"
    src.write_text(json.dumps(fixture()))
    out = tmp_path / "findings.json"
    args = ["triage", "import", str(src), "--id", "X", "-o", str(out)]
    original_open = Path.open

    class FailingOutput:
        def __init__(self, handle):
            self.handle = handle

        def __enter__(self):
            return self

        def write(self, text):
            if failure == "write":
                self.handle.write(text[:20])
                raise OSError("simulated write failure")
            return self.handle.write(text)

        def __exit__(self, exc_type, exc, traceback):
            self.handle.close()
            if failure == "close":
                raise OSError("simulated close failure")

    def failing_open(path, mode="r", *args, **kwargs):
        handle = original_open(path, mode, *args, **kwargs)
        if path == out and mode == "x":
            return FailingOutput(handle)
        return handle

    with monkeypatch.context() as patch:
        patch.setattr(Path, "open", failing_open)
        assert cli.main(args) == 1
        assert f"simulated {failure} failure" in capsys.readouterr().err
        assert not out.exists()
    assert cli.main(args) == 0
    assert triage.validate(json.loads(out.read_text())) == "review-findings/1"

@pytest.mark.parametrize(("statuses", "suppressed"), [
    (["rejected"], 0),
    (["underReview"], 0),
    (["accepted"], 1),
    (["rejected", "accepted"], 1),
    ([None], 1),
])
def test_suppression_status(statuses, suppressed):
    data = fixture()
    result = data["runs"][0]["results"][0]
    result["suppressions"] = [
        {"kind": "inSource", **({"status": status} if status is not None else {})}
        for status in statuses
    ]
    data["runs"][0]["results"] = [result]
    doc, count, skipped = build_sarif_document(data, review_id="X", files=["safe.py"])
    assert (count, skipped) == (suppressed, 0)
    assert len(doc["findings"]) == 1 - suppressed


def test_message_template_escaped_braces():
    data = fixture()
    driver = data["runs"][0]["tool"]["driver"]
    driver["rules"][0]["messageStrings"]["m"]["text"] = "use {{x}} not {0}; {{1}}"
    doc, *_ = build_sarif_document(data, review_id="X")
    assert doc["findings"][0]["claim"] == "[R1] use {x} not input; {1}"


def test_claim_length_limit():
    data = fixture()
    data["runs"][0]["results"][0]["message"] = {"text": "x" * 3000}
    doc, *_ = build_sarif_document(data, review_id="X")
    assert doc["findings"][0]["claim"] == ("[R1] " + "x" * 3000)[:1000] + "..."


@pytest.mark.parametrize("reference", [
    {"rule": {"id": "extension-rule", "index": 0, "toolComponent": {"index": 0}}},
    {"ruleId": "extension-rule", "rule": {"toolComponent": {"index": 0}}},
    {"rule": {"index": 0, "toolComponent": {"index": 0}}},
])
def test_extension_rule_reference(reference):
    data = fixture()
    run = data["runs"][0]
    run["tool"]["extensions"] = [{"name": "Pack", "rules": [{
        "id": "extension-rule", "defaultConfiguration": {"level": "note"},
        "messageStrings": {"m": {"text": "Pack {0}"}},
    }]}]
    run["results"] = [{**reference, "message": {"id": "m", "arguments": ["input"]},
                       "locations": [location("src/a.py")]}]
    doc, *_ = build_sarif_document(data, review_id="X")
    assert doc["findings"][0]["severity"] == "low"
    assert doc["findings"][0]["claim"] == "[extension-rule] Pack input"


@pytest.mark.parametrize("reference", [
    {"ruleId": "R1/1", "ruleIndex": 0},
    {"ruleId": "R1/1", "ruleIndex": 0, "rule": {"index": -1}},
    {"ruleId": None, "rule": {"id": "R1/1", "index": 0}},
    {"rule": {"id": "R1/1", "index": 0}},
])
def test_driver_rule_index_with_sub_id(reference):
    data = fixture()
    data["runs"][0]["results"] = [{**reference, "message": {"text": "Sub-rule"},
                                   "locations": [location("src/a.py")]}]
    doc, *_ = build_sarif_document(data, review_id="X")
    assert doc["findings"][0]["severity"] == "high"
    assert doc["findings"][0]["claim"] == "[R1/1] Sub-rule"


@pytest.mark.parametrize("status", [None, "Rejected", "unknown", 123, []])
def test_unknown_suppression_status_keeps_finding(status):
    data = fixture()
    result = data["runs"][0]["results"][0]
    result["suppressions"] = [{"kind": "inSource", "status": status}]
    data["runs"][0]["results"] = [result]
    doc, count, skipped = build_sarif_document(data, review_id="X")
    assert (count, skipped) == (0, 0)
    assert len(doc["findings"]) == 1
