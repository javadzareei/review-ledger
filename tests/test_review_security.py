"""Offline checks for review input, output and workflow trust boundaries."""

import json
import subprocess
from pathlib import Path

import pytest
import yaml

from review_ledger import brief, triage
from review_ledger.providers import ApiError, gemini
from tests.test_ledger_integrity import BRIEF, RESPONSE, offline_queue, put

REPO = Path(__file__).resolve().parents[1]
SYNTHETIC_KEY = "fixture-key-for-redaction"
ACTION_ENV = {"GITHUB_ACTIONS": "true", "GEMINI_API_KEY": SYNTHETIC_KEY}


def commit_snapshot(root: Path) -> str:
    """Create a synthetic Git commit and return its full revision."""
    def git(*args: str) -> str:
        return subprocess.check_output(["git", "-C", str(root), *args], text=True).strip()

    git("init", "-q")
    git("add", "-A")
    git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "Snapshot")
    return git("rev-parse", "HEAD")


def test_queue_rejects_symlinked_output_before_provider_call(tmp_path, monkeypatch):
    queue, sent = offline_queue(tmp_path / "repo", monkeypatch, [RESPONSE])
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (queue / "answers").symlink_to(elsewhere, target_is_directory=True)
    assert brief.run_queue(root=tmp_path / "repo", environ={"GEMINI_API_KEY": SYNTHETIC_KEY}) == 2
    assert not sent and not list(elsewhere.iterdir())


def test_queue_rejects_outside_queue_root(tmp_path, monkeypatch):
    outside = tmp_path / "outside"
    queue, sent = offline_queue(outside, monkeypatch, [RESPONSE])
    root = tmp_path / "repo"
    put(root / "data/a.txt", "approved root fixture")
    env = {"GEMINI_API_KEY": SYNTHETIC_KEY}
    assert brief.run_queue(root=root, queue_rel=str(queue), environ=env) == 2
    assert not sent


def test_attachment_requires_external_approval(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    _, sent = offline_queue(root, monkeypatch, [RESPONSE])
    env = {"GEMINI_API_KEY": SYNTHETIC_KEY}
    assert brief.run_queue(root=root, environ=env) == 2
    policy = put(root / "policy.json", '{"attachments":["data/a.txt"]}')
    assert brief.run_queue(root=root, policy_path=policy, environ=env) == 2
    assert not sent


def test_revision_reads_committed_brief_and_attachment_with_tools_off(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    queue, _ = offline_queue(root, monkeypatch, [])
    policy = put(tmp_path / "policy.json", '{"provider":"gemini","attachments":["data/a.txt"]}')
    put(queue / "briefs/T1.md", BRIEF.replace("code_execution: true", "code_execution: false"))
    sha = commit_snapshot(root)
    put(queue / "briefs/T1.md", BRIEF + "\nUncommitted prompt.")
    put(root / "data/a.txt", "Uncommitted attachment.")
    requests = []

    def call(method, url, key, body, timeout):
        requests.append(body)
        return RESPONSE

    monkeypatch.setattr(gemini, "call", call)
    output = tmp_path / "generated"
    assert brief.run_queue(
        root=root, policy_path=policy, revision=sha, output_dir=output, environ=ACTION_ENV,
    ) == 0
    [body] = requests
    content = body["contents"][0]["parts"][0]["text"]
    assert "first version" in content and "Uncommitted" not in content
    assert "tools" not in body
    assert sha in (output / "T1.md").read_text()
    assert not (queue / "answers").exists()


@pytest.mark.parametrize("setting", ["search: true", "provider: grok"])
def test_unattended_brief_cannot_override_tool_or_provider_policy(tmp_path, monkeypatch, setting):
    root = tmp_path / "repo"
    queue, sent = offline_queue(root, monkeypatch, [RESPONSE])
    put(queue / "briefs/T1.md", BRIEF.replace("thinking: high", f"thinking: high\n{setting}"))
    policy = put(tmp_path / "policy.json", '{"provider":"gemini","attachments":["data/a.txt"]}')
    revision = commit_snapshot(root)
    assert brief.run_queue(root=root, policy_path=policy, revision=revision, environ=ACTION_ENV) == 2
    assert not sent


def test_attachment_credential_rejected_before_send(tmp_path, monkeypatch, capsys):
    root = tmp_path / "repo"
    _, sent = offline_queue(root, monkeypatch, [RESPONSE])
    policy = put(tmp_path / "policy.json", '{"attachments":["data/a.txt"]}')
    put(root / "data/a.txt", f"credential = {SYNTHETIC_KEY}")
    result = brief.run_queue(root=root, policy_path=policy, environ={"GEMINI_API_KEY": SYNTHETIC_KEY})
    assert result == 2 and not sent
    err = capsys.readouterr().err
    assert "potential credential" in err and SYNTHETIC_KEY not in err


@pytest.mark.parametrize("failed", [False, True])
def test_provider_echo_redacted_in_attempts_projections_and_logs(tmp_path, monkeypatch, capsys, failed):
    root = tmp_path / "repo"
    echoed = json.loads(json.dumps(RESPONSE))
    echoed["candidates"][0]["content"]["parts"] = [{"text": f"Provider echoed {SYNTHETIC_KEY}"}]
    reply = ApiError(401, f"Error echo {SYNTHETIC_KEY}", partial=[echoed]) if failed else echoed
    queue, sent = offline_queue(root, monkeypatch, [reply])
    policy = put(tmp_path / "policy.json", '{"attachments":["data/a.txt"]}')
    env = {"GEMINI_API_KEY": SYNTHETIC_KEY}
    assert brief.run_queue(root=root, policy_path=policy, environ=env) == int(failed)
    assert len(sent) == 1
    records = [f.read_text() for f in (queue / "answers").rglob("*") if f.is_file()]
    assert records and all(SYNTHETIC_KEY not in record for record in records)
    assert any("REDACTED" in record or "credential detected" in record for record in records)
    assert all(SYNTHETIC_KEY not in stream for stream in capsys.readouterr())


def fixture_records(directory: Path) -> tuple[Path, Path]:
    """Copy valid offline records with filenames equal to their review IDs."""
    findings = REPO / "examples/records/REV-001.findings.md"
    checks = REPO / "examples/records/CHK-001.checks.md"
    return (
        put(directory / "REV-001.md", findings.read_text()),
        put(directory / "CHK-001.md", checks.read_text()),
    )


def test_scan_rejects_symlinked_input_and_output(tmp_path):
    records = tmp_path / "records"
    outside = put(tmp_path / "outside.txt", "leave unchanged")
    fixture_records(records)
    output = records / "CHK-001.triage.md"
    output.symlink_to(outside)
    _, errors = triage.scan([records], write=True)
    assert any("symbolic link" in error for error in errors)
    output.unlink()
    (records / "linked.md").symlink_to(outside)
    _, errors = triage.scan([records], write=True)
    assert any("symbolic link" in error for error in errors)
    assert not output.exists() and outside.read_text() == "leave unchanged"


def test_revision_scan_reads_snapshots_and_only_exports_validated_reports(tmp_path):
    root = tmp_path / "repo"
    directory = root / "records"
    findings, _ = fixture_records(directory)
    sha = commit_snapshot(root)
    findings.write_text("worktree content", encoding="utf-8")
    output = tmp_path / "staged"
    _, errors = triage.scan(
        [directory], write=True, root=root, revision=sha, generated=True, output_dir=output,
    )
    assert not errors
    assert [p.name for p in output.iterdir()] == ["CHK-001.triage.md"]
    assert not (directory / "CHK-001.triage.md").exists()
    _, errors = triage.scan([directory], write=False, root=root, revision=sha, generated=True)
    assert not errors
    with pytest.raises(triage.FormatError, match="separate approved output"):
        triage.scan([directory], write=True, root=root, revision=sha)


def _assert_workflow_read_only_and_pinned(workflow: dict) -> None:
    assert workflow["permissions"] == {"contents": "read"}
    for job in workflow["jobs"].values():
        for step in job["steps"]:
            if "uses" in step:
                revision = step["uses"].split("@")[1]
                assert len(revision) == 40 and int(revision, 16)


def test_workflow_templates_are_pinned_and_read_only():
    brief_path = REPO / "examples/workflows/review-briefs.yml"
    triage_path = REPO / "examples/workflows/review-triage.yml"
    brief_template = yaml.load(brief_path.read_text(), Loader=yaml.BaseLoader)
    triage_template = yaml.load(triage_path.read_text(), Loader=yaml.BaseLoader)
    assert set(brief_template["on"]) == set(triage_template["on"]) == {"workflow_dispatch"}
    job = brief_template["jobs"]["answer"]
    assert job["environment"] == "review-provider"
    assert "github.ref_protected" in job["if"] and "default_branch" in job["if"]
    assert "${{ secrets." not in triage_path.read_text()
    for workflow in (brief_template, triage_template):
        _assert_workflow_read_only_and_pinned(workflow)


def test_ci_workflow_distribution_gate_is_pinned_and_read_only():
    if not (REPO / ".github").is_dir():
        pytest.skip(".github directory is not included in the unpacked source distribution")
    ci_path = REPO / ".github/workflows/ci.yml"
    ci = yaml.load(ci_path.read_text(), Loader=yaml.BaseLoader)
    assert "distributions" in ci["jobs"]
    assert "dist/*.whl dist/*.tar.gz" in ci_path.read_text()
    _assert_workflow_read_only_and_pinned(ci)
