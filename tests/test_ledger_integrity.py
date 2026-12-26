"""Regression tests for review provenance and recoverable answer publication."""

from __future__ import annotations

import copy
import hashlib
import json
import subprocess
import time
from pathlib import Path

import pytest

from review_ledger import brief, triage
from review_ledger.providers import base, gemini
from tests.test_brief import BRIEF, RESPONSE
from tests.test_triage import CHECKS, FINDINGS, record


def put(path: Path, text: str) -> Path:
    """Write a UTF-8 test fixture with LF line endings on every system and return its path."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    return path


def digest(path: Path) -> str:
    """Hash the exact on-disk fixture bytes."""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_checks_are_bound_to_record_bytes_and_revision(tmp_path: Path) -> None:
    findings = put(tmp_path / "REV-9.md", record(FINDINGS))
    checker = put(tmp_path / "CHK-17.md", record(CHECKS))
    _, errors = triage.scan([tmp_path], write=False)
    assert "findings_sha256" in errors[0]
    assert not triage.scan([tmp_path], write=False, legacy=True)[1]

    checks = dict(CHECKS, findings_sha256=digest(findings), subject_commit="d069a6f")
    put(checker, record(checks))
    assert not triage.scan([tmp_path], write=True)[1]
    rendered = (tmp_path / "CHK-17.triage.md").read_text()
    assert digest(checker) in rendered and digest(findings) in rendered

    put(checker, record(dict(checks, subject_commit="0" * 40)))
    _, errors = triage.scan([tmp_path], write=False, legacy=True)
    assert "revision" in errors[0]

    put(checker, record(checks))
    changed = copy.deepcopy(FINDINGS)
    changed["findings"][0]["claim"] = "Different claim with the same finding ID."
    put(findings, record(changed))
    _, errors = triage.scan([tmp_path], write=False, legacy=True)
    assert "does not match the findings record" in errors[0]


def test_duplicate_checker_ids_prevent_any_output(tmp_path: Path) -> None:
    findings = put(tmp_path / "REV-9.md", record(FINDINGS))
    check = dict(CHECKS, findings_sha256=digest(findings), subject_commit="d069a6f")
    put(tmp_path / "first.md", record(check))
    put(tmp_path / "second.json", json.dumps(check))
    _, errors = triage.scan([tmp_path], write=True)
    assert len(errors) == 1 and "also in" in errors[0]
    assert not list(tmp_path.glob("*.triage.md"))


def test_allowlist_uses_one_snapshot_and_exact_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    malformed = dict(FINDINGS, reader=None)
    original = put(tmp_path / "records" / "original.md", record(malformed))
    copied = put(original.with_name("copy.md"), record(malformed))
    allowed = {"path": str(original), "sha256": digest(original), "reason": "Historical fixture"}
    known_path = put(tmp_path / "known.json", json.dumps({"records": [allowed]}))
    known = triage.load_known(known_path)
    real_read = Path.read_bytes
    reads: list[Path] = []

    def read(path: Path) -> bytes:
        reads.append(path)
        return real_read(path)

    monkeypatch.setattr(Path, "read_bytes", read)
    lines, errors = triage.scan([original.parent], write=False, known=known)
    assert len(errors) == 1 and str(copied) in errors[0]
    assert any(f"known invalid {original}" in line for line in lines)
    assert reads.count(original) == reads.count(copied) == 1

    duplicate = dict(allowed, path=str(original.parent / ".." / "records" / "original.md"))
    put(known_path, json.dumps({"records": [allowed, duplicate]}))
    with pytest.raises(triage.FormatError, match="duplicate"):
        triage.load_known(known_path)


@pytest.mark.parametrize(
    ("body", "message"),
    [
        (record(FINDINGS) * 2, "exactly one"),
        (record(FINDINGS) + "\nFurther text.\n", "must be the last"),
        (record(dict(FINDINGS, review_id="Other")), "expected 'REV-9'"),
    ],
)
def test_generated_records_use_strict_loader(tmp_path: Path, body: str, message: str) -> None:
    put(tmp_path / "REV-9.md", body)
    assert not triage.scan([tmp_path], write=False)[1]
    _, errors = triage.scan([tmp_path], write=True, generated=True)
    assert len(errors) == 1 and message in errors[0]


def offline_queue(
    root: Path, monkeypatch: pytest.MonkeyPatch, replies: list[dict | Exception],
) -> tuple[Path, list[str]]:
    """Create a single brief and replace the provider transport with canned responses."""
    put(root / "data/a.txt", "first version\n")
    put(root / "reviews/queue/briefs/T1.md", BRIEF)
    sent: list[str] = []

    def call(method: str, url: str, key: str, body: dict | None = None, timeout: float = 600) -> dict:
        sent.append(url)
        result = replies.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(gemini, "call", call)
    return root / "reviews/queue", sent


def run(root: Path, **options: object) -> int:
    """Run the real queue with an offline test API key and no retry sleep."""
    policy = put(root.with_suffix(".policy.json"), '{"attachments":["data/a.txt"]}')
    return brief.run_queue(
        root=root, policy_path=policy, environ={"GEMINI_API_KEY": "test"}, sleep=lambda _: None, **options,
    )


def attempts(queue: Path) -> list[dict]:
    """Return all persisted answer-mode attempt records."""
    return [json.loads(p.read_text()) for p in (queue / "answers/.runs").rglob("attempt-*.json")]


def test_answer_directory_leaves_brief_due(tmp_path: Path) -> None:
    path = put(tmp_path / "briefs/T1.md", BRIEF)
    (tmp_path / "answers/T1.md").mkdir(parents=True)
    assert brief.due_briefs(tmp_path, None) == [path]


def test_missing_attempt_status_stops_resend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    queue, sent = offline_queue(tmp_path, monkeypatch, [RESPONSE])
    assert run(tmp_path) == 0
    [path] = (queue / "answers/.runs").rglob("attempt-*.json")
    put(path, "{}")
    assert run(tmp_path) == 2
    error = capsys.readouterr().err
    assert path.name in error and "status" in error
    assert len(sent) == 1


def test_attempt_history_survives_fallback_and_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    partial = {"candidates": [{"content": {"parts": [{"text": "Partial text"}]}}]}
    queue, _ = offline_queue(tmp_path, monkeypatch, [
        base.ApiError(503, "busy", partial=[partial]),
        base.ApiError(503, "busy"),
        base.ApiError(503, "busy"),
        RESPONSE,
    ])
    brief_path = queue / "briefs/T1.md"
    put(brief_path, BRIEF.replace("thinking: high", "thinking: high\nfallback:\n  - fallback-model"))
    assert run(tmp_path) == 0
    rows = attempts(queue)
    assert sorted(row["status"] for row in rows) == ["complete", "failed", "failed", "partial"]
    assert len({row["attempt_id"] for row in rows}) == 4
    assert all(row["brief_sha256"] == digest(brief_path) for row in rows)
    assert all(row["attachments"][0]["sha256"] == digest(tmp_path / "data/a.txt") for row in rows)
    assert all(len(row["settings_sha256"]) == 64 for row in rows)
    assert next(row for row in rows if row["status"] == "partial")["chunks"] == [partial]
    winner = next(row for row in rows if row["status"] == "complete")
    assert winner["model"] == "fallback-model"
    assert winner["attempt_id"] in (queue / "answers/T1.md").read_text()


def test_interrupted_render_recovers_from_saved_response(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    queue, sent = offline_queue(tmp_path, monkeypatch, [RESPONSE])
    write = brief._atomic_write_text

    def interrupted(path: Path, content: str) -> None:
        if path.name.startswith("attempt-") and path.suffix == ".md":
            raise OSError("simulated interruption during the staged render")
        write(path, content)

    with monkeypatch.context() as patch:
        patch.setattr(brief, "_atomic_write_text", interrupted)
        # The failed write is reported for this brief; the queue run itself carries on.
        assert run(tmp_path) == 2
    assert attempts(queue)[0]["chunks"] == [RESPONSE]
    assert not list((queue / "answers/.runs").rglob("manifest.json"))
    assert run(tmp_path) == 0
    assert len(sent) == 1
    [manifest_path] = list((queue / "answers/.runs").rglob("manifest.json"))
    manifest = json.loads(manifest_path.read_text())
    assert manifest["response_json_sha256"] == digest(queue / "answers/T1.response.json")
    assert manifest["markdown_sha256"] == digest(queue / "answers/T1.md")


def test_noncomplete_text_does_not_satisfy_queue(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    truncated = copy.deepcopy(RESPONSE)
    truncated["candidates"][0]["finishReason"] = "MAX_TOKENS"
    queue, sent = offline_queue(tmp_path, monkeypatch, [truncated, RESPONSE])
    assert run(tmp_path) == 1
    assert not (queue / "answers/T1.md").exists()
    assert [row["status"] for row in attempts(queue)] == ["truncated"]
    assert run(tmp_path) == 0
    assert len(sent) == 2


def crlf_clone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, replies: list[dict],
) -> tuple[Path, list[str]]:
    """Commit the offline queue with LF endings and clone it with ``core.autocrlf=true``."""
    source = tmp_path / "source"
    _, sent = offline_queue(source, monkeypatch, replies)

    def git(*args: str) -> None:
        subprocess.run(["git", *args], check=True, capture_output=True)

    git("-C", str(source), "init", "-q", "-b", "main")
    git("-C", str(source), "add", "-A")
    identity = ["-c", "user.name=Test", "-c", "user.email=test@example.invalid"]
    git("-C", str(source), *identity, "commit", "-qm", "one")
    clone = tmp_path / "clone"
    git("clone", "-q", "-c", "core.autocrlf=true", str(source), str(clone))
    # The checkout has CRLF endings while Git stores LF, as on Windows by default.
    assert b"\r\n" in (clone / "data/a.txt").read_bytes()
    assert b"\r\n" in (clone / "reviews/queue/briefs/T1.md").read_bytes()
    return clone, sent


def test_git_dedup_skips_unchanged_crlf_checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    clone, sent = crlf_clone(tmp_path, monkeypatch, [RESPONSE])
    assert run(clone, skip_same_as="HEAD") == 0
    assert not sent
    assert brief.same_as(clone, clone / "data/a.txt", "HEAD")


def test_git_dedup_sends_changed_crlf_checkout_with_sent_bytes_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    clone, sent = crlf_clone(tmp_path, monkeypatch, [RESPONSE])
    attachment = clone / "data/a.txt"
    attachment.write_bytes(b"second version\r\n")
    assert not brief.same_as(clone, attachment, "HEAD")
    assert run(clone, skip_same_as="HEAD") == 0
    assert len(sent) == 1
    answer = (clone / "reviews/queue/answers/T1.md").read_text()
    assert "workspace_dirty: true" in answer
    # The record keeps describing the CRLF bytes that were sent, not Git's LF blob.
    assert digest(attachment) in answer


def test_unchanged_crlf_checkout_is_not_reported_dirty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    clone, sent = crlf_clone(tmp_path, monkeypatch, [RESPONSE])
    assert run(clone) == 0
    assert len(sent) == 1
    assert "workspace_dirty: false" in (clone / "reviews/queue/answers/T1.md").read_text()


def test_git_dedup_uses_attachments_and_effective_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    queue, sent = offline_queue(tmp_path, monkeypatch, [RESPONSE] * 3)
    config = put(queue / "config.json", '{"system":"baseline system"}')

    def git(*args: str) -> None:
        subprocess.run(["git", "-C", str(tmp_path), *args], check=True, capture_output=True)

    git("init", "-q", "-b", "main")
    git("add", "-A")
    git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "baseline")
    assert run(tmp_path, skip_same_as="main") == 0
    assert not sent
    put(tmp_path / "data/a.txt", "changed attachment\n")
    assert run(tmp_path, skip_same_as="main") == 0
    assert len(sent) == 1
    assert "workspace_dirty: true" in (queue / "answers/T1.md").read_text()
    assert run(tmp_path, skip_same_as="main") == 0
    assert len(sent) == 1
    # A recorded answer is kept, so remove it to make the brief due for the next checks.
    (queue / "answers/T1.md").unlink()
    put(config, '{"system":"changed effective system"}')
    assert run(tmp_path, skip_same_as="main") == 0
    assert len(sent) == 2
    assert len({row["input_fingerprint"] for row in attempts(queue)}) == 2
    (queue / "answers/T1.md").unlink()
    put(queue / "briefs/T1.md", BRIEF + "\nChanged brief body.\n")
    assert run(tmp_path, skip_same_as="main") == 0
    assert len(sent) == 3


def test_answered_brief_is_kept_when_an_attachment_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    queue, sent = offline_queue(tmp_path, monkeypatch, [RESPONSE] * 2)
    assert run(tmp_path) == 0
    assert len(sent) == 1
    answer = (queue / "answers/T1.md").read_bytes()
    raw = (queue / "answers/T1.response.json").read_bytes()
    put(tmp_path / "data/a.txt", "fixed version\n")
    capsys.readouterr()
    assert run(tmp_path) == 0
    assert len(sent) == 1
    assert (queue / "answers/T1.md").read_bytes() == answer
    assert (queue / "answers/T1.response.json").read_bytes() == raw
    assert "T1: already answered" in capsys.readouterr().out


def test_answered_brief_is_kept_on_a_new_revision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    queue, sent = offline_queue(tmp_path, monkeypatch, [RESPONSE] * 3)

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(tmp_path), *args], check=True, capture_output=True, text=True,
        ).stdout.strip()

    def commit(message: str) -> str:
        git("add", "-A")
        git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", message)
        return git("rev-parse", "HEAD")

    git("init", "-q", "-b", "main")
    assert run(tmp_path, revision=commit("brief")) == 0
    assert len(sent) == 1
    answer = (queue / "answers/T1.md").read_bytes()
    assert run(tmp_path, revision=commit("record the answer")) == 0
    assert run(tmp_path) == 0
    assert len(sent) == 1
    assert (queue / "answers/T1.md").read_bytes() == answer


def test_busy_429_and_lock_obey_budget(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    queue, sent = offline_queue(tmp_path, monkeypatch, [base.ApiError(429, "limited")] * 3)
    assert run(tmp_path) == brief.BUSY
    assert len(sent) == 3
    assert len(attempts(queue)) == 3
    with brief._queue_lock(queue):
        start = time.monotonic()
        assert run(tmp_path, budget_minutes=0.001) == brief.BUSY
        assert time.monotonic() - start < 1
    assert len(sent) == 3


def test_response_reads_check_one_absolute_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    class Response:
        def read1(self, size: int) -> bytes:
            return b"chunk"

    ticks = iter([0.0, 0.1, 0.2, 0.7])
    monkeypatch.setattr(base.time, "monotonic", lambda: next(ticks))
    blocks = base.response_blocks(Response(), deadline=0.5, idle_timeout=5)
    assert next(blocks) == b"chunk"
    with pytest.raises(TimeoutError, match="deadline"):
        next(blocks)


def test_a_brief_with_the_commit_placeholder_is_not_sent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """The checker copies the commit, so a placeholder would waste two paid answers."""
    queue, sent = offline_queue(tmp_path, monkeypatch, [RESPONSE, RESPONSE])
    subject = '\n- `subject`: `{"commit": "%s", "files": ["data/a.txt"]}`\n'
    put(queue / "briefs/T1.md", BRIEF + subject % "<git-sha>")
    assert run(tmp_path) == 2
    assert not sent
    assert "git rev-parse HEAD" in capsys.readouterr().err

    put(queue / "briefs/T1.md", BRIEF + subject % "d069a6f")
    assert run(tmp_path) == 0
    assert len(sent) == 1

    # A question about the placeholder is an ordinary brief.
    put(queue / "briefs/T2.md", BRIEF + '\nIs `"<git-sha>"` replaced everywhere in our template?\n')
    assert run(tmp_path, only="T2") == 0
    assert len(sent) == 2


def test_run_says_where_the_answer_is_and_when_nothing_is_due(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    queue, sent = offline_queue(tmp_path, monkeypatch, [RESPONSE])
    assert run(tmp_path) == 0
    out = capsys.readouterr().out
    assert f"wrote {queue.resolve() / 'answers' / 'T1.md'}" in out
    assert "no brief is waiting" not in out

    assert run(tmp_path) == 0
    assert f"no brief is waiting for an answer in {queue.resolve() / 'briefs'}" in capsys.readouterr().out
    assert run(tmp_path, only="T2") == 0
    assert "(--only T2)" in capsys.readouterr().out
    assert len(sent) == 1


def test_attachment_errors_name_the_file_and_the_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "repo"
    _, sent = offline_queue(root, monkeypatch, [])
    assert brief.run_queue(root=root, environ={}) == 2
    error = capsys.readouterr().err
    assert "'data/a.txt'" in error and "--policy" in error

    put(tmp_path / "policy.json", '{"attachments":["data/a.txt"]}')
    monkeypatch.chdir(root)
    assert brief.run_queue(root=Path("."), policy_path=Path("../policy.json"), environ={}) == 2
    assert "absolute path" in capsys.readouterr().err
    assert not sent
