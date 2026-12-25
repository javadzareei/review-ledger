"""Tests for the unified review-ledger CLI and repository example files."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

from review_ledger import __version__, brief, cli, triage
from review_ledger.providers import gemini

REPO = Path(__file__).resolve().parents[1]


class CliTests(unittest.TestCase):
    """End-to-end tests for ``review-ledger`` CLI subcommands."""

    def run_cli(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-m", "review_ledger", *args],
            capture_output=True,
            text=True,
            check=False,
        )

    def test_version(self) -> None:
        res = self.run_cli("--version")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn(__version__, res.stdout)

    def test_triage_check_extract_triage_answer(self) -> None:
        examples_dir = REPO / "examples" / "records"
        f_example = examples_dir / "REV-001.findings.md"
        c_example = examples_dir / "CHK-001.checks.md"

        with tempfile.TemporaryDirectory() as d:
            bad = Path(d) / "bad.json"
            bad.write_text("[]", encoding="utf-8")

            res = self.run_cli("triage", "check", str(f_example), str(c_example))
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertIn("review-findings/1 REV-001 4 items", res.stdout)
            self.assertIn("review-checks/1 CHK-001 4 items", res.stdout)

            self.assertEqual(self.run_cli("triage", "check", str(f_example), str(bad)).returncode, 1)

            extracted = Path(d) / "REV-001.findings.json"
            self.assertEqual(
                self.run_cli("triage", "extract", str(f_example), "-o", str(extracted)).returncode, 0
            )
            self.assertEqual(json.loads(extracted.read_text(encoding="utf-8"))["review_id"], "REV-001")

            # answer accepts both .md and extracted .json
            res_md = self.run_cli(
                "triage", "answer", str(f_example), "--id", "REV-001", "--commit", "a1b2c3d"
            )
            self.assertEqual(res_md.returncode, 0)
            res_json = self.run_cli(
                "triage", "answer", str(extracted), "--id", "REV-001", "--commit", "a1b2c3d"
            )
            self.assertEqual(res_json.returncode, 0)
            self.assertEqual(self.run_cli("triage", "answer", str(extracted), "--id", "WRONG").returncode, 1)

            md_out, json_out = Path(d) / "t.md", Path(d) / "t.json"
            res = self.run_cli(
                "triage",
                "triage",
                str(f_example),
                str(c_example),
                "--md",
                str(md_out),
                "--json",
                str(json_out),
                "--escalate-severities",
                "critical,high",
                "--sample-size",
                "1",
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            md_text = md_out.read_text(encoding="utf-8")
            self.assertIn("# Triage of REV-001 checked by CHK-001", md_text)
            self.assertIn("## Escalated", md_text)
            self.assertEqual(json.loads(json_out.read_text(encoding="utf-8"))["counts"]["findings"], 4)
            # Reversed argument order fails
            self.assertEqual(self.run_cli("triage", "triage", str(c_example), str(f_example)).returncode, 1)

    def test_triage_schema_subcommand(self) -> None:
        all_res = self.run_cli("triage", "schema")
        self.assertEqual(all_res.returncode, 0, all_res.stderr)
        all_doc = json.loads(all_res.stdout)
        self.assertEqual(set(all_doc), set(triage.SCHEMAS))
        self.assertEqual(all_doc[triage.FINDINGS_SCHEMA]["$schema"], triage.JSON_SCHEMA_DRAFT)
        self.assertEqual(all_doc[triage.CHECKS_SCHEMA]["$schema"], triage.JSON_SCHEMA_DRAFT)

        f_res = self.run_cli("triage", "schema", "--schema", "findings")
        self.assertEqual(f_res.returncode, 0, f_res.stderr)
        f_doc = json.loads(f_res.stdout)
        self.assertEqual(f_doc["title"], triage.FINDINGS_SCHEMA)

        c_res = self.run_cli("triage", "schema", "--schema", "checks")
        self.assertEqual(c_res.returncode, 0, c_res.stderr)
        c_doc = json.loads(c_res.stdout)
        self.assertIn("findings_sha256", c_doc["required"])

        c_legacy_res = self.run_cli("triage", "schema", "--schema", "checks", "--legacy")
        self.assertEqual(c_legacy_res.returncode, 0, c_legacy_res.stderr)
        c_legacy_doc = json.loads(c_legacy_res.stdout)
        self.assertNotIn("findings_sha256", c_legacy_doc["required"])
        self.assertIn("dependentRequired", c_legacy_doc)

    def test_brief_cli_dispatch_in_process(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "reviews/queue/briefs").mkdir(parents=True)
            # Empty queue returns 0 cleanly
            clean_env = {k: v for k, v in os.environ.items() if k != "GITHUB_ACTIONS"}
            with mock.patch.dict("os.environ", clean_env, clear=True):
                self.assertEqual(cli.main(["brief", "run", "--root", str(root)]), 0)

            # Direct probe via cli.main
            listing = {
                "models": [
                    {"name": "models/gemini-2.5-flash", "supportedGenerationMethods": ["generateContent"]}
                ]
            }
            resp = {
                "candidates": [{"content": {"parts": [{"text": "OK 44"}]}, "finishReason": "STOP"}],
                "usageMetadata": {"totalTokenCount": 5},
                "modelVersion": "gemini-2.5-flash-001",
            }
            calls = iter([listing, resp, resp])
            real_run_direct_probe = brief.run_direct_probe

            def run_direct_probe_no_sleep(*args: object, **kwargs: object) -> int:
                kwargs.setdefault("sleep", lambda _s: None)
                return real_run_direct_probe(*args, **kwargs)  # type: ignore[arg-type]

            with (
                mock.patch.object(gemini, "call", side_effect=lambda *a, **kw: next(calls)),
                mock.patch.object(brief, "run_direct_probe", side_effect=run_direct_probe_no_sleep),
                mock.patch.dict("os.environ", {"GEMINI_API_KEY": "k-test"}),
            ):
                self.assertEqual(cli.main(["brief", "probe"]), 0)

    def test_examples_are_valid(self) -> None:
        """All bundled example briefs, config, answers, records, and known-invalid files are valid."""
        for brief_path in sorted((REPO / "examples" / "briefs").glob("*.md")):
            meta, _prompt = brief.parse_brief(brief_path.read_text(encoding="utf-8"))
            self.assertIn("id", meta)
            if meta.get("mode", "answer") == "answer":
                # Example briefs must not silently override REVIEW_LEDGER_MODEL.
                self.assertNotIn("model", meta, f"{brief_path.name} should not hardcode model:")
                resolved = brief.resolve_model(meta, environ={"REVIEW_LEDGER_MODEL": "gemini-2.5-flash"})
                self.assertEqual(resolved, "gemini-2.5-flash")
                # CHK-001 attaches the answer to REV-001, which exists only after the first run
                # (test_readme_first_run.py covers it).
                paths = [p for p in meta.get("attach", []) if p != "reviews/queue/answers/REV-001.md"]
                self.assertTrue(paths, f"{brief_path.name} should attach a source file")
                attached, records = brief.attachments(REPO, paths, 400_000)
                self.assertEqual(len(records), len(paths))
                if records:
                    self.assertTrue(attached)

        config = brief.load_config(REPO / "examples" / "config.json")
        self.assertEqual(config["provider"], "gemini")
        self.assertIsInstance(config["fallback"], list)

        grok_config = brief.load_config(REPO / "examples" / "config.grok.json")
        self.assertEqual(grok_config["provider"], "grok")
        self.assertIsInstance(grok_config["fallback"], list)

        known = triage.load_known(REPO / "examples" / "known-invalid.json")
        self.assertEqual(len(known), 1)

        lines, errors = triage.scan([REPO / "examples" / "records"], write=False)
        self.assertEqual(errors, [])
        self.assertTrue(any(line.startswith("triage REV-001 x CHK-001:") for line in lines))

        # Sample rendered answer and sample triage report match CLI behavior.
        sample_answer = REPO / "examples" / "answers" / "REV-001.md"
        doc, _sha = triage.expect_answer(sample_answer, "REV-001", "a1b2c3d")
        self.assertEqual(doc["schema"], triage.FINDINGS_SCHEMA)

        sample_triage = (REPO / "examples" / "answers" / "CHK-001.triage.md").read_text(encoding="utf-8")
        res = self.run_cli(
            "triage",
            "triage",
            str(REPO / "examples" / "records" / "REV-001.findings.md"),
            str(REPO / "examples" / "records" / "CHK-001.checks.md"),
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(res.stdout, sample_triage)

    def test_readme_offline_quickstart_commands(self) -> None:
        """Every offline quickstart command documented in README.md Part 1 succeeds."""
        readme = (REPO / "README.md").read_text(encoding="utf-8")
        marker = "### 1. Validate and triage the example records"
        self.assertIn(marker, readme)
        section = readme.split(marker, 1)[1].split("```bash", 1)[1].split("```", 1)[0]
        commands = [
            line.strip()
            for line in section.splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]
        self.assertGreaterEqual(len(commands), 4)
        for cmd in commands:
            parts = cmd.split()
            self.assertEqual(parts[0], "review-ledger")
            res = subprocess.run(
                [sys.executable, "-m", "review_ledger", *parts[1:]],
                cwd=REPO,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res.returncode, 0, f"{cmd} failed:\n{res.stderr}")

    def test_example_workflows_install_pinned_review_ledger(self) -> None:
        """Workflow templates install the approved immutable runner."""
        briefs_wf = (REPO / "examples" / "workflows" / "review-briefs.yml").read_text(encoding="utf-8")
        triage_wf = (REPO / "examples" / "workflows" / "review-triage.yml").read_text(encoding="utf-8")
        comment_wf = (REPO / "examples" / "workflows" / "review-comment.yml").read_text(encoding="utf-8")
        for name, text in (
            ("review-briefs.yml", briefs_wf),
            ("review-triage.yml", triage_wf),
            ("review-comment.yml", comment_wf),
        ):
            self.assertNotIn("git archive origin/main", text, f"{name} must not install user's origin/main")
            self.assertIn("pip install --no-deps", text, f"{name} should install review-ledger with pip")
            self.assertIn("$RUNNER_COMMIT", text)

    def test_ag_rl_20_example_workflows_valid_yaml_and_shell_behavior(self) -> None:
        """Workflow templates use scoped snapshot commands and valid Bash."""
        wf_dir = REPO / "examples" / "workflows"
        wf_files = sorted(wf_dir.glob("*.yml"))
        self.assertEqual(
            [p.name for p in wf_files], ["review-briefs.yml", "review-comment.yml", "review-triage.yml"]
        )

        loaded: dict[str, dict] = {}
        for wf_path in wf_files:
            doc = yaml.safe_load(wf_path.read_text(encoding="utf-8"))
            self.assertIsInstance(doc, dict, f"{wf_path.name} did not parse as a YAML mapping")
            self.assertIn("name", doc)
            self.assertTrue("on" in doc or True in doc, f"{wf_path.name} missing 'on:' trigger")
            self.assertIn("jobs", doc)
            self.assertIsInstance(doc["jobs"], dict)
            loaded[wf_path.name] = doc

        for workflow in loaded.values():
            for job in workflow["jobs"].values():
                for step in job["steps"]:
                    if "run" in step:
                        lint = subprocess.run(
                            ["bash", "-n"], input=step["run"], capture_output=True, text=True, check=False,
                        )
                        self.assertEqual(lint.returncode, 0, lint.stderr)

        triage_steps = loaded["review-triage.yml"]["jobs"]["triage"]["steps"]
        validate = next(s["run"] for s in triage_steps if s.get("name") == "Validate records")
        self.assertIn('--root . --revision "$GITHUB_SHA"', validate)
        self.assertIn('--write --output-dir "$RUNNER_TEMP/review-reports"', validate)
        briefs_steps = loaded["review-briefs.yml"]["jobs"]["answer"]["steps"]
        send = next(s["run"] for s in briefs_steps if s.get("name") == "Run the approved brief")
        self.assertIn('--policy "$policy" --only "$BRIEF_ID"', send)
        self.assertNotIn("git push", send)


if __name__ == "__main__":
    unittest.main()
