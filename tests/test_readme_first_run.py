"""Runs the README quickstart, steps 2 to 4, with canned answers in place of the Gemini API."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent

# Stands in for the `review-ledger` command: the real program, with only the HTTP call replaced.
RUNNER = r'''
import json, re, sys
from review_ledger import cli
from review_ledger.providers import gemini


def call(method, url, key, body=None, timeout=600):
    text = "\n".join(part["text"] for item in body["contents"] for part in item["parts"])
    model = re.search(r"/models/([^:]+):", url).group(1)
    commit = re.search(r'"commit": "([^"]+)"', text).group(1)
    review_id = re.search(r'`review_id`: `"([^"]+)"`', text).group(1)
    if "`checks_review`" in text:
        checked_id = re.search(r'`checks_review`: `"([^"]+)"`', text).group(1)
        finding_ids = sorted(set(re.findall(r'"finding_id": "([\w-]+-F\d)"', text)))
        header = rf"answers/{checked_id}\.md \[\w+\] \(sha256 (\w{{64}})"
        record = {
            "schema": "review-checks/1", "review_id": review_id, "checks_review": checked_id,
            "findings_sha256": re.search(header, text).group(1),
            "subject_commit": commit, "reader": model, "new_findings": [],
            "checks": [
                {"finding_id": fid, "verdict": verdict, "reason": "Canned reason"}
                for fid, verdict in zip(finding_ids, ("disagree", "agree", "agree"), strict=True)
            ],
        }
    else:
        subject = json.loads(re.search(r"`subject`: `(.+)`", text).group(1))
        record = {
            "schema": "review-findings/1", "review_id": review_id, "reader": model, "subject": subject,
            "findings": [
                {"finding_id": f"{review_id}-F{n}", "file_line": f"{subject['files'][0]}:{n}",
                 "severity": "low", "claim": f"Canned claim {n}", "verdict": "defect", "patch": None}
                for n in (1, 2, 3)
            ],
        }
    answer = "Canned answer.\n\n```json\n" + json.dumps(record, indent=2) + "\n```\n"
    return {
        "candidates": [{"content": {"parts": [{"text": answer}]}, "finishReason": "STOP"}],
        "modelVersion": model,
    }


gemini.call = call
gemini.call_stream = lambda url, key, body, **_: [call("POST", url, key, body)]
sys.exit(cli.main())
'''


def quickstart_commands(*steps: int) -> str:
    """Return the bash blocks of the given README quickstart steps as one script."""
    readme = (REPO / "README.md").read_text(encoding="utf-8")
    blocks: list[str] = []
    for step in steps:
        section = re.search(rf"^### {step}\. .*?(?=^### )", readme, re.MULTILINE | re.DOTALL)
        assert section is not None, f"README has no quickstart step {step}"
        found = re.findall(r"^```bash\n(.*?)^```$", section.group(0), re.MULTILINE | re.DOTALL)
        assert found, f"README quickstart step {step} has no commands"
        blocks.extend(found)
    return "\n".join(blocks)


def commit_all(folder: Path) -> None:
    identity = ["-c", "user.name=Example", "-c", "user.email=example@example.invalid"]
    for args in (["init", "-q"], ["add", "."], [*identity, "commit", "-q", "-m", "Example"]):
        subprocess.run(["git", *args], cwd=folder, check=True, capture_output=True)


def run_steps(tmp_path: Path, folder: Path, *steps: int) -> str:
    """Run the commands of the given steps in ``folder`` and return what they printed."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    runner = tmp_path / "runner.py"
    runner.write_text(RUNNER, encoding="utf-8")
    command = bin_dir / "review-ledger"
    command.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{runner}" "$@"\n', encoding="utf-8")
    python = bin_dir / "python"
    python.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n', encoding="utf-8")
    command.chmod(0o755)
    python.chmod(0o755)
    env = {k: v for k, v in os.environ.items() if k not in {"GITHUB_ACTIONS", "GEMINI_MODEL", "XAI_API_KEY"}}
    env |= {
        "PATH": f"{bin_dir}{os.pathsep}{env.get('PATH', '')}",
        "PYTHONPATH": str(REPO),
        "TMPDIR": str(tmp_path),
        "HOME": str(tmp_path),
        "GEMINI_API_KEY": "your-api-key",
    }
    result = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", quickstart_commands(*steps)],
        cwd=folder, env=env, capture_output=True, text=True, check=False, timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "REV-001: answered by gemini-3.8-flash" in result.stdout
    assert "CHK-001: answered by gemini-3.6-flash" in result.stdout, "the checker must be another model"
    report = (folder / "reviews/queue/answers/CHK-001.triage.md").read_text(encoding="utf-8")
    assert report in result.stdout
    assert "3 findings: 1 accepted" in report and "1 disputed" in report
    return report


needs_bash = pytest.mark.skipif(os.name == "nt" or shutil.which("bash") is None, reason="needs bash")


@needs_bash
def test_readme_steps_2_and_3_end_in_a_triage_report(tmp_path: Path) -> None:
    clone = tmp_path / "review-ledger"
    (clone / "review_ledger").mkdir(parents=True)
    shutil.copy(REPO / "review_ledger" / "triage.py", clone / "review_ledger")
    shutil.copytree(REPO / "examples", clone / "examples")
    commit_all(clone)

    run_steps(tmp_path, clone, 2, 3)


@needs_bash
def test_readme_step_4_reviews_files_of_another_project(tmp_path: Path) -> None:
    """The folder holds nothing from this repository, as after a plain ``pip install``."""
    project = tmp_path / "shop"
    (project / "src").mkdir(parents=True)
    for name in ("cart", "tax"):
        (project / "src" / f"{name}.py").write_text(f"def {name}():\n    return 1\n", encoding="utf-8")
    commit_all(project)

    report = run_steps(tmp_path, project, 4)

    assert "subject src/cart.py, src/tax.py at " in report
    assert (tmp_path / "cart-review.json").is_file()
