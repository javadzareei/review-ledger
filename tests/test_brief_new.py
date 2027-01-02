"""Tests for ``review-ledger brief new``, which writes briefs and a policy from file names."""

from __future__ import annotations

import json
import os
import shlex
import subprocess
from pathlib import Path

import pytest

from review_ledger import brief, brief_new, cli
from review_ledger._security import attachment_policy
from review_ledger.providers import PROVIDERS

REPO = Path(__file__).resolve().parents[1]
FAKE_GITHUB_TOKEN = "ghp_" + "a1B2" * 9


@pytest.fixture(autouse=True)
def _plain_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("GITHUB_ACTIONS", *(cls.api_key_env for cls in PROVIDERS.values())):
        monkeypatch.delenv(name, raising=False)


def git(root: Path, *args: str) -> str:
    identity = ("-c", "user.name=Example", "-c", "user.email=example@example.invalid")
    done = subprocess.run(["git", *identity, *args], cwd=root, check=True, capture_output=True, text=True)
    return done.stdout.strip()


@pytest.fixture
def shop(tmp_path: Path) -> Path:
    """A small Git repository that has nothing to do with this one."""
    root = tmp_path / "shop"
    (root / "src").mkdir(parents=True)
    (root / "src" / "cart.py").write_text("def total():\n    return 1\n", encoding="utf-8")
    (root / "src" / "tax.py").write_text("RATE = 0.2\n", encoding="utf-8")
    git(root, "init", "-q")
    git(root, "add", ".")
    git(root, "commit", "-q", "-m", "Start")
    return root


def new(root: Path, *args: str) -> int:
    return cli.main(["brief", "new", "--root", str(root), *args])


def read(root: Path, brief_id: str) -> tuple[dict[str, object], str]:
    return brief.parse_brief((root / f"reviews/queue/briefs/{brief_id}.md").read_text(encoding="utf-8"))


def written(root: Path) -> list[str]:
    return sorted(p.name for p in (root / "reviews").rglob("*") if p.is_file())


def test_the_pair_and_the_policy_name_the_files_and_the_commit(
    shop: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    policy = tmp_path / "policy.json"
    assert new(shop, "src/cart.py", "./src/tax.py", "src/cart.py", "--policy", str(policy)) == 0

    files = ["src/cart.py", "src/tax.py"]
    meta, prompt = read(shop, "REV-001")
    assert (meta["id"], meta["provider"], meta["attach"]) == ("REV-001", "gemini", files)
    subject = {"commit": git(shop, "rev-parse", "HEAD"), "files": files}
    assert f"`{json.dumps(subject)}`" in prompt
    assert prompt.startswith("Review `src/cart.py` and `src/tax.py` for defects, ")
    meta, prompt = read(shop, "CHK-001")
    assert (meta["id"], meta["attach"]) == ("CHK-001", ["reviews/queue/answers/REV-001.md", *files])
    assert "attach_max_chars" not in meta
    assert attachment_policy(policy, shop) == ("gemini", frozenset(meta["attach"]))

    out = capsys.readouterr().out
    assert f"wrote {policy} (approves src/cart.py, src/tax.py and the answer to REV-001)" in out
    assert "GEMINI_API_KEY" in out and "--only REV-001" in out and "--only CHK-001" in out


def test_the_text_is_the_text_of_the_example_briefs() -> None:
    plan = brief_new.ReviewPlan(
        files=("review_ledger/triage.py",), commit="<git-sha>",
        focus="edge cases in Markdown fence parsing and triage escalation",
    )
    for text, name in (
        (plan.findings_brief("REV-001"), "REV-001.md"),
        (plan.checks_brief("CHK-001", "REV-001"), "CHK-001.md"),
    ):
        example = (REPO / "examples" / "briefs" / name).read_text(encoding="utf-8")
        assert brief.parse_brief(text) == brief.parse_brief(example), name


def test_every_provider_accepts_the_settings_of_the_briefs(shop: Path) -> None:
    for number, (name, provider) in enumerate(PROVIDERS.items(), 1):
        assert new(shop, "src/cart.py", "--provider", name) == 0
        for kind in ("REV", "CHK"):
            meta, _ = read(shop, f"{kind}-{number:03d}")
            assert meta["provider"] == name
            provider().validate_request("some-model", meta)


def test_the_provider_and_the_size_limit_come_from_the_queue_configuration(
    shop: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    queue = shop / "reviews" / "queue"
    queue.mkdir(parents=True)
    (queue / "config.json").write_text('{"provider": "grok", "attach_max_chars": 30}', encoding="utf-8")

    assert new(shop, "src/cart.py") == 0
    meta, _ = read(shop, "REV-001")
    assert meta["provider"] == "grok" and "attach_max_chars" not in meta
    # Only the brief that also attaches the first answer gets more room.
    assert read(shop, "CHK-001")[0]["attach_max_chars"] == 30 + brief_new.ANSWER_ROOM
    assert '"provider": "grok"' in capsys.readouterr().out

    assert new(shop, "src/cart.py", "src/tax.py") == 2
    assert "attachments exceed attach_max_chars=30" in capsys.readouterr().err


def test_without_policy_it_is_printed_and_not_written(shop: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert new(shop, "src/cart.py") == 0
    out = capsys.readouterr().out
    printed = json.loads(out[out.index("{") : out.index("}") + 1])
    assert printed["provider"] == "gemini"
    assert printed["attachments"] == ["src/cart.py", "reviews/queue/answers/REV-001.md"]
    assert "--policy <policy file>" in out
    assert written(shop) == ["CHK-001.md", "REV-001.md"]


def test_the_next_review_never_takes_a_used_number(shop: Path) -> None:
    queue = shop / "reviews" / "queue"
    (queue / "briefs").mkdir(parents=True)
    (queue / "answers" / ".runs" / "rev-011").mkdir(parents=True)
    (queue / "briefs" / "REV-002.md").write_text("mine", encoding="utf-8")
    (queue / "answers" / "CHK-009.failed.json").write_text("{}", encoding="utf-8")
    (queue / "briefs" / "REV-20261222121314.md").write_text("a date, not a number", encoding="utf-8")

    assert new(shop, "src/cart.py") == 0
    assert new(shop, "src/tax.py") == 0

    assert (queue / "briefs" / "REV-002.md").read_text(encoding="utf-8") == "mine"
    assert read(shop, "REV-012")[0]["attach"] == ["src/cart.py"]
    assert read(shop, "CHK-013")[0]["attach"] == ["reviews/queue/answers/REV-013.md", "src/tax.py"]


def test_a_number_that_is_taken_meanwhile_is_skipped(shop: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    briefs = shop / "reviews" / "queue" / "briefs"
    briefs.mkdir(parents=True)
    (briefs / "CHK-001.md").write_text("theirs", encoding="utf-8")
    monkeypatch.setattr(brief_new, "_next_number", lambda queue: 1)

    assert new(shop, "src/cart.py") == 0

    assert written(shop) == ["CHK-001.md", "CHK-002.md", "REV-002.md"]
    assert (briefs / "CHK-001.md").read_text(encoding="utf-8") == "theirs"


def test_files_that_differ_from_the_commit_are_refused(
    shop: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    (shop / "src" / "cart.py").write_text("changed\n", encoding="utf-8")
    (shop / ".gitignore").write_text("local.py\n", encoding="utf-8")
    (shop / "local.py").write_text("x = 1\n", encoding="utf-8")

    assert new(shop, "src/cart.py", "src/tax.py", "local.py") == 2
    error = capsys.readouterr().err
    assert "src/cart.py has changes that are not in that commit; local.py is not in that commit" in error
    assert "tax.py" not in error and "--allow-dirty" in error and "Nothing was written" in error
    assert written(shop) == []

    # Staging a change is not enough: the commit still has the old content.
    git(shop, "add", "src/cart.py")
    assert new(shop, "src/cart.py") == 2

    assert new(shop, "src/cart.py", "--allow-dirty") == 0
    assert "note: the briefs name commit" in capsys.readouterr().out


def test_a_change_that_git_was_told_to_ignore_is_still_a_change(shop: Path) -> None:
    git(shop, "update-index", "--assume-unchanged", "src/cart.py")
    (shop / "src" / "cart.py").write_text("changed\n", encoding="utf-8")
    assert git(shop, "status", "--porcelain") == ""
    assert new(shop, "src/cart.py") == 2


def test_line_endings_that_git_converts_are_not_a_change(shop: Path) -> None:
    git(shop, "config", "core.autocrlf", "true")
    (shop / "src" / "cart.py").write_bytes(b"def total():\r\n    return 1\r\n")
    assert new(shop, "src/cart.py") == 0


@pytest.mark.parametrize(("name", "content", "message"), [
    (".env", b"A=1\n", "attach path not allowed"),
    ("server.key", b"x\n", "attach path not allowed"),
    ("../outside.py", None, "attach path not allowed"),
    ("missing.py", None, "not a file in the repository"),
    ("src", None, "not a file in the repository"),
    ("binary.py", b"\xff\xfe", "not UTF-8 text"),
    ("token.py", FAKE_GITHUB_TOKEN.encode(), "GitHub token pattern"),
])
def test_the_path_rules_of_brief_run_apply(
    shop: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str],
    name: str, content: bytes | None, message: str,
) -> None:
    (tmp_path / "outside.py").write_text("x = 1\n", encoding="utf-8")
    if content is not None:
        (shop / name).write_bytes(content)
    policy = tmp_path / "policy.json"
    assert new(shop, "src/cart.py", name, "--allow-dirty", "--policy", str(policy)) == 2
    error = capsys.readouterr().err
    assert message in error and FAKE_GITHUB_TOKEN not in error
    assert written(shop) == [] and not policy.exists()


@pytest.mark.skipif(os.name == "nt", reason="needs symbolic links and names that Windows does not allow")
def test_links_and_names_that_a_record_cannot_hold_are_refused(
    shop: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    (shop / "link.py").symlink_to("src/cart.py")
    assert new(shop, "link.py", "--allow-dirty") == 2
    assert "symbolic link" in capsys.readouterr().err
    for name, message in (
        ("a:5", "path:line"), ("a\nattach_max_chars: 9", "characters"), ("a\u2028b", "characters"),
    ):
        (shop / name).write_text("x\n", encoding="utf-8")
        assert new(shop, name, "--allow-dirty") == 2
        assert message in capsys.readouterr().err
    assert new(shop, str(shop / "src" / "cart.py")) == 2
    assert written(shop) == []


@pytest.mark.skipif(os.name == "nt", reason="needs names that Windows does not allow")
def test_unusual_names_survive_the_front_matter(shop: Path, tmp_path: Path) -> None:
    names = [
        "a #1.py", 'say "hi".py', "it's.py", "back\\slash.py", "- item.py", "[x].py", "|",
        "naïve café.py", "*.py",
    ]
    for name in names:
        (shop / name).write_text("x = 1\n", encoding="utf-8")
    git(shop, "add", ".")
    git(shop, "commit", "-q", "-m", "Names")
    policy = tmp_path / "policy.json"

    assert new(shop, "--policy", str(policy), "--", *names) == 0

    meta, prompt = read(shop, "REV-001")
    assert meta["attach"] == names
    assert json.dumps(names, ensure_ascii=False) in prompt
    _, approved = attachment_policy(policy, shop)
    text, records = brief.attachments(shop, names, 10_000, approved=approved)
    assert [record["path"] for record in records] == names


def test_the_policy_stays_outside_the_repository_and_replaces_nothing(
    shop: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    existing = tmp_path / "old.json"
    existing.write_text("mine", encoding="utf-8")
    for place, message in (
        (shop / "policy.json", "must be outside the reviewed repository"),
        (existing, "already exists and is not replaced"),
        (tmp_path / "missing" / "policy.json", "folder for the policy does not exist"),
        (shop / ".." / "policy.json", "without '..'"),
    ):
        assert new(shop, "src/cart.py", "--policy", str(place)) == 2
        assert message in capsys.readouterr().err
    # The same when the review runs in a subfolder of the repository.
    assert new(shop / "src", "cart.py", "--policy", str(shop / "policy.json")) == 2
    assert "must be outside the reviewed repository" in capsys.readouterr().err
    assert existing.read_text(encoding="utf-8") == "mine"
    assert not (shop / "policy.json").exists() and written(shop) == []


def test_a_policy_that_cannot_be_written_leaves_no_briefs(
    shop: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    policy = tmp_path / "policy.json"
    real = brief_new._create

    def create(path: Path, text: str, created: list[Path]) -> None:
        if path == policy:
            raise PermissionError(13, "Permission denied", str(path))
        real(path, text, created)

    monkeypatch.setattr(brief_new, "_create", create)
    assert new(shop, "src/cart.py", "--policy", str(policy)) == 2
    assert written(shop) == []


def test_a_review_needs_a_commit(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
    assert new(tmp_path, "a.py", "--allow-dirty") == 2
    assert "run this in a Git repository and commit the files first" in capsys.readouterr().err


def test_focus_replaces_the_question(shop: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert new(shop, "src/cart.py", "--focus", " lost updates\nand race conditions. ") == 0
    first = read(shop, "REV-001")[1].splitlines()[0]
    assert first == "Review `src/cart.py` for lost updates and race conditions."
    assert new(shop, "src/cart.py", "--focus", " . ") == 2
    assert new(shop, "src/cart.py", "--focus", f"use {FAKE_GITHUB_TOKEN}") == 2
    assert FAKE_GITHUB_TOKEN not in capsys.readouterr().err


def test_the_printed_commands_fit_another_root_and_queue(
    tmp_path: Path, shop: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    root = shop.rename(tmp_path / "my shop")
    policy = tmp_path / "my policy.json"
    assert new(root, "src/cart.py", "--queue", "notes/llm", "--policy", str(policy)) == 0
    out = capsys.readouterr().out
    lines = [shlex.split(line) for line in out.splitlines() if line.startswith("  review-ledger")]
    parser = cli.build_parser()
    run = [parser.parse_args(words[1 : words.index("--model")]) for words in lines[:2]]
    assert [args.only for args in run] == ["REV-001", "CHK-001"]
    assert {(args.root, args.queue, args.policy) for args in run} == {(str(root), "notes/llm", policy)}
    scan = parser.parse_args(lines[2][1:])
    assert scan.dirs == [root / "notes/llm/answers"] and scan.generated and scan.write
    check = brief.parse_brief((root / "notes/llm/briefs/CHK-001.md").read_text(encoding="utf-8"))[0]
    assert check["attach"] == ["notes/llm/answers/REV-001.md", "src/cart.py"]


def test_a_symlinked_answers_folder_is_refused_before_anything_is_written(
    shop: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    queue = shop / "reviews" / "queue"
    queue.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    try:
        (queue / "answers").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("this system does not let the test create a symbolic link")
    policy = tmp_path / "policy.json"

    assert new(shop, "src/cart.py", "--policy", str(policy)) == 2
    assert "symbolic links are not allowed" in capsys.readouterr().err
    assert written(shop) == [] and not policy.exists()

    # A normal absent answers folder still works.
    (queue / "answers").unlink()
    assert new(shop, "src/cart.py", "--policy", str(policy)) == 0
    assert written(shop) == ["CHK-001.md", "REV-001.md"] and policy.exists()


def test_a_queue_whose_answers_could_not_be_attached_is_refused(
    shop: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    assert new(shop, "src/cart.py", "--queue", "secrets/queue") == 2
    assert "use another --queue" in capsys.readouterr().err
    assert new(shop, "src/cart.py", "--queue", "../queue") == 2
    assert not (shop / "secrets").exists() and not (shop.parent / "queue").exists()


@pytest.mark.parametrize(("pattern", "message"), [
    ("^data/private/", "not allowed by extra_deny_attach: 'data/private/a.txt'"),
    ("^reviews/", "use another --queue"),
])
def test_the_extra_deny_patterns_of_the_queue_configuration_apply(
    shop: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str], pattern: str, message: str,
) -> None:
    private = shop / "data" / "private"
    private.mkdir(parents=True)
    (private / "a.txt").write_text("private\n", encoding="utf-8")
    queue = shop / "reviews" / "queue"
    queue.mkdir(parents=True)
    (queue / "config.json").write_text(json.dumps({"extra_deny_attach": [pattern]}), encoding="utf-8")
    git(shop, "add", ".")
    git(shop, "commit", "-q", "-m", "Add private data")
    policy = tmp_path / "policy.json"

    assert new(shop, "data/private/a.txt", "--policy", str(policy)) == 2
    assert message in capsys.readouterr().err
    assert written(shop) == ["config.json"] and not policy.exists()


def test_another_provider_checks_the_first_one_with_a_policy_of_its_own(
    shop: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    first, second = tmp_path / "first.json", tmp_path / "second.json"
    options = ("--provider", "gemini", "--checker-provider", "grok")
    places = ("--policy", str(first), "--checker-policy", str(second))
    assert new(shop, "src/cart.py", *options, *places) == 0

    for brief_id, provider, policy in (("REV-001", "gemini", first), ("CHK-001", "grok", second)):
        meta, _ = read(shop, brief_id)
        assert meta["provider"] == provider
        # Exactly what the brief attaches: the first provider's policy does not approve the answer.
        assert attachment_policy(policy, shop) == (provider, frozenset(meta["attach"]))

    out = capsys.readouterr().out
    assert "GEMINI_API_KEY and XAI_API_KEY" in out
    assert f"--only REV-001 --policy {first} " in out and f"--only CHK-001 --policy {second} " in out


def test_two_policies_are_printed_when_no_place_is_named(
    shop: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    assert new(shop, "src/cart.py", "--checker-provider", "grok") == 0
    out = capsys.readouterr().out
    assert "approves what REV-001 attaches" in out and "approves what CHK-001 attaches" in out
    assert out.count('"provider": "gemini"') == out.count('"provider": "grok"') == 1
    assert "--policy <first policy file>" in out and "--policy <second policy file>" in out
    assert written(shop) == ["CHK-001.md", "REV-001.md"]


def test_naming_the_same_provider_twice_changes_nothing(
    shop: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    one, two = tmp_path / "one.json", tmp_path / "two.json"
    assert new(shop, "src/cart.py", "--policy", str(one)) == 0
    (shop / "reviews" / "queue" / "briefs" / "REV-001.md").rename(tmp_path / "REV-001.md")
    (shop / "reviews" / "queue" / "briefs" / "CHK-001.md").rename(tmp_path / "CHK-001.md")
    capsys.readouterr()
    assert new(shop, "src/cart.py", "--checker-provider", "gemini", "--policy", str(two)) == 0
    assert one.read_bytes() == two.read_bytes()
    for name in ("REV-001.md", "CHK-001.md"):
        written_again = shop / "reviews" / "queue" / "briefs" / name
        assert written_again.read_bytes() == (tmp_path / name).read_bytes()


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        (["--checker-provider", "grok", "--policy", "one"], "give both --policy and --checker-policy"),
        (["--checker-provider", "grok", "--checker-policy", "one"], "give both --policy and"),
        (["--checker-policy", "one"], "needs a --checker-provider"),
        (["--checker-provider", "grok", "--policy", "one", "--checker-policy", "one"], "two different"),
        (["--checker-provider", "nobody"], "nobody"),
    ],
)
def test_options_that_do_not_fit_together_write_nothing(
    shop: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str], arguments: list[str], message: str,
) -> None:
    places = [str(tmp_path / "one.json") if word == "one" else word for word in arguments]
    assert new(shop, "src/cart.py", *places) == 2
    assert message in capsys.readouterr().err
    assert not (tmp_path / "one.json").exists() and written(shop) == []
