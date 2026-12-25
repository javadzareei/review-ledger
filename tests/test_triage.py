"""Tests for review_ledger.triage (ported reference suite plus regression tests)."""

from __future__ import annotations

import copy
import hashlib
import json
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from review_ledger import triage
from review_ledger._security import SecretFilter
from review_ledger.providers import BriefError

FINDINGS = {
    "schema": "review-findings/1",
    "review_id": "REV-9",
    "reader": "reviewer-a",
    "subject": {"files": ["docs/design-draft.md"], "commit": "d069a6f"},
    "findings": [
        {
            "finding_id": "REV-9-F1",
            "file_line": "docs/design-draft.md:120",
            "severity": "high",
            "claim": "The gate uses 15 % | not 10 %",
            "verdict": "defect",
            "patch": "say 10 %",
        },
        {
            "finding_id": "REV-9-F2",
            "file_line": "src/x.py:4-9",
            "severity": "low",
            "claim": "typo",
            "verdict": "gap",
            "patch": None,
        },
        {
            "finding_id": "REV-9-F3",
            "file_line": "none",
            "severity": "medium",
            "claim": "unclear seed",
            "verdict": "question",
            "patch": None,
        },
        {
            "finding_id": "REV-9-F4",
            "file_line": "src/y.py",
            "severity": "info",
            "claim": "fine",
            "verdict": "confirmed",
            "patch": None,
            "decision_relevant": True,
        },
    ],
}

CHECKS = {
    "schema": "review-checks/1",
    "review_id": "CHK-17",
    "checks_review": "REV-9",
    "reader": "reviewer-b",
    "checks": [
        {
            "finding_id": "REV-9-F1",
            "verdict": "disagree",
            "reason": "line 120 says 10 %",
            "file_line": "docs/design-draft.md:120",
        },
        {"finding_id": "REV-9-F2", "verdict": "agree", "reason": "yes"},
        {"finding_id": "REV-9-F3", "verdict": "cannot_verify", "reason": "file not opened"},
    ],
    "new_findings": [
        {
            "finding_id": "CHK-17-N1",
            "file_line": "src/z.py:1",
            "severity": "low",
            "claim": "missing test",
            "verdict": "gap",
            "patch": None,
        }
    ],
}


def record(doc: dict, prose: str = "Answer text.\n") -> str:
    """Wrap a findings or checks dict in a Markdown record with a json fence."""
    return f"# Record\n\n{prose}\n```json\n{json.dumps(doc, indent=1)}\n```\n"


class ValidateTests(unittest.TestCase):
    """Schema validation for review-findings/1 and review-checks/1."""

    def test_checks_require_findings_digest_by_default(self) -> None:
        """All four entry points must require an explicit legacy opt-in."""
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "CHK-17.json"
            path.write_text(json.dumps(CHECKS), encoding="utf-8")
            with self.assertRaisesRegex(triage.FormatError, "findings_sha256"):
                triage.validate(CHECKS)
            with self.assertRaisesRegex(triage.FormatError, "findings_sha256"):
                triage.load(path)
            with self.assertRaisesRegex(triage.FormatError, "findings_sha256"):
                triage.expect_answer(path, "CHK-17")
            with self.assertRaisesRegex(triage.FormatError, "findings_sha256"):
                triage.triage(FINDINGS, "0" * 64, CHECKS)

    def test_secret_check_after_json_decoding(self) -> None:
        """Only the decoded content contains the synthetic database URL."""
        doc = copy.deepcopy(FINDINGS)
        doc["findings"][0]["claim"] = "postgres://app:" + "Zq9" * 4 + "@db.internal/app"
        with tempfile.TemporaryDirectory() as d:
            for suffix, text in ((".json", json.dumps(doc)), (".md", record(doc))):
                with self.subTest(suffix=suffix):
                    raw = text.replace("postgres:", r"postgres\u003a")
                    SecretFilter().check(raw)
                    path = Path(d) / ("REV-9" + suffix)
                    path.write_text(raw, encoding="utf-8")
                    with self.assertRaisesRegex(BriefError, "password in a URL"):
                        triage.load(path)

    def test_answer_commit_prefix_must_be_long_enough(self) -> None:
        """Even a matching prefix can be too short."""
        doc = copy.deepcopy(FINDINGS)
        doc["subject"]["commit"] = "d069"
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "REV-9.json"
            path.write_text(json.dumps(doc), encoding="utf-8")
            with self.assertRaisesRegex(triage.FormatError, "subject commit"):
                triage.expect_answer(path, "REV-9", commit="d069a6f")

    def test_single_line_range_is_valid(self) -> None:
        """An inclusive range may start and end on the same line."""
        doc = copy.deepcopy(FINDINGS)
        doc["findings"][1]["file_line"] = "src/x.py:4-4"
        self.assertEqual(triage.validate(doc), "review-findings/1")

    def test_good_objects(self) -> None:
        self.assertEqual(triage.validate(FINDINGS), "review-findings/1")
        self.assertEqual(triage.validate(CHECKS, legacy=True), "review-checks/1")

    def test_each_broken_field_is_refused(self) -> None:
        cases = [
            ("findings", 0, "severity", "urgent"),
            ("findings", 0, "verdict", "maybe"),
            ("findings", 0, "file_line", "src/a.py:0"),
            ("findings", 0, "finding_id", "has space"),
            ("findings", 0, "claim", " "),
            ("findings", 0, "patch", 3),
            ("findings", 0, "decision_relevant", "yes"),
        ]
        for key, i, field, value in cases:
            with self.subTest(field=field):
                doc = copy.deepcopy(FINDINGS)
                doc[key][i][field] = value
                with self.assertRaises(triage.FormatError):
                    triage.validate(doc)
        doc = copy.deepcopy(FINDINGS)
        del doc["findings"][1]["patch"]
        with self.assertRaises(triage.FormatError):
            triage.validate(doc)
        doc = copy.deepcopy(FINDINGS)
        doc["findings"][1]["finding_id"] = "REV-9-F1"
        with self.assertRaisesRegex(triage.FormatError, "twice"):
            triage.validate(doc)
        for missing in (None, "absent"):
            doc = copy.deepcopy(CHECKS)
            if missing is None:
                doc["new_findings"] = None
            else:
                del doc["new_findings"]
            with self.subTest(new_findings=missing), self.assertRaises(triage.FormatError):
                triage.validate(doc, legacy=True)
        doc = copy.deepcopy(CHECKS)
        doc["checks"][0]["verdict"] = "partly"
        with self.assertRaises(triage.FormatError):
            triage.validate(doc, legacy=True)
        for bad in (None, [], "x", {"schema": "other/1", "review_id": "a", "reader": "b"}):
            with self.assertRaises(triage.FormatError):
                triage.validate(bad)

    def test_broken_record_errors_name_location(self) -> None:
        def missing_subject(doc: dict) -> None:
            del doc["subject"]

        def missing_second_finding_id(doc: dict) -> None:
            del doc["findings"][1]["finding_id"]

        def duplicate_finding_id(doc: dict) -> None:
            doc["findings"][1]["finding_id"] = "REV-9-F1"

        def missing_second_check_id(doc: dict) -> None:
            del doc["checks"][1]["finding_id"]

        def missing_new_finding_id(doc: dict) -> None:
            del doc["new_findings"][0]["finding_id"]

        def typo_key(doc: dict) -> None:
            doc["findings"][0]["sevrity"] = doc["findings"][0].pop("severity")

        cases = [
            ("missing subject", FINDINGS, False, missing_subject, r"^top:"),
            ("missing findings[1] id", FINDINGS, False, missing_second_finding_id, r"^findings\[1\]:"),
            ("duplicate finding_id", FINDINGS, False, duplicate_finding_id, r"^findings:"),
            ("missing checks[1] id", CHECKS, True, missing_second_check_id, r"^checks\[1\]:"),
            ("missing new_findings[0] id", CHECKS, True, missing_new_finding_id, r"^new_findings\[0\]:"),
            ("unknown key typo", FINDINGS, False, typo_key, r"'sevrity'"),
        ]
        for label, base, legacy, mutate, pattern in cases:
            with self.subTest(label=label):
                doc = copy.deepcopy(base)
                mutate(doc)
                with self.assertRaisesRegex(triage.FormatError, pattern):
                    triage.validate(doc, legacy=legacy)


class LoadAndFenceTests(unittest.TestCase):
    """Loading Markdown and JSON records and robust fenced-block parsing."""

    def test_markdown_record_last_block_counts_and_sha_is_of_the_file(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "REV-9.md"
            older = copy.deepcopy(FINDINGS)
            older["findings"] = older["findings"][:1]
            text = record(older, "First try.\n```json\n{not json\n```\n") + record(FINDINGS)
            p.write_text(text, encoding="utf-8", newline="\n")
            doc, sha = triage.load(p)
            self.assertEqual(len(doc["findings"]), 4)
            self.assertEqual(sha, hashlib.sha256(text.encode()).hexdigest())

    def test_crlf_record(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "REV-9.md"
            p.write_bytes(record(FINDINGS).replace("\n", "\r\n").encode())
            doc, _ = triage.load(p)
            self.assertEqual(doc["review_id"], "REV-9")

    def test_record_without_block_is_an_error(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "x.md"
            p.write_text('no json here\n```json\n{"a": 1}\n```\n', encoding="utf-8")
            with self.assertRaisesRegex(triage.FormatError, "no ```json block"):
                triage.load(p)

    def test_markdown_with_non_json_code_fences_parses_in_load_and_scan(self) -> None:
        """Regression test: python/text/diff fences before a json block do not break load, answer, or scan."""
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            p = root / "review.md"
            content = (
                "Check:\n"
                "```python\n"
                "print(4)\n"
                "```\n"
                "Result:\n"
                "```text\n"
                "4\n"
                "```\n"
                "Diff:\n"
                "```diff\n"
                "-old\n"
                "+new\n"
                "```\n"
                "JSON:\n"
                "```json\n"
                + json.dumps(FINDINGS)
                + "\n```\n"
            )
            p.write_text(content, encoding="utf-8")
            doc, _ = triage.load(p)
            self.assertEqual(doc["review_id"], "REV-9")
            doc2, _ = triage.expect_answer(p, "REV-9", "d069a6f")
            self.assertEqual(doc2["review_id"], "REV-9")
            lines, errors = triage.scan([root], write=False)
            self.assertEqual(errors, [])
            self.assertTrue(any("ok " in line and "REV-9" in line for line in lines))

    def test_tilde_fences_nested_fences_and_indented_closing_fence(self) -> None:
        """Regression test: tilde fences, longer outer fences, indented closings, and unclosed blocks."""
        md = (
            "Outer markdown block containing a fake json fence:\n"
            "````markdown\n"
            "```json\n"
            '{"schema": "review-findings/1", "review_id": "INNER"}\n'
            "```\n"
            "````\n"
            "Real block using tildes and indented closing fence:\n"
            "  ~~~json\n"
            + json.dumps(FINDINGS)
            + "\n"
            "  ~~~\n"
            "Unclosed trailing fence:\n"
            "```json\n"
            '{"schema": "review-findings/1", "review_id": "UNCLOSED"}\n'
        )
        blocks = triage.iter_json_blocks(md)
        self.assertEqual(len(blocks), 1)
        self.assertEqual(json.loads(blocks[0].content)["review_id"], "REV-9")


def _checks(verdict: str, **others: str) -> dict:
    """``CHECKS`` with ``verdict`` on every finding, except those named in ``others``."""
    checks = copy.deepcopy(CHECKS)
    checks["checks"] = [
        {"finding_id": f["finding_id"], "verdict": others.get(f["finding_id"], verdict), "reason": "read it"}
        for f in FINDINGS["findings"]
    ]
    return checks


class TriageLogicTests(unittest.TestCase):
    """Escalation rules, deterministic spot-check, configurable options, and Markdown rendering."""

    def setUp(self) -> None:
        self.t = triage.triage(FINDINGS, "00000000" + "0" * 56, CHECKS, legacy=True)

    def test_escalates_only_what_needs_review(self) -> None:
        esc = {r["finding_id"]: r["escalated"] for r in self.t["rows"]}
        self.assertEqual(esc["REV-9-F1"], ["disagreement"])
        self.assertEqual(esc["REV-9-F2"], ["random spot-check"])  # the only one about to be accepted
        self.assertEqual(esc["REV-9-F3"], ["checker could not verify a medium finding"])
        self.assertEqual(esc["REV-9-F4"], ["not checked", "decision relevant"])
        self.assertEqual(
            self.t["counts"],
            {
                "findings": 4,
                "accepted": 0,
                "escalated": 5,
                "disagree": 1,
                "cannot_verify": 1,
                "unchecked": 1,
                "new_findings": 1,
            },
        )

    def test_random_pick_is_deterministic_from_sha(self) -> None:
        self.assertEqual(triage.random_pick("0000000a" + "f" * 56, 4), 1 + 10 % 4)
        report = triage.triage(FINDINGS, "00000002" + "0" * 56, _checks("agree"), legacy=True)
        # F4 is decision relevant, so the sample is drawn from F1 to F3: 1 + 2 mod 3 = 3.
        self.assertEqual(report["random_pick"], 3)
        self.assertEqual(report["random_picks"], [3])

    def test_spot_check_draws_only_from_findings_about_to_be_accepted(self) -> None:
        checks = _checks("agree", **{"REV-9-F1": "disagree"})
        for sample_size, want in ((0, []), (1, [2]), (2, [2, 3]), (9, [2, 3])):
            for sha in ("00000000", "00000002"):
                report = triage.triage(
                    FINDINGS, sha + "0" * 56, checks, legacy=True, sample_size=sample_size
                )
                self.assertEqual(report["random_picks"], want, (sample_size, sha))
                self.assertEqual(report["counts"]["accepted"], 2 - len(want))
        other = triage.triage(FINDINGS, "00000001" + "0" * 56, checks, legacy=True)
        self.assertEqual(other["random_picks"], [3])

    def test_header_says_when_there_was_no_accepted_finding_to_sample(self) -> None:
        report = triage.triage(FINDINGS, "0" * 64, _checks("disagree"), legacy=True)
        self.assertEqual((report["random_pick"], report["random_picks"]), (0, []))
        self.assertIn("- Random spot-check: none (no accepted finding to sample)", triage.render_md(report))
        off = triage.triage(FINDINGS, "0" * 64, _checks("disagree"), legacy=True, sample_size=0)
        self.assertNotIn("no accepted finding to sample", triage.render_md(off))

    def test_checks_of_another_review_are_refused(self) -> None:
        c = copy.deepcopy(CHECKS)
        c["checks_review"] = "REV-8"
        with self.assertRaisesRegex(triage.FormatError, "REV-8"):
            triage.triage(FINDINGS, "0" * 64, c, legacy=True)

    def test_unknown_check_ids_are_listed(self) -> None:
        c = copy.deepcopy(CHECKS)
        c["checks"].append({"finding_id": "REV-9-F9", "verdict": "agree", "reason": "?"})
        c["checks"].append({"finding_id": "REV-9-F8", "verdict": "agree", "reason": "?"})
        report = triage.triage(FINDINGS, "0" * 64, c, legacy=True)
        self.assertEqual(report["unknown_check_ids"], ["REV-9-F8", "REV-9-F9"])
        self.assertIn(
            "- Checks of ids the review does not have: REV-9-F8, REV-9-F9", triage.render_md(report)
        )

    def test_markdown_names_every_random_pick(self) -> None:
        report = triage.triage(FINDINGS, "a" * 64, CHECKS, legacy=True)
        report["random_pick"] = 1
        report["random_picks"] = [1, 3]
        self.assertIn("- Random spot-check: finding 1, 3 of 4", triage.render_md(report))

    def test_markdown_labels_legacy_record_without_digest(self) -> None:
        self.assertIn("(legacy record without a findings digest)", triage.render_md(self.t))
        checks = copy.deepcopy(CHECKS)
        checks["findings_sha256"] = "a" * 64
        checks["subject_commit"] = FINDINGS["subject"]["commit"]
        bound = triage.triage(FINDINGS, "a" * 64, checks, checks_sha="b" * 64)
        self.assertNotIn("legacy record without a findings digest", triage.render_md(bound))

    def test_checker_file_line_is_preserved(self) -> None:
        lines = {row["finding_id"]: row["check_file_line"] for row in self.t["rows"]}
        self.assertEqual(
            lines,
            {
                "REV-9-F1": "docs/design-draft.md:120",
                "REV-9-F2": "",
                "REV-9-F3": "",
                "REV-9-F4": "",
            },
        )

    def test_escalation_severities_follow_severity_order(self) -> None:
        report = triage.triage(
            FINDINGS, "a" * 64, CHECKS, legacy=True,
            escalation_severities={"low", "critical", "medium", "info", "high"},
        )
        self.assertEqual(report["escalation_severities"], ["critical", "high", "medium", "low", "info"])

    def test_markdown_escapes_pipes_and_lists_sections(self) -> None:
        md = triage.render_md(triage.triage(FINDINGS, "0" * 64, CHECKS, legacy=True, sample_size=0))
        self.assertIn("15 % \\| not 10 %", md)
        self.assertIn("## Escalated", md)
        self.assertIn("| CHK-17-N1 | low |", md)
        accepted = md.split("## Accepted")[1]
        self.assertIn("REV-9-F2", accepted)
        self.assertNotIn("REV-9-F1", accepted)

    def test_low_cannot_verify_not_labelled_accepted(self) -> None:
        """Regression test: low/info cannot_verify findings are NOT placed in ## Accepted."""
        findings = {
            "schema": "review-findings/1",
            "review_id": "R1",
            "reader": "reader-a",
            "subject": {"commit": "abcdef1", "files": ["a.py"]},
            "findings": [
                {
                    "finding_id": "F1",
                    "file_line": "a.py:1",
                    "severity": "high",
                    "claim": "c1",
                    "verdict": "defect",
                    "patch": None,
                },
                {
                    "finding_id": "F2",
                    "file_line": "a.py:2",
                    "severity": "low",
                    "claim": "c2",
                    "verdict": "gap",
                    "patch": None,
                },
            ],
        }
        checks = {
            "schema": "review-checks/1",
            "review_id": "C1",
            "checks_review": "R1",
            "reader": "reader-b",
            "checks": [
                {"finding_id": "F1", "verdict": "disagree", "reason": "no"},
                {"finding_id": "F2", "verdict": "cannot_verify", "reason": "no context"},
            ],
            "new_findings": [],
        }
        report = triage.triage(findings, "00000000" + "0" * 56, checks, legacy=True)
        self.assertEqual(report["counts"]["accepted"], 0)
        self.assertEqual(report["counts"]["cannot_verify"], 1)
        md = triage.render_md(report)
        accepted_part = md.split("## Accepted")[1].split("## Unverified (not escalated)")[0]
        unverified_part = md.split("## Unverified (not escalated)")[1]
        self.assertNotIn("| F2 |", accepted_part)
        self.assertIn("| F2 | low | a.py:2 | c2 | cannot_verify | no context |", unverified_part)

    def test_schemas_and_neutral_escalation_labels(self) -> None:
        """Regression test: uses review-findings/1, review-checks/1, and neutral 'escalated' labels."""
        self.assertEqual(triage.FINDINGS_SCHEMA, "review-findings/1")
        self.assertEqual(triage.CHECKS_SCHEMA, "review-checks/1")
        self.assertEqual(triage.OLD_DEFAULT_KNOWN, Path("reviews/known-invalid.json"))
        md = triage.render_md(self.t)
        self.assertIn("## Escalated", md)
        self.assertIn("Escalated: 5.", md)
        self.assertIn("Random spot-check:", md)

    def test_configurable_escalation_severities_and_sample_size(self) -> None:
        """Regression test: escalation_severities and sample_size are configurable."""
        # Raising threshold to critical/high only: medium cannot_verify (REV-9-F3) is NOT escalated
        # Setting sample_size=0 disables random spot-check
        report = triage.triage(
            FINDINGS,
            "00000000" + "0" * 56,
            CHECKS,
            legacy=True,
            escalation_severities={"critical", "high"},
            sample_size=0,
        )
        esc = {r["finding_id"]: r["escalated"] for r in report["rows"]}
        self.assertEqual(esc["REV-9-F1"], ["disagreement"])
        self.assertEqual(esc["REV-9-F3"], [])
        self.assertEqual(report["random_pick"], 0)
        self.assertEqual(report["random_picks"], [])

        # sample_size=2 picks two distinct deterministic findings
        report2 = triage.triage(
            FINDINGS, "00000000" + "0" * 56, _checks("agree"), legacy=True, sample_size=2
        )
        self.assertEqual(len(report2["random_picks"]), 2)
        self.assertEqual(len(set(report2["random_picks"])), 2)
        self.assertIn(1, report2["random_picks"])

        # Invalid severity or negative sample size raises FormatError
        with self.assertRaises(triage.FormatError):
            triage.triage(FINDINGS, "0" * 64, CHECKS, legacy=True, escalation_severities={"urgent"})
        with self.assertRaises(triage.FormatError):
            triage.triage(FINDINGS, "0" * 64, CHECKS, legacy=True, sample_size=-1)


class ScanTests(unittest.TestCase):
    """Directory scanning, pairing, idempotent writes, and SHA-256 known-invalid allowlist."""

    def test_pairs_writes_once_and_reports_errors(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "reader-a").mkdir()
            (root / "reader-b").mkdir()
            (root / "reader-a/REV-9.md").write_text(record(FINDINGS), encoding="utf-8")
            (root / "reader-b/CHK-17.md").write_text(record(CHECKS), encoding="utf-8")
            (root / "reader-b/plain.md").write_text("no block", encoding="utf-8")
            orphan = copy.deepcopy(CHECKS)
            orphan["review_id"], orphan["checks_review"] = "CHK-18", "REV-10"
            (root / "reader-b/CHK-18.md").write_text(record(orphan), encoding="utf-8")
            (root / "reader-a/brief.md").write_text(
                'End with a block of schema "review-findings/1".', encoding="utf-8"
            )
            (root / "reader-a/chat.json").write_text(
                json.dumps({"chunks": [{"text": record(FINDINGS)}]}), encoding="utf-8"
            )
            (root / "reader-a/REV-9.response.json").write_text(
                json.dumps([{"candidates": [{"text": record(FINDINGS)}]}]), encoding="utf-8"
            )
            lines, errors = triage.scan([root], write=True, legacy=True)
            self.assertEqual(errors, [])
            self.assertTrue(any(x.startswith("no block yet") and "brief.md" in x for x in lines))
            self.assertFalse(any("chat.json" in x or "response.json" in x for x in lines))
            out = root / "reader-b/CHK-17.triage.md"
            self.assertTrue(
                out.read_text(encoding="utf-8").startswith("# Triage (REV-9.md x CHK-17.md) of REV-9")
            )
            self.assertTrue(any(x.startswith("waiting") and "REV-10" in x for x in lines))
            self.assertTrue(any(x.startswith("wrote") for x in lines))
            lines, _ = triage.scan([root], write=True, legacy=True)
            self.assertFalse(any(x.startswith("wrote") for x in lines))
            broken = copy.deepcopy(FINDINGS)
            broken["findings"][0]["severity"] = "urgent"
            (root / "reader-a/REV-11.md").write_text(record(broken), encoding="utf-8")
            _, errors = triage.scan([root], write=False, legacy=True)
            self.assertEqual(len(errors), 1)
            self.assertIn("REV-11.md", errors[0])

    def test_known_invalid_record_is_reported_not_failed(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            root = Path(d).resolve()  # the tool prints resolved paths
            broken = copy.deepcopy(FINDINGS)
            del broken["reader"]
            rec = root / "REV-12.md"
            rec.write_text(record(broken), encoding="utf-8")
            sha = hashlib.sha256(rec.read_bytes()).hexdigest()
            _, errors = triage.scan([root], write=False)
            self.assertEqual(len(errors), 1)
            self.assertIn("missing 'reader'", errors[0])
            lines, errors = triage.scan(
                [root], write=False, known={(rec.resolve(), sha): "verbatim record, not edited"},
            )
            self.assertEqual(errors, [])
            self.assertTrue(any(x.startswith(f"known invalid {rec} sha256 {sha}") for x in lines))
            # Any byte change restores the error and reports the unused allowlist entry
            rec.write_text(record(broken, prose="Changed.\n"), encoding="utf-8")
            lines, errors = triage.scan(
                [root], write=False, known={(rec.resolve(), sha): "verbatim record, not edited"},
            )
            self.assertEqual(len(errors), 1)
            self.assertIn(f"known entry not seen sha256 {sha} at {rec}", lines)

    def test_known_list_format_and_cli(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "recs").mkdir()
            broken = copy.deepcopy(FINDINGS)
            del broken["reader"]
            rec = root / "recs/REV-12.md"
            rec.write_text(record(broken), encoding="utf-8")
            sha = hashlib.sha256(rec.read_bytes()).hexdigest()
            good = root / "known.json"
            good.write_text(
                json.dumps({"records": [{"sha256": sha, "path": "recs/REV-12.md", "reason": "r"}]}),
                encoding="utf-8",
            )
            self.assertEqual(triage.load_known(good), {(Path("recs/REV-12.md").resolve(), sha): "r"})
            bad = root / "bad.json"
            for doc in (
                {},
                {"records": [{"sha256": "abc", "path": "p", "reason": "r"}]},
                {"records": [{"sha256": sha, "path": "p"}]},
            ):
                bad.write_text(json.dumps(doc), encoding="utf-8")
                with self.assertRaises(triage.FormatError):
                    triage.load_known(bad)

            run = [sys.executable, "-m", "review_ledger", "triage", "scan", str(root / "recs")]
            self.assertEqual(subprocess.run(run, capture_output=True, cwd=root).returncode, 1)
            self.assertEqual(
                subprocess.run(run + ["--known", str(good)], capture_output=True, cwd=root).returncode, 0
            )
            missing_known = run + ["--known", str(root / "none.json")]
            self.assertEqual(subprocess.run(missing_known, capture_output=True, cwd=root).returncode, 1)
            # The old default reviews/known-invalid.json is no longer read; a note says so
            (root / "reviews").mkdir(parents=True)
            (root / "reviews/known-invalid.json").write_text(
                good.read_text(encoding="utf-8"), encoding="utf-8"
            )
            res = subprocess.run(run, capture_output=True, cwd=root, text=True)
            self.assertEqual(res.returncode, 1, res.stdout)
            self.assertIn("not read automatically", res.stderr)
            # A list inside the reviewed tree (--root) is refused
            inside = run + ["--root", str(root), "--known", str(good)]
            res = subprocess.run(inside, capture_output=True, cwd=root, text=True)
            self.assertEqual(res.returncode, 1, res.stdout)
            self.assertIn("inside the reviewed repository", res.stderr)


class AnswerTests(unittest.TestCase):
    """Strict validation of expected review answers (Markdown and .json)."""

    def write(self, directory: str, text: str, name: str = "REV-009.md") -> Path:
        p = Path(directory) / name
        p.write_text(text, encoding="utf-8")
        return p

    def doc(self) -> dict:
        f = copy.deepcopy(FINDINGS)
        f["review_id"] = "REV-009"
        f["subject"]["commit"] = "b6860d4f9f5ff206b91f4efe80ec3b7aaebace5c"
        return f

    def test_good_answer_and_short_commit(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            p = self.write(d, record(self.doc()))
            doc, _ = triage.expect_answer(p, "REV-009", "b6860d4f9f5ff206b91f4efe80ec3b7aaebace5c")
            self.assertEqual(doc["review_id"], "REV-009")
            triage.expect_answer(p, "REV-009", "b6860d4")
            triage.expect_answer(p, "REV-009")

    def test_expect_answer_accepts_json_file(self) -> None:
        """Regression test: expect_answer accepts valid .json answer files and enforces id/commit."""
        with tempfile.TemporaryDirectory() as d:
            p = self.write(d, json.dumps(self.doc(), indent=2) + "\n", name="REV-009.json")
            doc, _ = triage.expect_answer(p, "REV-009", "b6860d4")
            self.assertEqual(doc["review_id"], "REV-009")
            with self.assertRaisesRegex(triage.FormatError, "expected 'REV-010'"):
                triage.expect_answer(p, "REV-010")
            with self.assertRaisesRegex(triage.FormatError, "subject commit"):
                triage.expect_answer(p, "REV-009", "301320e")

    def test_refusals(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            two = record(self.doc()) + "\n```json\n" + json.dumps(self.doc()) + "\n```\n"
            cases = {
                "two blocks": (two, "REV-009", None, "2 findings or checks blocks"),
                "text after": (record(self.doc()) + "\nOne more thing.\n", "REV-009", None, "text after"),
                "wrong id": (record(self.doc()), "REV-010", None, "expected 'REV-010'"),
                "wrong commit": (record(self.doc()), "REV-009", "301320e", "subject commit"),
                "no block": ("just prose\n", "REV-009", None, "no ```json block"),
            }
            for name, (text, rid, commit, msg) in cases.items():
                with self.subTest(name):
                    p = self.write(d, text)
                    with self.assertRaises(triage.FormatError) as cm:
                        triage.expect_answer(p, rid, commit)
                    self.assertIn(msg, str(cm.exception))


class AgRlTriageRegressionTests(unittest.TestCase):
    """Regression tests for outsider review findings AG-RL-05, 17, 18, and 22d."""

    def test_ag_rl_05_scan_errors_on_missing_dir_truncated_json_and_unclosed_fence(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            # (a) Nonexistent path and non-directory file path fail with exit 1
            missing = root / "does_not_exist"
            res_missing = subprocess.run(
                [sys.executable, "-m", "review_ledger", "triage", "scan", str(missing)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res_missing.returncode, 1)
            self.assertIn("not a directory", res_missing.stderr)

            plain_file = root / "plain.txt"
            plain_file.write_text("hi\n", encoding="utf-8")
            _, file_errs = triage.scan([plain_file], write=False)
            self.assertEqual(len(file_errs), 1)

            # (b) Truncated .json mentioning review schema fails unless pinned in known-invalid
            scan_dir = root / "records"
            scan_dir.mkdir()
            bad_json = scan_dir / "REV-BAD.json"
            bad_json.write_text(
                '{"schema": "review-findings/1", "review_id": "REV-BAD", TRUNCATED',
                encoding="utf-8",
            )
            _, errs_json = triage.scan([scan_dir], write=False)
            self.assertEqual(len(errs_json), 1)
            self.assertIn("REV-BAD.json", errs_json[0])
            sha_json = hashlib.sha256(bad_json.read_bytes()).hexdigest()
            lines_known, errs_known = triage.scan(
                [scan_dir], write=False, known={(bad_json.resolve(), sha_json): "truncated"},
            )
            self.assertEqual(errs_known, [])
            self.assertTrue(any("known invalid" in line for line in lines_known))
            bad_json.unlink()

            # (c) Unclosed fenced json block mentioning review schema fails scan and load
            unclosed = scan_dir / "REV-UNCLOSED.md"
            unclosed.write_text(
                'Notes:\n```json\n{"schema": "review-findings/1", "review_id": "REV-U"}\n',
                encoding="utf-8",
            )
            with self.assertRaisesRegex(triage.FormatError, "unclosed"):
                triage.load(unclosed)
            _, errs_unclosed = triage.scan([scan_dir], write=False)
            self.assertEqual(len(errs_unclosed), 1)
            self.assertIn("unclosed", errs_unclosed[0])

    def test_ag_rl_17_file_line_spaces_hex_commit_and_markdown_injection(self) -> None:
        # (a) Paths with spaces accepted; line 0, reversed range, Unicode digits rejected
        good_space = copy.deepcopy(FINDINGS)
        good_space["findings"][0]["file_line"] = "my dir/service.py:10"
        good_space["findings"][1]["file_line"] = "my dir/other file.py:10-20"
        good_space["findings"][2]["file_line"] = "my dir/no line.py"
        self.assertEqual(triage.validate(good_space), triage.FINDINGS_SCHEMA)

        bad_file_lines = (
            "src/a.py:0",
            "src/a.py:0-10",
            "src/a.py:50-10",
            "src/a.py:\u0661\u0662",
            " a.py:1",
            "a.py :1",
        )
        for bad_fl in bad_file_lines:
            with self.subTest(file_line=bad_fl):
                doc = copy.deepcopy(FINDINGS)
                doc["findings"][0]["file_line"] = bad_fl
                with self.assertRaises(triage.FormatError):
                    triage.validate(doc)

        # (b) expect_answer validates hexadecimal commit prefixes
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "REV-9.json"
            bad_commit_doc = copy.deepcopy(FINDINGS)
            bad_commit_doc["subject"]["commit"] = "zzzzzzz-not-hex"
            p.write_text(json.dumps(bad_commit_doc), encoding="utf-8")
            with self.assertRaisesRegex(triage.FormatError, "subject commit"):
                triage.expect_answer(p, "REV-9", commit="zzzzzzz")

        # (c) Whitespace-only subject.files and invalid IDs rejected; render_md prevents heading injection
        ws_files = copy.deepcopy(FINDINGS)
        ws_files["subject"]["files"] = ["   "]
        with self.assertRaises(triage.FormatError):
            triage.validate(ws_files)

        bad_rid = copy.deepcopy(FINDINGS)
        bad_rid["review_id"] = "REV-1\n## Injected Heading"
        with self.assertRaises(triage.FormatError):
            triage.validate(bad_rid)

        bad_chk_fid = copy.deepcopy(CHECKS)
        bad_chk_fid["checks"][0]["finding_id"] = "BAD\nID"
        with self.assertRaises(triage.FormatError):
            triage.validate(bad_chk_fid, legacy=True)

        # Even if render_md is called directly on a report dict containing newlines in reader/ids
        report = triage.triage(FINDINGS, "0" * 64, CHECKS, legacy=True)
        report["findings_reader"] = "model-a\n## Injected Heading"
        report["checks_reader"] = "model-b\n- spoofed list"
        report["unknown_check_ids"] = ["BAD\n## Another"]
        md = triage.render_md(report)
        for line in md.splitlines():
            self.assertFalse(line.startswith("## Injected"), f"injected heading line: {line!r}")
            self.assertFalse(line.startswith("## Another"), f"injected heading line: {line!r}")
            self.assertFalse(line.startswith("- spoofed"), f"injected list line: {line!r}")

    def test_ag_rl_18_scan_dedup_collision_and_broken_final_block(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            sub = root / "sub"
            sub.mkdir()
            (sub / "REV-9.json").write_text(json.dumps(FINDINGS), encoding="utf-8")

            # (a) Overlapping directories do not cause duplicate review_id error
            _, errs_overlap = triage.scan([root, sub], write=False)
            self.assertEqual(errs_overlap, [])

            # (b) Colliding .triage.md output names (CHK-1.json and CHK-1.md) report an error
            chk_a = copy.deepcopy(CHECKS)
            chk_a["review_id"] = "CHK-A"
            chk_b = copy.deepcopy(CHECKS)
            chk_b["review_id"] = "CHK-B"
            (sub / "CHK-1.json").write_text(json.dumps(chk_a), encoding="utf-8")
            (sub / "CHK-1.md").write_text(record(chk_b), encoding="utf-8")
            _, errs_collide = triage.scan([sub], write=True, legacy=True)
            self.assertEqual(len(errs_collide), 1)
            self.assertIn("collides with", errs_collide[0])

            # (c) Valid block 1 + broken JSON block 2 mentioning review schema fails load()
            broken_final = root / "REV-BROKEN-FINAL.md"
            broken_final.write_text(
                record(FINDINGS) + '\n```json\n{"schema": "review-findings/1", BROKEN}\n```\n',
                encoding="utf-8",
            )
            with self.assertRaisesRegex(triage.FormatError, "invalid JSON in final review block"):
                triage.load(broken_final)

    def test_ag_rl_22_case_insensitive_suffixes_and_negative_sample_size(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            f_path = root / "REV-9.JSON"
            c_path = root / "CHK-17.MD"
            f_path.write_text(json.dumps(FINDINGS), encoding="utf-8")
            c_path.write_text(record(CHECKS), encoding="utf-8")

            doc, _ = triage.load(f_path)
            self.assertEqual(doc["review_id"], "REV-9")
            doc2, _ = triage.expect_answer(f_path, "REV-9", "d069a6f")
            self.assertEqual(doc2["review_id"], "REV-9")
            lines, errs = triage.scan([root], write=False, legacy=True)
            self.assertEqual(errs, [])
            self.assertTrue(any("triage REV-9 x CHK-17:" in line for line in lines))

            empty_dir = root / "empty"
            empty_dir.mkdir()
            cmd = [
                sys.executable,
                "-m",
                "review_ledger",
                "triage",
                "scan",
                str(empty_dir),
                "--sample-size",
                "-1",
            ]
            res = subprocess.run(cmd, capture_output=True, text=True, check=False)
            self.assertEqual(res.returncode, 1)
            self.assertIn("sample_size", res.stderr)


def _schema_regex(pattern: str) -> re.Pattern[str]:
    """Compile an ECMA-262 JSON Schema regex pattern using Python's ASCII semantics."""
    py_pat = pattern.replace(r"\u0000", r"\x00").replace(r"\u001f", r"\x1f").replace(r"\u0020", r"\x20")
    if py_pat.startswith("^"):
        py_pat = r"\A" + py_pat[1:]
    if py_pat.endswith("$") and not py_pat.endswith(r"\$"):
        py_pat = py_pat[:-1] + r"\Z"
    return re.compile(py_pat, re.ASCII)


def _matches_json_type(value: object, expected: str) -> bool:
    if expected == "null":
        return value is None
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "string":
        return isinstance(value, str)
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected == "array":
        return isinstance(value, list)
    if expected == "object":
        return isinstance(value, dict)
    raise AssertionError(f"Unsupported schema type {expected!r}")


def _validate_against_schema(
    instance: object,
    schema: dict[str, object],
    defs: dict[str, dict[str, object]] | None = None,
) -> list[str]:
    """Validate *instance* against the Draft 2020-12 subset used by exported schemas."""
    if defs is None:
        raw_defs = schema.get("$defs")
        defs = raw_defs if isinstance(raw_defs, dict) else {}

    errors: list[str] = []
    if "$ref" in schema:
        ref = schema["$ref"]
        assert isinstance(ref, str) and ref.startswith("#/$defs/")
        target = defs[ref.removeprefix("#/$defs/")]
        return _validate_against_schema(instance, target, defs)

    if "const" in schema and instance != schema["const"]:
        errors.append(f"expected const {schema['const']!r}, got {instance!r}")
    if "enum" in schema:
        allowed = schema["enum"]
        assert isinstance(allowed, list)
        if instance not in allowed:
            errors.append(f"expected one of {allowed!r}, got {instance!r}")
    if "type" in schema:
        expected_types = schema["type"]
        type_list = [expected_types] if isinstance(expected_types, str) else list(expected_types)
        if not any(_matches_json_type(instance, t) for t in type_list):
            errors.append(f"expected type {expected_types!r}, got {type(instance).__name__}")
            return errors

    if isinstance(instance, str) and "pattern" in schema:
        pat = schema["pattern"]
        assert isinstance(pat, str)
        if not _schema_regex(pat).search(instance):
            errors.append(f"{instance!r} does not match pattern {pat!r}")

    if isinstance(instance, list):
        if "minItems" in schema and len(instance) < int(schema["minItems"]):  # type: ignore[arg-type]
            errors.append(f"expected at least {schema['minItems']} items")
        if "items" in schema and isinstance(schema["items"], dict):
            for idx, item in enumerate(instance):
                for err in _validate_against_schema(item, schema["items"], defs):
                    errors.append(f"[{idx}]: {err}")

    if isinstance(instance, dict):
        for req in schema.get("required", []):  # type: ignore[union-attr]
            if req not in instance:
                errors.append(f"missing required key {req!r}")
        for key, deps in schema.get("dependentRequired", {}).items():  # type: ignore[union-attr]
            if key in instance:
                for dep in deps:
                    if dep not in instance:
                        errors.append(f"key {key!r} requires {dep!r}")
        props = schema.get("properties", {})
        if isinstance(props, dict):
            for key, subschema in props.items():
                if key in instance and isinstance(subschema, dict):
                    for err in _validate_against_schema(instance[key], subschema, defs):
                        errors.append(f".{key}: {err}")
    return errors


class SchemaExportTests(unittest.TestCase):
    """JSON Schema Draft 2020-12 export and alignment with ``triage.validate()``."""

    def test_exported_schemas_declare_draft_2020_12(self) -> None:
        exported = triage.export_schemas()
        self.assertEqual(set(exported), {triage.FINDINGS_SCHEMA, triage.CHECKS_SCHEMA})
        for key, schema in exported.items():
            self.assertEqual(schema["$schema"], "https://json-schema.org/draft/2020-12/schema")
            self.assertEqual(schema["title"], key)
        self.assertEqual(triage.export_schemas("findings"), exported[triage.FINDINGS_SCHEMA])
        self.assertEqual(triage.export_schemas("checks"), exported[triage.CHECKS_SCHEMA])

    def test_valid_fixtures_pass_both_validate_and_schema(self) -> None:
        f_schema = triage.findings_json_schema()
        c_schema = triage.checks_json_schema()
        c_legacy_schema = triage.checks_json_schema(legacy=True)

        repo_root = Path(__file__).resolve().parents[1]
        ex_f, _ = triage.load(repo_root / "examples" / "records" / "REV-001.findings.md")
        ex_c, _ = triage.load(repo_root / "examples" / "records" / "CHK-001.checks.md")

        bound_checks = copy.deepcopy(CHECKS)
        bound_checks["findings_sha256"] = "a" * 64
        bound_checks["subject_commit"] = "d069a6f"

        minimal_findings = {
            "schema": "review-findings/1",
            "review_id": "REV-0",
            "reader": "reviewer-a",
            "subject": {"commit": "abc1234", "files": ["a b.py"]},
            "findings": [],
        }

        for doc in (FINDINGS, ex_f, minimal_findings):
            self.assertEqual(triage.validate(doc), triage.FINDINGS_SCHEMA)
            self.assertEqual(_validate_against_schema(doc, f_schema), [])

        for doc in (bound_checks, ex_c):
            self.assertEqual(triage.validate(doc), triage.CHECKS_SCHEMA)
            self.assertEqual(_validate_against_schema(doc, c_schema), [])

        self.assertEqual(triage.validate(CHECKS, legacy=True), triage.CHECKS_SCHEMA)
        self.assertEqual(_validate_against_schema(CHECKS, c_legacy_schema), [])

    def test_invalid_fixtures_fail_both_validate_and_schema(self) -> None:
        f_schema = triage.findings_json_schema()
        c_schema = triage.checks_json_schema()
        c_legacy_schema = triage.checks_json_schema(legacy=True)

        bound_checks = copy.deepcopy(CHECKS)
        bound_checks["findings_sha256"] = "a" * 64
        bound_checks["subject_commit"] = "d069a6f"

        bad_findings_cases: list[tuple[str, dict]] = []
        for label, mutator in (
            ("wrong_schema", lambda d: d.__setitem__("schema", "other/1")),
            ("bad_review_id", lambda d: d.__setitem__("review_id", "bad id")),
            ("trailing_newline_id", lambda d: d.__setitem__("review_id", "REV-9\n")),
            ("blank_reader", lambda d: d.__setitem__("reader", "   ")),
            ("empty_files", lambda d: d["subject"].__setitem__("files", [])),
            ("blank_file_entry", lambda d: d["subject"].__setitem__("files", ["  "])),
            ("missing_commit", lambda d: d["subject"].pop("commit")),
            ("bad_finding_id", lambda d: d["findings"][0].__setitem__("finding_id", "has space")),
            ("bad_file_line_zero", lambda d: d["findings"][0].__setitem__("file_line", "src/a.py:0")),
            ("bad_file_line_space", lambda d: d["findings"][0].__setitem__("file_line", " src/a.py")),
            ("bad_severity", lambda d: d["findings"][0].__setitem__("severity", "urgent")),
            ("blank_claim", lambda d: d["findings"][0].__setitem__("claim", " ")),
            ("bad_verdict", lambda d: d["findings"][0].__setitem__("verdict", "maybe")),
            ("bad_patch_type", lambda d: d["findings"][0].__setitem__("patch", 3)),
            ("missing_patch", lambda d: d["findings"][1].pop("patch")),
            ("bad_decision_relevant", lambda d: d["findings"][0].__setitem__("decision_relevant", "yes")),
            ("finding_not_object", lambda d: d["findings"].__setitem__(0, "bad")),
        ):
            doc = copy.deepcopy(FINDINGS)
            mutator(doc)
            bad_findings_cases.append((label, doc))

        for label, doc in bad_findings_cases:
            with self.subTest(case=label):
                with self.assertRaises(triage.FormatError):
                    triage.validate(doc)
                self.assertNotEqual(_validate_against_schema(doc, f_schema), [])

        bad_checks_cases: list[tuple[str, dict]] = []
        for label, mutator in (
            ("missing_sha256", lambda d: d.pop("findings_sha256")),
            ("bad_sha256", lambda d: d.__setitem__("findings_sha256", "z" * 64)),
            ("bad_commit_hex", lambda d: d.__setitem__("subject_commit", "short")),
            ("bad_checks_review", lambda d: d.__setitem__("checks_review", "bad id")),
            ("bad_check_verdict", lambda d: d["checks"][0].__setitem__("verdict", "skip")),
            ("blank_check_reason", lambda d: d["checks"][0].__setitem__("reason", "")),
            ("bad_check_file_line", lambda d: d["checks"][0].__setitem__("file_line", "a.py:0")),
            ("new_finding_bad_patch", lambda d: d["new_findings"][0].__setitem__("patch", 42)),
        ):
            doc = copy.deepcopy(bound_checks)
            mutator(doc)
            bad_checks_cases.append((label, doc))

        for label, doc in bad_checks_cases:
            with self.subTest(case=label):
                with self.assertRaises(triage.FormatError):
                    triage.validate(doc)
                self.assertNotEqual(_validate_against_schema(doc, c_schema), [])

        partial_legacy = copy.deepcopy(CHECKS)
        partial_legacy["subject_commit"] = "d069a6f"
        with self.assertRaises(triage.FormatError):
            triage.validate(partial_legacy, legacy=True)
        self.assertNotEqual(_validate_against_schema(partial_legacy, c_legacy_schema), [])


if __name__ == "__main__":
    unittest.main()
