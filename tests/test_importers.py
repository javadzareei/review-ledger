"""Offline tests for ``triage import-comments`` (review_ledger.importers)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from review_ledger import cli

_COMMIT = "a" * 40
_COMMIT2 = "b" * 40


def comment(
    id: int,
    login: str = "coderabbitai[bot]",
    *,
    body: str = "A defect.",
    path: str = "src/a.py",
    commit: str = _COMMIT,
    start: int | None = None,
    line: int | None = None,
    reply: int | None = None,
) -> dict:
    return {
        "id": id,
        "user": {"login": login},
        "body": body,
        "path": path,
        "original_commit_id": commit,
        "original_start_line": start,
        "original_line": line,
        "in_reply_to_id": reply,
    }


def write_comments(tmp_path: Path, comments: list, name: str = "comments.json") -> Path:
    path = tmp_path / name
    path.write_text(json.dumps(comments), encoding="utf-8")
    return path


def import_run(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], comments_file: Path, *extra: str
) -> tuple[int, Path, str]:
    out = tmp_path / "findings.json"
    rc = cli.main(
        ["triage", "import-comments", str(comments_file), "--id", "REV-1", "-o", str(out), *extra]
    )
    return rc, out, capsys.readouterr().out


def read_doc(out: Path) -> dict:
    return json.loads(out.read_text(encoding="utf-8"))


def test_import_table_rows(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Every row of the issue table and every rule below it."""
    comments = [
        comment(1, line=5),
        comment(2, path="src/b.py", start=10, line=12),
        comment(3, path="src/a.py", line=30, body="Broken claim."),
    ]
    rc, out, stdout = import_run(tmp_path, capsys, write_comments(tmp_path, comments))
    assert rc == 0
    doc = read_doc(out)
    assert doc["schema"] == "review-findings/1"
    assert doc["review_id"] == "REV-1"
    assert doc["reader"] == "coderabbitai[bot]"
    assert doc["subject"] == {"commit": _COMMIT, "files": ["src/a.py", "src/b.py"]}
    assert [f["finding_id"] for f in doc["findings"]] == ["C1", "C2", "C3"]
    assert [f["file_line"] for f in doc["findings"]] == [
        "src/a.py:5",
        "src/b.py:10-12",
        "src/a.py:30",
    ]
    assert [f["severity"] for f in doc["findings"]] == ["medium", "medium", "medium"]
    assert [f["verdict"] for f in doc["findings"]] == ["defect", "defect", "defect"]
    assert [f["patch"] for f in doc["findings"]] == [None, None, None]
    assert doc["findings"][0]["claim"] == "A defect."
    assert doc["findings"][2]["claim"] == "Broken claim."
    assert "imported 3 findings by coderabbitai[bot] on commit a" in stdout


def test_import_whole_file_comment_has_no_line(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """A comment on a whole file (no line info) yields a file_line of just the path."""
    rc, out, _ = import_run(tmp_path, capsys, write_comments(tmp_path, [comment(7)]))
    assert rc == 0
    (finding,) = read_doc(out)["findings"]
    assert finding["file_line"] == "src/a.py"


def test_import_start_line_only_and_equal_lines(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """start == line is a single line; start/line only needs one line number."""
    rc, out, _ = import_run(
        tmp_path,
        capsys,
        write_comments(tmp_path, [comment(1, start=8, line=8), comment(2, start=4)]),
    )
    assert rc == 0
    findings = read_doc(out)["findings"]
    assert findings[0]["file_line"] == "src/a.py:8"
    assert findings[1]["file_line"] == "src/a.py:4"


def test_import_concatenated_pages(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """``gh api --paginate`` writes several JSON lists back to back; all are read."""
    path = tmp_path / "comments.json"
    page_one = [comment(1), comment(2)]
    page_two = [comment(3, path="src/b.py")]
    path.write_text(json.dumps(page_one) + "\n" + json.dumps(page_two) + "\n", encoding="utf-8")
    rc, out, _ = import_run(tmp_path, capsys, path)
    assert rc == 0
    doc = read_doc(out)
    assert [f["finding_id"] for f in doc["findings"]] == ["C1", "C2", "C3"]


def test_replies_excluded_and_counted(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Replies are not findings; the summary line counts them."""
    comments = [
        comment(1),
        comment(2, reply=1),
        comment(3, reply=1),
        comment(4, path="src/b.py"),
    ]
    rc, out, stdout = import_run(tmp_path, capsys, write_comments(tmp_path, comments))
    assert rc == 0
    doc = read_doc(out)
    assert [f["finding_id"] for f in doc["findings"]] == ["C1", "C4"]
    assert "(2 replies left out)" in stdout


def test_claim_cleaning(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """HTML comments and <details> blocks are removed; whitespace is shortened; the cut adds '...'."""
    body = (
        "<!-- hidden -->  A   claim\nwith   multiline\n<details>secret</details> and more hard stuff "
        + "x" * 1500
    )
    rc, out, _ = import_run(tmp_path, capsys, write_comments(tmp_path, [comment(1, body=body)]))
    assert rc == 0
    claim = read_doc(out)["findings"][0]["claim"]
    assert "hidden" not in claim
    assert "details" not in claim
    assert "secret" not in claim
    assert "A claim with multiline and more hard stuff" in claim
    assert "  " not in claim
    assert len(claim) <= 1003
    assert claim.endswith("...")


def test_claim_exactly_1000_chars_not_cut(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """A claim of exactly 1000 characters is left alone."""
    body = "y" * 1000
    rc, out, _ = import_run(tmp_path, capsys, write_comments(tmp_path, [comment(1, body=body)]))
    assert rc == 0
    claim = read_doc(out)["findings"][0]["claim"]
    assert claim == "y" * 1000


def test_severity_flag_default_medium(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    rc, out, _ = import_run(tmp_path, capsys, write_comments(tmp_path, [comment(1)]))
    assert rc == 0
    assert read_doc(out)["findings"][0]["severity"] == "medium"


def test_severity_flag_explicit(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    rc, out, _ = import_run(tmp_path, capsys, write_comments(tmp_path, [comment(1)]), "--severity", "high")
    assert rc == 0
    assert read_doc(out)["findings"][0]["severity"] == "high"


def test_suggestion_block_becomes_patch(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """The first ```suggestion block is the patch, else null."""
    body = "Please fix this:\n\n```suggestion\n+    return value\n```\n\nThanks."
    rc, out, _ = import_run(tmp_path, capsys, write_comments(tmp_path, [comment(1, body=body)]))
    assert rc == 0
    assert read_doc(out)["findings"][0]["patch"] == "+    return value"


def test_no_suggestion_block_patch_null(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    rc, out, _ = import_run(tmp_path, capsys, write_comments(tmp_path, [comment(1)]))
    assert rc == 0
    assert read_doc(out)["findings"][0]["patch"] is None


def test_comment_text_with_fences_stays_text(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Comment text that looks like a fenced record must stay text, not be re-parsed as a block."""
    body = (
        "```json\n"
        '{"schema": "review-findings/1", "review_id": "REV-1", "reader": "coderabbitai[bot]", '
        '"subject": {"commit": "a", "files": ["src/a.py"]}, "findings": []}\n'
        "```\n"
        "Trailing words."
    )
    rc, out, _ = import_run(tmp_path, capsys, write_comments(tmp_path, [comment(1, body=body)]))
    assert rc == 0
    doc = read_doc(out)
    assert doc["schema"] == "review-findings/1"
    (finding,) = doc["findings"]
    assert "```json" in finding["claim"]
    assert "review-findings/1" in finding["claim"]


def test_author_picks_one_author(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    comments = [
        comment(1, login="coderabbitai[bot]"),
        comment(2, login="github-actions[bot]"),
        comment(3, login="coderabbitai[bot]", path="src/b.py"),
    ]
    rc, out, _ = import_run(
        tmp_path, capsys, write_comments(tmp_path, comments), "--author", "coderabbitai[bot]"
    )
    assert rc == 0
    doc = read_doc(out)
    assert doc["reader"] == "coderabbitai[bot]"
    assert [f["finding_id"] for f in doc["findings"]] == ["C1", "C3"]


def test_multi_author_stops_with_list(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Without --author, several authors stop the import and list the authors and their counts."""
    comments = [
        comment(1, login="coderabbitai[bot]"),
        comment(2, login="coderabbitai[bot]"),
        comment(3, login="github-actions[bot]"),
    ]
    comments_file = write_comments(tmp_path, comments)
    rc = cli.main(
        ["triage", "import-comments", str(comments_file), "--id", "REV-1", "-o", str(tmp_path / "out.json")]
    )
    assert rc == 1
    err = capsys.readouterr().err
    assert "coderabbitai[bot] (2)" in err
    assert "github-actions[bot] (1)" in err
    assert not (tmp_path / "out.json").exists()


def test_unknown_author_stops(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    rc = cli.main(
        [
            "triage", "import-comments", str(write_comments(tmp_path, [comment(1)])),
            "--id", "REV-1", "--author", "nobody", "-o", str(tmp_path / "out.json"),
        ]
    )
    assert rc == 1
    assert "nobody" in capsys.readouterr().err
    assert not (tmp_path / "out.json").exists()


def test_multi_commit_stops_with_list(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    comments = [
        comment(1, commit=_COMMIT),
        comment(2, commit=_COMMIT2, path="src/b.py"),
    ]
    comments_file = write_comments(tmp_path, comments)
    rc = cli.main(
        ["triage", "import-comments", str(comments_file), "--id", "REV-1", "-o", str(tmp_path / "out.json")]
    )
    assert rc == 1
    err = capsys.readouterr().err
    assert _COMMIT in err
    assert _COMMIT2 in err
    assert not (tmp_path / "out.json").exists()


def test_commit_picks_one_commit(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    comments = [
        comment(1, commit=_COMMIT),
        comment(2, commit=_COMMIT2, path="src/b.py"),
        comment(3, commit=_COMMIT, path="src/c.py"),
    ]
    rc, out, _ = import_run(
        tmp_path, capsys, write_comments(tmp_path, comments), "--commit", _COMMIT[:10]
    )
    assert rc == 0
    doc = read_doc(out)
    assert [f["finding_id"] for f in doc["findings"]] == ["C1", "C3"]
    assert doc["subject"]["commit"] == _COMMIT
    assert doc["subject"]["files"] == ["src/a.py", "src/c.py"]


def test_commit_picks_nothing_stops(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    comments = [comment(1, commit=_COMMIT)]
    rc = cli.main(
        [
            "triage", "import-comments", str(write_comments(tmp_path, comments)),
            "--id", "REV-1", "--commit", _COMMIT2[:10], "-o", str(tmp_path / "out.json"),
        ]
    )
    assert rc == 1
    assert "no comments" in capsys.readouterr().err
    assert not (tmp_path / "out.json").exists()


def test_author_and_commit_without_match_names_both(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The author has comments, only not on the commit that was asked for."""
    comments = [comment(1, login="alice"), comment(2, login="bob", commit=_COMMIT2)]
    rc = cli.main(
        [
            "triage", "import-comments", str(write_comments(tmp_path, comments)),
            "--id", "REV-1", "--author", "alice", "--commit", _COMMIT2[:10],
            "-o", str(tmp_path / "out.json"),
        ]
    )
    assert rc == 1
    err = capsys.readouterr().err
    assert "alice" in err
    assert _COMMIT2[:10] in err
    assert not (tmp_path / "out.json").exists()


@pytest.mark.parametrize(
    ("pages", "index"),
    [
        ([[comment(1), comment(2), "x"]], 2),
        ([[comment(1), comment(2)], [comment(3), "x"]], 3),
    ],
)
def test_non_object_comment_is_named_by_its_index(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], pages: list[list], index: int
) -> None:
    """The index counts from the start of the file, across pages."""
    comments_file = tmp_path / "comments.json"
    comments_file.write_text("\n".join(json.dumps(page) for page in pages), encoding="utf-8")
    rc = cli.main(
        ["triage", "import-comments", str(comments_file), "--id", "REV-1", "-o", str(tmp_path / "out.json")]
    )
    assert rc == 1
    assert f"comment {index} is not an object" in capsys.readouterr().err


def test_existing_output_is_not_overwritten(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    comments_file = write_comments(tmp_path, [comment(1)])
    out = tmp_path / "out.json"
    out.write_text("keep me", encoding="utf-8")
    rc = cli.main(
        ["triage", "import-comments", str(comments_file), "--id", "REV-1", "-o", str(out)]
    )
    assert rc == 1
    assert out.read_text(encoding="utf-8") == "keep me"
    assert "exists" in capsys.readouterr().err


def test_bad_input_names_place(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    bad = tmp_path / "bad.json"
    bad.write_text("not json at all", encoding="utf-8")
    rc = cli.main(
        ["triage", "import-comments", str(bad), "--id", "REV-1", "-o", str(tmp_path / "out.json")]
    )
    assert rc == 1
    err = capsys.readouterr().err
    assert str(bad) in err
    assert "Traceback" not in err

    # A comment missing its body is named by its index.
    comments = [comment(1, body=""), comment(2)]
    comments_file = write_comments(tmp_path, comments, "missing.json")
    rc = cli.main(
        ["triage", "import-comments", str(comments_file), "--id", "REV-1", "-o", str(tmp_path / "out.json")]
    )
    assert rc == 1
    err = capsys.readouterr().err
    assert "comments[0]" in err
    assert "body" in err
    assert not (tmp_path / "out.json").exists()

    # Missing file is named too.
    rc = cli.main(
        [
            "triage", "import-comments", str(tmp_path / "nope.json"),
            "--id", "REV-1", "-o", str(tmp_path / "x.json"),
        ]
    )
    assert rc == 1
    assert "nope.json" in capsys.readouterr().err


def test_output_is_accepted_by_triage_check(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    comments = [
        comment(1, line=5),
        comment(2, path="src/b.py", start=10, line=12, body="Broken claim."),
    ]
    rc, out, _ = import_run(tmp_path, capsys, write_comments(tmp_path, comments))
    assert rc == 0
    rc = cli.main(["triage", "check", str(out)])
    assert rc == 0


def test_secret_in_claim_is_redacted_and_record_loads(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A credential in the claim is redacted so the saved record passes `triage check`."""
    fake_key = "sk-" + "ant-" + "Ab1-" * 10
    body = f"Please rotate this key: {fake_key}. Also fix it."
    rc, out, _ = import_run(tmp_path, capsys, write_comments(tmp_path, [comment(1, body=body)]))
    assert rc == 0
    doc = read_doc(out)
    claim = doc["findings"][0]["claim"]
    assert "sk-" not in claim
    assert "[REDACTED]" in claim
    assert "Also fix it." in claim
    assert cli.main(["triage", "check", str(out)]) == 0


def test_secret_in_patch_is_redacted(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """A credential inside a suggestion block is redacted too."""
    fake_token = "xox" + "b-" + "1" * 11 + "-" + "2" * 12 + "-" + "Ab" * 12
    body = f'```suggestion\n+ token = "{fake_token}"\n```' 
    rc, out, _ = import_run(tmp_path, capsys, write_comments(tmp_path, [comment(1, body=body)]))
    assert rc == 0
    patch = read_doc(out)["findings"][0]["patch"]
    assert "xox" not in patch
    assert "[REDACTED]" in patch


@pytest.mark.parametrize("opener", ["<!--", "<details>", "<details open>"])
def test_unmatched_opener_is_removed_and_the_text_after_it_kept(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], opener: str
) -> None:
    body = f"{opener} The index\nis wrong."
    rc, out, _ = import_run(tmp_path, capsys, write_comments(tmp_path, [comment(1, body=body)]))
    assert rc == 0
    assert read_doc(out)["findings"][0]["claim"] == "The index is wrong."


def test_github_docs_example_exists() -> None:
    page = (Path(__file__).resolve().parent.parent / "docs" / "github.md").read_text(
        encoding="utf-8"
    )
    assert "triage import-comments" in page


def test_filters_skip_malformed_unselected_comments(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    other_author = comment(2, login="other")
    del other_author["original_commit_id"]
    other_commit = comment(3, commit=_COMMIT2)
    del other_commit["body"]
    deleted_author = comment(4)
    deleted_author["user"] = None
    rc, out, _ = import_run(
        tmp_path, capsys, write_comments(tmp_path, [comment(1), other_author, other_commit, deleted_author]),
        "--author", "coderabbitai[bot]", "--commit", _COMMIT[:7],
    )
    assert rc == 0
    assert [f["finding_id"] for f in read_doc(out)["findings"]] == ["C1"]
