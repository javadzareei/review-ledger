"""Import the review comments of a GitHub pull request into a ``review-findings/1`` record.

The comments come from the saved output of ``gh api repos/OWNER/REPO/pulls/N/comments
--paginate``. The file holds either one JSON list or several JSON lists back to back (one per
page). Replies (``in_reply_to_id`` is set) are never findings; they are counted in the summary
line. No network call is made.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import unquote, urlsplit

from review_ledger._security import SecretFilter, checked_path, terminal_text
from review_ledger.brief import _atomic_write_text
from review_ledger.providers import BriefError

_MAX_CLAIM_CHARS = 1000
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->|<!--", re.DOTALL | re.IGNORECASE)
_DETAILS_RE = re.compile(r"<details\b[^>]*>.*?</details>|<details\b[^>]*>", re.DOTALL | re.IGNORECASE)


def load_comments(path: Path) -> list[dict[str, Any]]:
    """Read a saved ``gh api ... --paginate`` output: one JSON list, or several concatenated lists."""
    from review_ledger import triage

    try:
        text = checked_path(path).read_bytes().decode("utf-8")
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        raise triage.FormatError(f"{path}: cannot read comments JSON ({exc})") from None
    decoder = json.JSONDecoder()
    comments: list[dict[str, Any]] = []
    idx = 0
    while True:
        while idx < len(text) and text[idx].isspace():
            idx += 1
        if idx >= len(text):
            break
        try:
            obj, end = decoder.raw_decode(text, idx)
        except json.JSONDecodeError as exc:
            raise triage.FormatError(
                f"{path}: invalid JSON at character {idx + exc.pos}: {exc.msg}"
            ) from None
        if not isinstance(obj, list):
            raise triage.FormatError(
                f"{path}: expected a JSON list of comments at character {idx}, got {type(obj).__name__}"
            )
        for comment in obj:
            if not isinstance(comment, dict):
                raise triage.FormatError(f"{path}: comment {len(comments)} is not an object")
            comments.append(comment)
        idx = end
    return comments


def _parse_comment(raw: dict[str, Any], path: Path, index: int) -> dict[str, Any]:
    """Validate one non-reply comment and return it as a plain dict of fields."""
    from review_ledger import triage

    where = f"{path}: comments[{index}]"
    cid = raw.get("id")
    if isinstance(cid, bool) or not isinstance(cid, int):
        raise triage.FormatError(f"{where}: 'id' must be an integer")
    user = raw.get("user")
    if not isinstance(user, dict) or not isinstance(user.get("login"), str) or not user["login"].strip():
        raise triage.FormatError(f"{where}: user.login must be a non-empty string")
    login = user["login"]
    body = raw.get("body")
    if not isinstance(body, str) or not body.strip():
        raise triage.FormatError(f"{where}: body must be a non-empty string")
    commit_id = raw.get("original_commit_id")
    if not isinstance(commit_id, str) or not commit_id.strip():
        raise triage.FormatError(f"{where}: original_commit_id must be a non-empty string")
    pth = raw.get("path")
    if not isinstance(pth, str) or not pth.strip():
        raise triage.FormatError(f"{where}: path must be a non-empty string")
    start = raw.get("original_start_line")
    end = raw.get("original_line")
    if start is not None and (isinstance(start, bool) or not isinstance(start, int) or start < 1):
        raise triage.FormatError(f"{where}: original_start_line must be a positive integer or null")
    if end is not None and (isinstance(end, bool) or not isinstance(end, int) or end < 1):
        raise triage.FormatError(f"{where}: original_line must be a positive integer or null")
    if start is not None and end is not None and start > end:
        raise triage.FormatError(
            f"{where}: original_start_line ({start}) is after original_line ({end})"
        )
    return {
        "id": cid,
        "index": index,
        "login": login,
        "body": body,
        "commit_id": commit_id,
        "path": pth,
        "start": start,
        "end": end,
    }


def _file_line(item: dict[str, Any]) -> str:
    """Return the ``file_line`` of one parsed comment (``path``, ``path:line`` or ``path:a-b``)."""
    if item["end"] is not None:
        if item["start"] is not None and item["start"] != item["end"]:
            return f"{item['path']}:{item['start']}-{item['end']}"
        return f"{item['path']}:{item['end']}"
    if item["start"] is not None:
        return f"{item['path']}:{item['start']}"
    return item["path"]


def _clean_claim(body: str) -> str:
    """Remove HTML comments and <details> blocks, shorten whitespace, and cut at 1000+ '...'."""
    text = _HTML_COMMENT_RE.sub(" ", body)
    text = _DETAILS_RE.sub(" ", text)
    text = " ".join(text.split())
    if len(text) > _MAX_CLAIM_CHARS:
        text = text[:_MAX_CLAIM_CHARS].rstrip() + "..."
    return text


def _first_suggestion(body: str) -> str | None:
    """Return the content of the first ```suggestion fenced block, or ``None``."""
    from review_ledger import triage

    blocks, _ = triage._scan_fenced_blocks(body)
    for block in blocks:
        if block.lang == "suggestion":
            return block.content.rstrip("\n")
    return None


def build_document(
    comments: list[dict[str, Any]],
    *,
    path: Path,
    review_id: str,
    author: str | None,
    commit: str | None,
    severity: str,
) -> tuple[dict[str, Any], int]:
    """Build the ``review-findings/1`` document and return ``(document, replies_left_out)``.

    Raises ``triage.FormatError`` for a balanced input the command cannot turn into one record:
    missing author choice, comments on more than one commit, an author with no matching comments,
    or no findings at all.
    """
    from review_ledger import triage

    items: list[dict[str, Any]] = []
    replies = 0
    for index, raw in enumerate(comments):
        if raw.get("in_reply_to_id") is not None:
            replies += 1
            continue
        user = raw.get("user")
        if author is not None and (user is None or (isinstance(user, dict) and user.get("login") != author)):
            continue
        commit_id = raw.get("original_commit_id")
        if (
            commit is not None
            and isinstance(commit_id, str)
            and not commit_id.lower().startswith(commit.lower())
        ):
            continue
        items.append(_parse_comment(raw, path, index))
    if not items:
        if author is not None and commit is not None:
            raise triage.FormatError(f"no comments by author {author!r} on commit {commit!r}")
        if author is not None:
            raise triage.FormatError(f"no comments by author {author!r}")
        if commit is not None:
            raise triage.FormatError(f"no comments on commit {commit!r}")
        raise triage.FormatError("no findings to import (no non-reply comments)")

    commits: list[str] = []
    for item in items:
        if item["commit_id"] not in commits:
            commits.append(item["commit_id"])
    if len(commits) > 1:
        raise triage.FormatError(
            "comments on more than one commit "
            f"(pass --commit to pick one): {', '.join(commits)}"
        )

    if author is None:
        counts: dict[str, int] = {}
        for item in items:
            counts[item["login"]] = counts.get(item["login"], 0) + 1
        if len(counts) > 1:
            listing = ", ".join(f"{login} ({n})" for login, n in counts.items())
            raise triage.FormatError(f"comments by several authors, pass --author to pick one: {listing}")

    secrets = SecretFilter()
    findings: list[dict[str, Any]] = []
    files: list[str] = []
    for item in items:
        where = f"{path}: comments[{item['index']}]"
        item["path"] = secrets.text(item["path"])
        claim = secrets.text(_clean_claim(item["body"]))
        if not claim:
            raise triage.FormatError(
                f"{where}: body is empty after removing HTML comments and details blocks"
            )
        if item["path"] not in files:
            files.append(item["path"])
        patch = _first_suggestion(item["body"])
        findings.append(
            {
                "finding_id": f"C{item['id']}",
                "file_line": _file_line(item),
                "severity": severity,
                "claim": claim,
                "verdict": "defect",
                "patch": secrets.text(patch) if patch is not None else None,
            }
        )
    doc = {
        "schema": triage.FINDINGS_SCHEMA,
        "review_id": review_id,
        "reader": secrets.text(items[0]["login"]),
        "subject": {"commit": commits[0], "files": files},
        "findings": findings,
    }
    return doc, replies


def register_subparser(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Attach the ``import-comments`` subcommand to the ``triage`` group."""
    from review_ledger import triage

    p = subparsers.add_parser(
        "import-comments",
        help="import the review comments of a GitHub pull request into a review-findings/1 record",
    )
    p.add_argument(
        "comments",
        type=Path,
        help="saved output of 'gh api repos/OWNER/REPO/pulls/N/comments --paginate'",
    )
    p.add_argument("--id", required=True, help="review_id of the findings record to write")
    p.add_argument(
        "--author",
        help="login whose comments to import (default: the only author present)",
    )
    p.add_argument(
        "--commit",
        help="commit to import (prefix ok; required when the comments span more than one commit)",
    )
    p.add_argument(
        "--severity",
        choices=triage.SEVERITIES,
        default="medium",
        help="severity of every imported finding (default: medium)",
    )
    p.add_argument("-o", "--out", type=Path, required=True, help="findings record to write")


def dispatch(args: argparse.Namespace) -> int:
    """Run ``triage import-comments``; exit 0 on success, 1 on error."""
    from review_ledger import triage

    try:
        if not triage.ID_RE.fullmatch(args.id):
            raise triage.FormatError(f"--id must be a short id: {args.id!r}")
        comments = load_comments(args.comments)
        doc, replies = build_document(
            comments,
            path=args.comments,
            review_id=args.id,
            author=args.author,
            commit=args.commit,
            severity=args.severity,
        )
        out = Path(args.out)
        if os.path.lexists(out):
            raise triage.FormatError(f"{out}: output file already exists")
        triage.validate(doc)
        _atomic_write_text(out, json.dumps(doc, ensure_ascii=False, indent=2) + "\n")
        n = len(doc["findings"])
        short = str(doc["subject"]["commit"])[:7]
        print(
            terminal_text(
                f"imported {n} {'finding' if n == 1 else 'findings'} by {doc['reader']} "
                f"on commit {short} ({replies} {'reply' if replies == 1 else 'replies'} left out)"
            )
        )
        return 0
    except (triage.FormatError, ValueError, OSError) as exc:
        print(terminal_text(f"error: {exc}"), file=sys.stderr)
        return 1


def _sarif_path(uri: Any) -> str | None:
    """Decode a repository-relative artifact URI without touching the filesystem."""
    from review_ledger import triage

    if not isinstance(uri, str) or not uri:
        return None
    try:
        parts = urlsplit(uri)
        path = unquote(parts.path, errors="strict").replace("\\", "/")
    except (ValueError, UnicodeError):
        return None
    if parts.scheme or parts.netloc or parts.query or parts.fragment or ":" in path:
        return None
    candidate = PurePosixPath(path)
    if not candidate.parts or candidate.is_absolute() or ".." in candidate.parts:
        return None
    name = str(candidate)
    return name if name != "none" and triage._valid_file_line(name) else None


def _object(value: Any, where: str) -> dict[str, Any]:
    from review_ledger import triage

    if not isinstance(value, dict):
        raise triage.FormatError(f"{where}: expected an object")
    return value


def _array(value: Any, where: str) -> list[Any]:
    from review_ledger import triage

    if not isinstance(value, list):
        raise triage.FormatError(f"{where}: expected an array")
    return value


def _nonempty(value: Any, where: str) -> str:
    from review_ledger import triage

    if not isinstance(value, str) or not value.strip():
        raise triage.FormatError(f"{where}: expected non-empty text")
    return value


def _sarif_location(result: dict[str, Any], run: dict[str, Any]) -> tuple[str | None, str]:
    from review_ledger import triage

    locations = result.get("locations")
    if not isinstance(locations, list) or not locations or not isinstance(locations[0], dict):
        return None, "none"
    physical = locations[0].get("physicalLocation")
    if not isinstance(physical, dict):
        return None, "none"
    artifact = physical.get("artifactLocation")
    if not isinstance(artifact, dict):
        return None, "none"
    uri = artifact.get("uri")
    index = artifact.get("index")
    artifacts = run.get("artifacts", [])
    if uri is None and type(index) is int and isinstance(artifacts, list) and 0 <= index < len(artifacts):
        entry = artifacts[index]
        if isinstance(entry, dict) and isinstance(entry.get("location"), dict):
            uri = entry["location"].get("uri")
    path = _sarif_path(uri)
    if path is None:
        return None, "none"
    region = physical.get("region", {})
    if not isinstance(region, dict):
        return path, "none"
    start, end = region.get("startLine"), region.get("endLine")
    if start is None and end is None:
        return path, path
    if type(start) is not int or start < 1:
        return path, "none"
    line = f"{path}:{start}"
    if end is not None and end != start:
        if type(end) is not int or end < start:
            return path, "none"
        line += f"-{end}"
    return path, line if triage._valid_file_line(line) else "none"


_LEVELS = {"error": "high", "warning": "medium", "note": "low", "none": "info"}


def build_sarif_document(
    sarif: Any, *, review_id: str, commit: str | None = None,
    reader: str | None = None, files: list[str] | None = None, run_number: int | None = None,
) -> tuple[dict[str, Any], int, int]:
    """Map a selected SARIF run to a validated findings record and skip counts."""
    from review_ledger import triage

    top = _object(sarif, "SARIF")
    if top.get("version") != "2.1.0":
        raise triage.FormatError("SARIF.version: expected 2.1.0")
    runs = _array(top.get("runs"), "SARIF.runs")
    if not runs:
        raise triage.FormatError("SARIF.runs: no runs")
    if run_number is None and len(runs) > 1:
        names = []
        for i, candidate in enumerate(runs, start=1):
            tool = candidate.get("tool") if isinstance(candidate, dict) else None
            driver = tool.get("driver") if isinstance(tool, dict) else None
            name = driver.get("name") if isinstance(driver, dict) else None
            names.append(f"{i}: {name if isinstance(name, str) and name.strip() else '?'}")
        raise triage.FormatError(f"several SARIF runs, choose --run N ({', '.join(names)})")
    selected = 1 if run_number is None else run_number
    if not 1 <= selected <= len(runs):
        raise triage.FormatError(f"--run must be between 1 and {len(runs)}")
    where = f"runs[{selected - 1}]"
    run = _object(runs[selected - 1], where)
    tool = _object(run.get("tool"), where + ".tool")
    driver = _object(tool.get("driver"), where + ".tool.driver")
    if reader is None:
        reader = _nonempty(driver.get("name"), "tool.driver.name")
        version = driver.get("semanticVersion") or driver.get("version")
        if version is not None:
            reader += " " + _nonempty(version, "tool.driver.version")
    if commit is None:
        provenance = _array(run.get("versionControlProvenance", []), "versionControlProvenance")
        if provenance:
            commit = _object(provenance[0], "versionControlProvenance[0]").get("revisionId")
    if not isinstance(commit, str) or not commit.strip():
        raise triage.FormatError("missing subject commit; pass --commit")
    paths: list[str] = []
    for raw in files or []:
        path = _sarif_path(raw)
        if path is None:
            raise triage.FormatError("--file must be a safe repository-relative path")
        if path not in paths:
            paths.append(path)
    rules = _array(driver.get("rules", []), "tool.driver.rules")
    rules = [_object(rule, f"tool.driver.rules[{i}]") for i, rule in enumerate(rules)]
    extensions = _array(tool.get("extensions", []), "tool.extensions")
    findings: list[dict[str, Any]] = []
    suppressed = skipped = 0
    for i, raw in enumerate(_array(run.get("results", []), "results")):
        where = f"results[{i}]"
        result = _object(raw, where)
        suppressions = _array(result.get("suppressions", []), where + ".suppressions")
        if any(
            _object(suppression, where + ".suppressions entry").get("status", "accepted")
            == "accepted"
            for suppression in suppressions
        ):
            suppressed += 1
            continue
        kind = result.get("kind", "fail")
        if kind in ("pass", "notApplicable", "informational"):
            skipped += 1
            continue
        descriptor = _object(result.get("rule", {}), where + ".rule")
        component = _object(descriptor.get("toolComponent", {}), where + ".rule.toolComponent")
        component_index = component.get("index", -1)
        component_rules = rules
        if component_index != -1:
            component_rules = []
            if type(component_index) is int and 0 <= component_index < len(extensions):
                extension = _object(extensions[component_index], f"tool.extensions[{component_index}]")
                component_rules = [
                    _object(entry, f"tool.extensions[{component_index}].rules[{j}]")
                    for j, entry in enumerate(_array(extension.get("rules", []), "extension.rules"))
                ]
        rule_id = result.get("ruleId")
        if rule_id is None:
            rule_id = descriptor.get("id")
        index = descriptor.get("index")
        if index is None or index == -1:
            index = result.get("ruleIndex")
        rule = {}
        if type(index) is int and 0 <= index < len(component_rules):
            rule = component_rules[index]
        elif isinstance(rule_id, str):
            rule = next((entry for entry in component_rules if entry.get("id") == rule_id), {})
        if rule_id is None:
            rule_id = rule.get("id")
        rule_id = _nonempty(rule_id, where + ".ruleId")
        config = _object(rule.get("defaultConfiguration", {}), where + ".defaultConfiguration")
        level = result.get("level", config.get("level", "warning"))
        if not isinstance(level, str) or level not in _LEVELS:
            raise triage.FormatError(f"{where}.level: invalid level")
        message = _object(result.get("message"), where + ".message")
        claim = message.get("text")
        if claim is None:
            message_id = _nonempty(message.get("id"), where + ".message.id")
            strings = _object(rule.get("messageStrings", {}), where + ".messageStrings")
            template = _object(strings.get(message_id), where + ".messageStrings entry").get("text")
            template = _nonempty(template, where + ".messageStrings.text")
            args = _array(message.get("arguments", []), where + ".message.arguments")
            if not all(isinstance(arg, str) for arg in args):
                raise triage.FormatError(f"{where}.message.arguments: expected strings")

            def substitute(match: re.Match[str], args=args, where=where) -> str:
                if match.group(0) in ("{{", "}}"):
                    return match.group(0)[0]
                index = int(match.group(1))
                if index >= len(args):
                    raise triage.FormatError(f"{where}.message: missing argument {index}")
                return args[index]

            claim = re.sub(r"\{\{|\}\}|\{(\d+)\}", substitute, template)
        claim = _nonempty(claim, where + ".message.text")
        claim = f"[{rule_id}] {claim}"
        # Check before truncation so a secret cannot be hidden by the length limit.
        SecretFilter().check(claim)
        if len(claim) > _MAX_CLAIM_CHARS:
            claim = claim[:_MAX_CLAIM_CHARS].rstrip() + "..."
        path, line = _sarif_location(result, run)
        if path is not None and line != "none" and path not in paths:
            paths.append(path)
        findings.append({
            "finding_id": f"F{len(findings) + 1:03d}", "file_line": line,
            "severity": _LEVELS[level], "claim": claim,
            "verdict": "question" if kind in ("open", "review") else "defect", "patch": None,
        })
    if not paths:
        raise triage.FormatError("no valid subject files; pass --file PATH")
    doc = {
        "schema": triage.FINDINGS_SCHEMA, "review_id": review_id, "reader": reader,
        "subject": {"commit": commit, "files": paths}, "findings": findings,
    }
    triage.validate(doc)
    SecretFilter().check(json.dumps(doc, ensure_ascii=False))
    return doc, suppressed, skipped


def register_sarif_subparser(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Attach the SARIF importer to the triage group."""
    parser = subparsers.add_parser("import", help="import a SARIF 2.1.0 file into a findings record")
    parser.add_argument("sarif", type=Path)
    parser.add_argument("--id", required=True, help="review_id of the findings record")
    parser.add_argument("--reader", help="override the reader name")
    parser.add_argument("--commit", help="subject commit override")
    parser.add_argument("--file", action="append", default=[], help="additional repository-relative path")
    parser.add_argument("--run", type=int, help="select a run by its 1-based index")
    parser.add_argument("-o", "--out", type=Path, required=True)


def dispatch_sarif(args: argparse.Namespace) -> int:
    """Read local SARIF, validate it, and write a new findings file; never overwrite."""
    from review_ledger import triage

    try:
        raw = checked_path(args.sarif).read_text(encoding="utf-8")
        doc, suppressed, skipped = build_sarif_document(
            json.loads(raw), review_id=args.id, commit=args.commit, reader=args.reader,
            files=args.file, run_number=args.run,
        )
        out = checked_path(args.out, output=True)
        out.parent.mkdir(parents=True, exist_ok=True)
        text = json.dumps(doc, ensure_ascii=False, indent=2) + "\n"
        # Exclusive creation also prevents an accidental concurrent overwrite.
        handle = out.open("x", encoding="utf-8")
        try:
            with handle:
                handle.write(text)
        except BaseException:
            # Only remove a file we successfully created, including on flush or close failure.
            out.unlink(missing_ok=True)
            raise
        print(terminal_text(
            f"imported {len(doc['findings'])} findings from {doc['reader']} "
            f"({suppressed + skipped} results skipped: {suppressed} suppressed, {skipped} pass/non-finding)"
        ))
        return 0
    except (triage.FormatError, BriefError, ValueError, OSError) as exc:
        # The filter also protects error messages containing untrusted tool names.
        print(terminal_text(SecretFilter().text(f"error: {args.sarif}: {exc}")), file=sys.stderr)
        return 1
