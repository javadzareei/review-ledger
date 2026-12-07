"""Regression tests for AG-RL-2 correctness and security findings."""

from __future__ import annotations

import subprocess

import pytest

from review_ledger import brief, triage
from review_ledger.providers import ApiError, BriefError, ProbeResult, gemini, grok
from tests.test_ledger_integrity import BRIEF, RESPONSE, offline_queue, put
from tests.test_review_security import SYNTHETIC_KEY, commit_snapshot, fixture_records

GROK_RESPONSE = {
    "id": "resp-grok-1",
    "model": "grok-4.7-001",
    "status": "completed",
    "output": [
        {
            "type": "message",
            "role": "assistant",
            "content": [{"type": "output_text", "text": "Grok offline answer."}],
        }
    ],
    "usage": {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
}


def test_ancestor_symlink_allowed_while_target_and_nested_symlinks_rejected(tmp_path, monkeypatch):
    """AG-RL-2 §1.1: OS/workspace ancestor symlinks pass; target and below-root symlinks fail."""
    real_dir = tmp_path / "real"
    real_dir.mkdir()
    sym_dir = tmp_path / "var"
    sym_dir.symlink_to(real_dir, target_is_directory=True)

    repo = real_dir / "repo"
    queue, sent = offline_queue(repo, monkeypatch, [RESPONSE, RESPONSE])
    put(queue / "briefs/T1.md", BRIEF.replace("code_execution: true", "code_execution: false"))
    policy = put(real_dir / "policy.json", '{"provider":"gemini","attachments":["data/a.txt"]}')
    env = {"GEMINI_API_KEY": SYNTHETIC_KEY}

    # Ancestor symlink (/var -> /private/var equivalent) must work for --root, --policy, --output-dir.
    out_via_sym = sym_dir / "out"
    rc = brief.run_queue(
        root=sym_dir / "repo",
        policy_path=sym_dir / "policy.json",
        output_dir=out_via_sym,
        environ=env,
    )
    assert rc == 0
    assert len(sent) == 1
    assert (out_via_sym / "T1.md").is_file()

    # Triage scan under an ancestor symlink also works.
    fixture_records(repo / "records")
    _, errors = triage.scan([sym_dir / "repo/records"], write=True, root=sym_dir / "repo")
    assert not errors
    assert (repo / "records/CHK-001.triage.md").is_file()

    # Policy inside the repository accessed via the ancestor symlink alias is still rejected.
    inside_policy = put(repo / "inside-policy.json", '{"provider":"gemini","attachments":["data/a.txt"]}')
    assert inside_policy.is_file()
    assert (
        brief.run_queue(
            root=real_dir / "repo",
            policy_path=sym_dir / "repo/inside-policy.json",
            output_dir=tmp_path / "out2",
            environ=env,
        )
        == 2
    )

    # Target symlinks on --policy, --root, and --output-dir are still rejected.
    policy_link = tmp_path / "policy-link.json"
    policy_link.symlink_to(policy)
    assert brief.run_queue(root=repo, policy_path=policy_link, output_dir=tmp_path / "out3", environ=env) == 2

    root_link = tmp_path / "repo-link"
    root_link.symlink_to(repo, target_is_directory=True)
    assert brief.run_queue(root=root_link, policy_path=policy, output_dir=tmp_path / "out4", environ=env) == 2

    out_target = tmp_path / "real-out"
    out_target.mkdir()
    out_link = tmp_path / "out-link"
    out_link.symlink_to(out_target, target_is_directory=True)
    assert brief.run_queue(root=repo, policy_path=policy, output_dir=out_link, environ=env) == 2

    # Symlink below approved root is still rejected even when root itself has an ancestor symlink.
    outside = put(tmp_path / "outside.md", "outside")
    (repo / "records/linked.md").symlink_to(outside)
    _, sym_errors = triage.scan([sym_dir / "repo/records"], write=False, root=sym_dir / "repo")
    assert any("symbolic link" in err for err in sym_errors)


def test_actions_skip_same_as_skips_brief_omitting_boolean_tools(tmp_path, monkeypatch):
    """AG-RL-2 §1.2: omitting boolean tool keys matches false in _model_settings and Actions."""
    root = tmp_path / "repo"
    queue, sent = offline_queue(root, monkeypatch, [RESPONSE])
    put(queue / "briefs/T1.md", BRIEF.replace("code_execution: true", "code_execution: false"))
    policy = put(tmp_path / "policy.json", '{"provider":"gemini","attachments":["data/a.txt"]}')
    sha = commit_snapshot(root)
    out = tmp_path / "out"

    rc = brief.run_queue(
        root=root,
        revision=sha,
        skip_same_as="HEAD",
        policy_path=policy,
        output_dir=out,
        environ={"GITHUB_ACTIONS": "true", "GEMINI_API_KEY": SYNTHETIC_KEY},
    )
    assert rc == 0
    assert sent == []

    # Direct check: omitted bool options and explicit False produce identical settings digests.
    provider = gemini.GeminiProvider()
    _, _, _, d_omitted = brief._model_settings({"model": "gemini-2.5-flash"}, provider, None, {}, {})
    _, _, _, d_explicit = brief._model_settings(
        {
            "model": "gemini-2.5-flash",
            "code_execution": False,
            "url_context": False,
            "search": False,
            "stream": False,
        },
        provider,
        None,
        {},
        {},
    )
    assert d_omitted == d_explicit


def test_policy_provider_skip_same_as_and_clean_workspace_provenance(tmp_path, monkeypatch):
    """AG-RL-2 §1.3: _baseline_fingerprint honors policy_provider for skip-same-as and dirty check."""
    root = tmp_path / "repo"
    queue = root / "reviews/queue"
    put(root / "data/a.txt", "clean committed content")
    put(
        queue / "briefs/T1.md",
        "---\nmodel: grok-4.7\ncode_execution: false\nattach:\n  - data/a.txt\n---\n\nCheck.\n",
    )
    policy = put(tmp_path / "policy.json", '{"provider":"grok","attachments":["data/a.txt"]}')
    commit_snapshot(root)

    calls: list[dict] = []

    def fake_grok_call(method, url, key, body, timeout):
        calls.append(body)
        return GROK_RESPONSE

    monkeypatch.setattr(grok, "call", fake_grok_call)
    env = {"XAI_API_KEY": SYNTHETIC_KEY}

    # First run without --skip-same-as should verify clean HEAD provenance instead of workspace_dirty.
    assert brief.run_queue(root=root, policy_path=policy, environ=env) == 0
    assert len(calls) == 1
    answer_text = (queue / "answers/T1.md").read_text(encoding="utf-8")
    assert 'input_source: "verified_git_revision"' in answer_text
    assert "workspace_dirty: false" in answer_text

    # Second run with --skip-same-as HEAD into a fresh output dir must skip without calling Grok.
    out2 = tmp_path / "out2"
    rc = brief.run_queue(root=root, skip_same_as="HEAD", policy_path=policy, output_dir=out2, environ=env)
    assert rc == 0
    assert len(calls) == 1


def test_triage_scan_with_root_ignores_cwd_known_invalid(tmp_path, monkeypatch):
    """AG-RL-2 §1.4: triage scan --root checks <root>/reviews/known-invalid.json, not cwd."""
    cwd_repo = tmp_path / "cwd_repo"
    put(cwd_repo / "reviews/known-invalid.json", '{"records":[]}')
    other_repo = tmp_path / "other_repo"
    fixture_records(other_repo / "records")

    monkeypatch.chdir(cwd_repo)
    rc = triage.main(["scan", str(other_repo / "records"), "--root", str(other_repo)])
    assert rc == 0


def test_triage_revision_scan_errors_on_missing_or_file_target(tmp_path):
    """AG-RL-2 §1.5: triage scan --revision errors when target path is missing or not a directory."""
    root = tmp_path / "repo"
    fixture_records(root / "records")
    sha = commit_snapshot(root)

    _, missing_errors = triage.scan([root / "does/not/exist"], write=False, root=root, revision=sha)
    assert missing_errors

    _, file_errors = triage.scan([root / "records/REV-001.md"], write=False, root=root, revision=sha)
    assert file_errors


def test_local_brief_run_succeeds_without_git_on_path(tmp_path, monkeypatch):
    """AG-RL-2 §1.6: local brief run succeeds when git is absent without --revision/--skip-same-as."""
    root = tmp_path / "repo"
    queue, sent = offline_queue(root, monkeypatch, [RESPONSE])
    policy = put(tmp_path / "policy.json", '{"provider":"gemini","attachments":["data/a.txt"]}')

    def missing_git(*args, **kwargs):
        raise FileNotFoundError("No such file or directory: 'git'")

    monkeypatch.setattr(subprocess, "run", missing_git)
    rc = brief.run_queue(root=root, policy_path=policy, environ={"GEMINI_API_KEY": SYNTHETIC_KEY})
    assert rc == 0
    assert len(sent) == 1
    assert "workspace_base_commit: null" in (queue / "answers/T1.md").read_text(encoding="utf-8")


def test_queued_probe_runs_when_answer_file_is_empty(tmp_path, monkeypatch):
    """AG-RL-2 §1.7: queued mode: probe brief with a 0-byte <ID>.md is treated as unanswered."""
    root = tmp_path / "repo"
    queue = root / "reviews/queue"
    put(queue / "briefs/P1.md", "---\nmode: probe\n---\n")
    empty_answer = put(queue / "answers/P1.md", "")
    assert empty_answer.stat().st_size == 0

    probe_calls: list[dict] = []

    def fake_probe(self, meta, api_key, *, log, deadline=None, sleep=None):
        probe_calls.append(meta)
        return ProbeResult(
            probed_at="2026-01-01T00:00:00Z",
            models_listed=["gemini-2.5-flash"],
            probes=[],
            markdown_body="Probe ok\n",
            table="ok",
        )

    monkeypatch.setattr(gemini.GeminiProvider, "probe", fake_probe)
    rc = brief.run_queue(root=root, environ={"GEMINI_API_KEY": SYNTHETIC_KEY})
    assert rc == 0
    assert len(probe_calls) == 1
    assert (queue / "answers/P1.md").stat().st_size > 0


@pytest.mark.parametrize(
    "front_matter_line",
    [
        'system: "Remember api_key: \\"1234567890abcdefghij12345\\""',
        "system: 'Use api_key: ''1234567890abcdefghij12345'''",
        'note: "Secret api_key: \\"1234567890abcdefghij12345\\""',
    ],
)
def test_front_matter_quoted_secrets_rejected_in_run_queue(tmp_path, monkeypatch, front_matter_line):
    """AG-RL-2 §2.1: YAML-escaped credentials in front-matter system:/note: are caught after parsing."""
    root = tmp_path / "repo"
    queue, sent = offline_queue(root, monkeypatch, [RESPONSE])
    put(
        queue / "briefs/T1.md",
        f"---\nmodel: gemini-2.5-flash\n{front_matter_line}\n---\n\nReview.\n",
    )
    rc = brief.run_queue(root=root, environ={"GEMINI_API_KEY": SYNTHETIC_KEY})
    assert rc == 2
    assert sent == []


def test_direct_run_answer_rejects_secret_in_meta_system(tmp_path, monkeypatch):
    """AG-RL-2 §2.1: direct run_answer() rejects credentials in meta['system']."""
    root = tmp_path / "repo"
    queue, sent = offline_queue(root, monkeypatch, [RESPONSE])
    brief_path = put(queue / "briefs/T1.md", "---\nmodel: gemini-2.5-flash\n---\n\nReview.\n")
    with pytest.raises(BriefError, match="potential credential"):
        brief.run_answer(
            brief_path,
            {"model": "gemini-2.5-flash", "system": f"Do not echo {SYNTHETIC_KEY}"},
            "Review.",
            root,
            SYNTHETIC_KEY,
            queue / "answers",
            {"runner": "local"},
            environ={"GEMINI_API_KEY": SYNTHETIC_KEY},
        )
    assert sent == []


def test_streamed_split_secret_in_gemini_thought_and_partial_redacted(tmp_path, monkeypatch):
    """AG-RL-2 §2.2: credentials split across Gemini thought chunks are redacted in saved records."""
    part_a = "AIzaSySplitPartOne01"
    part_b = "SplitPartTwo2345678"
    assert len(part_a + part_b) == 39

    stream_chunks = [
        {
            "candidates": [
                {"content": {"role": "model", "parts": [{"text": f"think {part_a}", "thought": True}]}}
            ]
        },
        {
            "candidates": [
                {"content": {"role": "model", "parts": [{"text": f"{part_b} end", "thought": True}]}}
            ]
        },
        {
            "modelVersion": "gemini-2.5-flash-001",
            "responseId": "r-thought",
            "candidates": [
                {
                    "finishReason": "STOP",
                    "content": {"role": "model", "parts": [{"text": "Visible answer OK"}]},
                }
            ],
        },
    ]

    root = tmp_path / "repo"
    queue = root / "reviews/queue"
    put(queue / "briefs/T1.md", "---\nmodel: gemini-2.5-flash\nstream: true\n---\n\nCheck.\n")
    monkeypatch.setattr(gemini, "call_stream", lambda *a, **kw: stream_chunks)
    assert brief.run_queue(root=root, environ={"GEMINI_API_KEY": SYNTHETIC_KEY}) == 0

    files = [f.read_text(encoding="utf-8") for f in (queue / "answers").rglob("*") if f.is_file()]
    assert files
    for content in files:
        assert part_a not in content
        assert part_b not in content

    # Also test split secret in partial error chunks (ApiError).
    root2 = tmp_path / "repo2"
    queue2 = root2 / "reviews/queue"
    put(queue2 / "briefs/T2.md", "---\nmodel: gemini-2.5-flash\nstream: true\n---\n\nCheck.\n")

    def fail_stream(*a, **kw):
        raise ApiError(400, "stream aborted", partial=stream_chunks[:2])

    monkeypatch.setattr(gemini, "call_stream", fail_stream)
    assert brief.run_queue(root=root2, environ={"GEMINI_API_KEY": SYNTHETIC_KEY}) == 1
    files2 = [f.read_text(encoding="utf-8") for f in (queue2 / "answers").rglob("*") if f.is_file()]
    assert files2
    for content in files2:
        assert part_a not in content
        assert part_b not in content


def test_streamed_split_secret_in_grok_refusal_redacted(tmp_path, monkeypatch):
    """AG-RL-2 §2.2: credentials split across Grok refusal delta chunks are redacted."""
    part_a = "xai-SplitRefusalPartOne"
    part_b = "RefusalPartTwo123456"

    refusal_chunks = [
        {
            "type": "response.created",
            "response": {"id": "r-ref", "model": "grok-4.7-001", "status": "in_progress"},
        },
        {"type": "response.refusal.delta", "delta": f"Refused {part_a}"},
        {"type": "response.refusal.delta", "delta": f"{part_b} here"},
        {
            "type": "response.completed",
            "response": {"id": "r-ref", "model": "grok-4.7-001", "status": "completed"},
        },
    ]

    root = tmp_path / "repo"
    queue = root / "reviews/queue"
    put(queue / "briefs/G1.md", "---\nprovider: grok\nmodel: grok-4.7\nstream: true\n---\n\nCheck.\n")
    monkeypatch.setattr(grok, "call_stream", lambda *a, **kw: refusal_chunks)
    assert brief.run_queue(root=root, environ={"XAI_API_KEY": SYNTHETIC_KEY}) == 1

    files = [f.read_text(encoding="utf-8") for f in (queue / "answers").rglob("*") if f.is_file()]
    assert files
    for content in files:
        assert part_a not in content
        assert part_b not in content


def test_run_probe_redacts_other_provider_key_from_passed_environ(tmp_path, monkeypatch, capsys):
    """AG-RL-2 §2.3: run_probe forwards custom environ into SecretFilter."""
    root = tmp_path / "repo"
    queue = root / "reviews/queue"
    put(queue / "briefs/P1.md", "---\nmode: probe\n---\n")

    other_key = "custom-other-provider-secret-98765"
    monkeypatch.delenv("XAI_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)

    def fake_probe(self, meta, api_key, *, log, deadline=None, sleep=None):
        return ProbeResult(
            probed_at="2026-01-01T00:00:00Z",
            models_listed=["gemini-2.5-flash"],
            probes=[{"model": "gemini-2.5-flash", "note": f"echo {other_key}"}],
            markdown_body=f"Probe echoed {other_key}\n",
            table=f"Table echoed {other_key}",
        )

    monkeypatch.setattr(gemini.GeminiProvider, "probe", fake_probe)
    rc = brief.run_queue(
        root=root,
        environ={"GEMINI_API_KEY": SYNTHETIC_KEY, "XAI_API_KEY": other_key},
    )
    assert rc == 0
    captured = capsys.readouterr()
    assert other_key not in captured.out
    assert other_key not in captured.err
    assert other_key not in (queue / "answers/P1.md").read_text(encoding="utf-8")
    assert other_key not in (queue / "answers/P1.response.json").read_text(encoding="utf-8")
