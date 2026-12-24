"""The live provider check reads the README's quickstart and the example briefs, which may change."""

import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from review_ledger import brief

from .test_readme_first_run import RUNNER

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts/live_provider_briefs.py"

pytestmark = pytest.mark.skipif(not SCRIPT.is_file(), reason="scripts/ is not in the source distribution")

IDENTITY = ["-c", "user.name=t", "-c", "user.email=t@example.com"]


def test_briefs_policies_and_models_come_from_the_quickstart(tmp_path):
    spec = importlib.util.spec_from_file_location("live_provider_briefs", SCRIPT)
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    root, out = tmp_path / "repo", tmp_path / "out"
    out.mkdir()
    shutil.copytree(REPO / "examples", root / "examples")
    shutil.copy(REPO / "README.md", root)
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", *IDENTITY, "commit", "-q", "--allow-empty", "-m", "t"], cwd=root, check=True)
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()

    queue = root / "reviews/queue/briefs"
    for week, file in enumerate(script.FILES):
        assert (REPO / file).is_file()
        assert script.write(out, week, root) == file
        meta, prompt = brief.parse_brief((queue / "REV-001.md").read_text(encoding="utf-8"))
        assert meta["attach"] == [file]
        assert head in prompt and "<git-sha>" not in prompt
        meta, _ = brief.parse_brief((queue / "CHK-001.md").read_text(encoding="utf-8"))
        assert meta["attach"] == ["reviews/queue/answers/REV-001.md", file]
        policy = json.loads((out / "policy-2.json").read_text())
        assert sorted(policy["attachments"]) == sorted(meta["attach"])
    models = (out / "models.txt").read_text().split()
    assert len(models) == len(set(models)) == 3 and models[2] == script.SPARE_MODEL


def run_check(tmp_path: Path, runner: str) -> tuple[subprocess.CompletedProcess[str], Path]:
    """Run the whole check in a copy of the repository and return its result and the step summary."""
    clone, bin_dir = tmp_path / "repo", tmp_path / "bin"
    bin_dir.mkdir()
    for directory in ("review_ledger", "examples", "scripts"):
        shutil.copytree(REPO / directory, clone / directory, ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copy(REPO / "README.md", clone)
    for args in (["init", "-q"], ["add", "."], [*IDENTITY, "commit", "-q", "-m", "t"]):
        subprocess.run(["git", *args], cwd=clone, check=True)
    (tmp_path / "runner.py").write_text(runner, encoding="utf-8")
    python = bin_dir / "python"  # Runs `python -m review_ledger` with only the HTTP call replaced.
    python.write_text(
        f"""#!/bin/sh
if [ "$1" = -m ]; then shift 2; set -- "{tmp_path / 'runner.py'}" "$@"; fi
exec "{sys.executable}" "$@"
""",
        encoding="utf-8",
    )
    python.chmod(0o755)
    summary = tmp_path / "summary.md"
    env = {k: v for k, v in os.environ.items() if k not in {"GEMINI_MODEL", "XAI_API_KEY"}} | {
        "GEMINI_API_KEY": "canned-key", "GITHUB_ACTIONS": "true", "GITHUB_STEP_SUMMARY": str(summary),
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}", "PYTHONPATH": str(clone),
        "TMPDIR": str(tmp_path),
    }

    result = subprocess.run(
        ["bash", "scripts/live_provider_check.sh"],
        cwd=clone, env=env, capture_output=True, text=True, check=False, timeout=60,
    )
    return result, summary


needs_bash = pytest.mark.skipif(os.name == "nt" or shutil.which("bash") is None, reason="needs bash")


@needs_bash
def test_the_check_runs_in_actions_with_canned_answers(tmp_path):
    result, summary = run_check(tmp_path, RUNNER)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "::warning::" not in result.stdout
    models = next(tmp_path.glob("live-provider-*/models.txt")).read_text().split()
    report = summary.read_text(encoding="utf-8")
    assert f"- REV-001: answered by `{models[0]}`" in report
    assert f"- CHK-001: answered by `{models[1]}`" in report
    assert "3 findings: 1 accepted" in report


@needs_bash
def test_a_cut_off_answer_fails_the_check_and_says_why(tmp_path):
    cut = RUNNER.replace('"finishReason": "STOP"', '"finishReason": "MAX_TOKENS"')
    assert cut != RUNNER

    result, _ = run_check(tmp_path, cut)

    assert result.returncode == 1, result.stdout + result.stderr
    annotation = next(line for line in result.stdout.splitlines() if line.startswith("::error::"))
    assert "REV-001 failed" in annotation and "truncated answer (finish reason MAX_TOKENS)" in annotation
    assert "raise `max_output_tokens`" in annotation


@needs_bash
def test_a_timeout_is_a_notice_that_says_so(tmp_path):
    first_line = '    text = "\\n".join('
    slow = RUNNER.replace(first_line, "    raise TimeoutError('timed out')\n" + first_line)
    assert slow != RUNNER

    result, _ = run_check(tmp_path, slow)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "::error::" not in result.stdout
    *busy, last = [line for line in result.stdout.splitlines() if line.startswith("::notice::")]
    models = next(tmp_path.glob("live-provider-*/models.txt")).read_text().split()
    assert [line.split()[0].removeprefix("::notice::") for line in busy] == models
    assert all("too slow" in line and "timed out" in line for line in busy)
    assert "No model answered REV-001" in last


@needs_bash
@pytest.mark.parametrize(("busy", "reviewer", "checker"), [(0, 1, 2), (1, 0, 2)])
def test_another_model_answers_when_one_is_busy(tmp_path, busy, reviewer, checker):
    readme = (REPO / "README.md").read_text(encoding="utf-8")
    before = ('export REVIEW_LEDGER_MODEL="', '--only CHK-001 .*--model "')[busy]
    name = re.search(before + r"(gemini-[\w.-]+)", readme).group(1)
    first_line = '    text = "\\n".join('
    fail = f"    if {name!r} in url:\n        raise TimeoutError\n"
    runner = RUNNER.replace(first_line, fail + first_line)
    assert runner != RUNNER

    result, summary = run_check(tmp_path, runner)

    assert result.returncode == 0, result.stdout + result.stderr
    models = next(tmp_path.glob("live-provider-*/models.txt")).read_text().split()
    report = summary.read_text(encoding="utf-8")
    assert f"- REV-001: answered by `{models[reviewer]}`" in report
    assert f"- CHK-001: answered by `{models[checker]}`" in report
