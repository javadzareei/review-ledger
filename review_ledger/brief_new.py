"""Write the two briefs and the attachment policy of a review from file names.

``review-ledger brief new FILE...`` needs no network and no key. It writes ``REV-NNN.md`` for the first
model and ``CHK-NNN.md`` for the one that checks its findings, and gives the policy that approves the
files. With ``--checker-provider`` the second brief goes to another provider, and because a policy is
for one provider, each brief then gets its own. The files are checked with the rules of ``brief run``
before anything is written.

Exit codes:
    0  Both briefs were written, and each policy that ``--policy`` or ``--checker-policy`` names a place for.
    2  Nothing was written; the message says why.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import shlex
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path

from review_ledger._security import SecretFilter, checked_path, terminal_text
from review_ledger.brief import (
    DEFAULT_PROVIDER,
    DEFAULT_QUEUE,
    DENY_ATTACH,
    _git,
    _git_file,
    _verify_git_ref,
    attachments,
    load_config,
    report_error,
    sha256_bytes,
)
from review_ledger.providers import BriefError, get_provider
from review_ledger.triage import _git_toplevel, _valid_file_line

DEFAULT_FOCUS = "defects, unhandled edge cases and wrong results"
#: Characters that the checker's brief needs for the first answer, next to the reviewed files.
ANSWER_ROOM = 100_000
_NUMBERED_ID = re.compile(r"(?:REV|CHK)-([0-9]{1,9})(?![0-9])", re.IGNORECASE)
_PLAIN_ITEM = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_./-]*", re.ASCII)

# The same text as examples/briefs/REV-001.md and CHK-001.md, without the notes for editing by hand.
# tests/test_brief_new.py compares them.
_SETTINGS = """\
thinking: low
stream: true
code_execution: false
max_output_tokens: 32768
"""
_FINDING_FIELDS = """\
  - `file_line`: `"path"`, `"path:line"`, `"path:start-end"`, or `"none"`
  - `severity`: one of `"critical"`, `"high"`, `"medium"`, `"low"`, `"info"`
  - `claim`: concise description of the {kind}finding
  - `verdict`: one of `"defect"`, `"gap"`, `"question"`, `"confirmed"`
  - `patch`: suggested fix string, or `null`
  - `decision_relevant` (optional): `true` or `false`
"""


@dataclass(frozen=True)
class ReviewPlan:
    """What a pair of briefs is about: the files, their commit, and who is asked for what."""

    files: tuple[str, ...]
    commit: str
    provider: str = DEFAULT_PROVIDER
    focus: str = DEFAULT_FOCUS
    answers: str = f"{DEFAULT_QUEUE}/answers"
    check_max_chars: int | None = None
    checker_provider: str | None = None

    @property
    def checked_by(self) -> str:
        """Return the provider of the second brief."""
        return self.checker_provider or self.provider

    @property
    def two_providers(self) -> bool:
        """Say whether the briefs go to different providers, so that each needs its own policy."""
        return self.checked_by != self.provider

    def answer(self, review_id: str) -> str:
        """Return the repository path of the answer that the checker reads."""
        return f"{self.answers}/{review_id}.md"

    def findings_brief(self, review_id: str) -> str:
        """Return the brief that asks a first model for findings."""
        names = " and ".join(filter(None, (
            ", ".join(f"`{name}`" for name in self.files[:-1]), f"`{self.files[-1]}`",
        )))
        subject = json.dumps({"commit": self.commit, "files": list(self.files)}, ensure_ascii=False)
        return f"""\
---
id: {review_id}
provider: {self.provider}
{_SETTINGS}system: |
  You are an independent technical reviewer auditing code correctness and edge cases.
  Cite files as path:line. Mark any claim you could not verify as "cannot verify".
attach:
{_attach_items(self.files)}---
Review {names} for {self.focus}.

End your response with exactly one ```json block (and no text after it) conforming to schema \
`"review-findings/1"`:

- `schema`: `"review-findings/1"`
- `review_id`: `"{review_id}"`
- `reader`: model identifier (non-empty string)
- `subject`: `{subject}`
- `findings`: list of objects, each with:
  - `finding_id`: unique short ID (e.g. `"{review_id}-F1"`)
{_FINDING_FIELDS.format(kind="")}"""

    def checks_brief(self, check_id: str, review_id: str) -> str:
        """Return the brief that asks a second model to check the findings of ``review_id``."""
        limit = "" if self.check_max_chars is None else (
            "# Leaves room for the first answer next to the reviewed files.\n"
            f"attach_max_chars: {self.check_max_chars}\n"
        )
        return f"""\
---
id: {check_id}
provider: {self.checked_by}
{_SETTINGS}{limit}system: |
  You are an independent second reviewer verifying another reviewer's findings against the source files.
  Cite files as path:line. Use "cannot_verify" if the attached files do not let you verify a claim.
attach:
{_attach_items((self.answer(review_id), *self.files))}---
Independently verify every finding in `{review_id}` against the attached source files.

End your response with exactly one ```json block (and no text after it) conforming to schema \
`"review-checks/1"`:

- `schema`: `"review-checks/1"`
- `review_id`: `"{check_id}"`
- `checks_review`: `"{review_id}"` (must match Reviewer A's `review_id`)
- `findings_sha256`: copy the SHA-256 from the attachment header for the exact findings record.
- `subject_commit`: copy `subject.commit` from that record.
- `reader`: model identifier (non-empty string)
- `checks`: list of objects covering each finding ID in `{review_id}`, each with:
  - `finding_id`: matching finding ID from `{review_id}` (e.g. `"{review_id}-F1"`)
  - `verdict`: one of `"agree"`, `"disagree"`, `"cannot_verify"`
  - `reason`: concise justification for the verdict
  - `file_line` (optional): `"path"`, `"path:line"`, `"path:start-end"`, or `"none"`
- `new_findings`: list of any additional issues you discovered (use `[]` if none), where each object has:
  - `finding_id`: unique short ID (e.g. `"{check_id}-N1"`)
{_FINDING_FIELDS.format(kind="new ")}"""

    def policy(self, review_id: str) -> str:
        """Return the policy of the first brief as JSON text; with one provider it serves both."""
        if self.two_providers:
            return _policy_text(self.provider, [*self.files])
        return self.checker_policy(review_id)

    def checker_policy(self, review_id: str) -> str:
        """Return the policy that lets the second brief attach its files at its own provider."""
        return _policy_text(self.checked_by, [*self.files, self.answer(review_id)])


def _policy_text(provider: str, attachments: list[str]) -> str:
    value = {"provider": provider, "attachments": attachments}
    return json.dumps(value, indent=2, ensure_ascii=False) + "\n"


def _attach_items(paths: tuple[str, ...]) -> str:
    """Format front matter list items, quoting every path that is more than plain characters."""
    items = []
    for path in paths:
        if not _PLAIN_ITEM.fullmatch(path):
            escaped = path.replace("\\", "\\\\").replace('"', '\\"')
            path = f'"{escaped}"'
        items.append(f"  - {path}\n")
    return "".join(items)


def _check_name(path: str) -> None:
    """Refuse a path that a brief cannot attach or that a finding could not name."""
    if not path.isprintable():
        raise BriefError(f"the name of this file has characters that a brief cannot hold: {path!r}")
    if ":" in path or not _valid_file_line(path):
        raise BriefError(f"a finding names its place as path:line, which does not work for {path!r}")


def _uncommitted(root: Path, commit: str, path: str, sha256: str) -> str | None:
    """Say how the file on disk differs from ``commit``, or return ``None`` when it does not."""
    committed = _git_file(root, commit, root / path, None)
    if committed is None:
        return f"{path} is not in that commit"
    if sha256_bytes(committed) == sha256:
        return None
    # The bytes may also differ because Git converts them, for example line endings on Windows.
    blob = _git(root, ["rev-parse", "--verify", "--quiet", "--end-of-options", f"{commit}:./{path}"], None)
    if blob is not None and blob == _git(root, ["hash-object", "--", path], None):
        return None
    return f"{path} has changes that are not in that commit"


def _next_number(queue: Path) -> int:
    """Return the number after the highest one that a brief or an answer in ``queue`` uses."""
    used = [0]
    for folder in (queue / "briefs", queue / "answers", queue / "answers" / ".runs"):
        with contextlib.suppress(FileNotFoundError):
            used += [int(m[1]) for name in os.listdir(folder) if (m := _NUMBERED_ID.match(name))]
    return max(used) + 1


@contextlib.contextmanager
def _all_or_nothing() -> Iterator[list[Path]]:
    """Give a list for the files a block creates, and remove those files if the block fails."""
    created: list[Path] = []
    try:
        yield created
    except BaseException:
        for path in created:
            with contextlib.suppress(OSError):
                path.unlink()
        raise


def _create(path: Path, text: str, created: list[Path]) -> None:
    """Write a new file; raise ``FileExistsError`` instead of replacing one or following a link."""
    with open(path, "x", encoding="utf-8", newline="") as handle:
        created.append(path)
        handle.write(text)


def _write_all(
    plan: ReviewPlan, queue: Path, policy_path: Path | None, checker_policy_path: Path | None,
) -> tuple[str, str]:
    """Write both briefs under the next free number, and the policies; return the two brief IDs."""
    briefs = queue / "briefs"
    briefs.mkdir(parents=True, exist_ok=True)
    checked_path(briefs, queue)
    number = _next_number(queue)
    while True:
        review_id, check_id = f"REV-{number:03d}", f"CHK-{number:03d}"
        with _all_or_nothing() as created:
            try:
                _create(briefs / f"{review_id}.md", plan.findings_brief(review_id), created)
                _create(briefs / f"{check_id}.md", plan.checks_brief(check_id, review_id), created)
            except FileExistsError:  # somebody else took this number a moment ago
                for path in created:
                    path.unlink()
                number += 1
                continue
            if policy_path is not None:
                _create(policy_path, plan.policy(review_id), created)
            if checker_policy_path is not None:
                _create(checker_policy_path, plan.checker_policy(review_id), created)
            return review_id, check_id


def _policy_target(path: Path, root: Path) -> Path:
    """Return the absolute path for a new policy, which must be free and outside the repository."""
    if ".." in path.parts:
        raise BriefError(f"give the policy as an absolute path, without '..': {path}")
    target = checked_path(path)
    for tree in (root, _git_toplevel(root)):
        if tree is not None and target.is_relative_to(tree):
            raise BriefError(
                f"the policy must be outside the reviewed repository {tree}, so that a change under "
                f"review cannot approve its own files: {path}"
            )
    if target.exists():
        raise BriefError(f"{target} already exists and is not replaced; name a new file for this policy")
    if not target.parent.is_dir():
        raise BriefError(f"the folder for the policy does not exist: {target.parent}")
    return target


def _plan(
    root: Path, queue: Path, files: list[str], provider_name: str | None, focus: str,
    allow_dirty: bool, secrets: SecretFilter, checker_provider: str | None,
) -> tuple[ReviewPlan, list[str]]:
    """Check the files the way ``brief run`` does; return the plan and what is not committed."""
    # The answers folder gets the same check `brief run` gives it, before anything is written:
    # a symlinked answers folder would make the printed next commands fail at once.
    answers_dir = checked_path(queue / "answers", queue)
    if answers_dir.exists() and not answers_dir.is_dir():
        raise BriefError(f"the answers path is not a folder: {answers_dir}")
    config_path = checked_path(queue / "config.json", queue)
    config = load_config(config_path) if config_path.is_file() else {}
    provider = get_provider(provider_name or config.get("provider", DEFAULT_PROVIDER)).name
    checker = None if checker_provider is None else get_provider(checker_provider).name
    focus = " ".join(focus.split()).rstrip(". ")
    if not focus:
        raise BriefError("--focus needs a text, for example: --focus 'lost updates and race conditions'")
    secrets.check(focus, source="--focus")

    paths = tuple(dict.fromkeys(Path(name).as_posix() for name in files))
    answers = (queue / "answers").relative_to(root).as_posix()
    extra_deny = config.get("extra_deny_attach", ())
    if any(pattern.search(f"{answers}/REV-001.md") for pattern in (DENY_ATTACH, *extra_deny)):
        raise BriefError(f"the second brief could not attach an answer from {answers}; use another --queue")
    for path in (*paths, answers):
        _check_name(path)
    max_chars = config.get("attach_max_chars", 400_000)
    _, records = attachments(
        root, list(paths), max_chars, approved=frozenset(paths), secrets=secrets, extra_deny=extra_deny,
    )

    try:
        commit = _verify_git_ref(root, "HEAD")
    except BriefError:
        raise BriefError(
            f"a review names the commit it is about, and {root} has none; "
            "run this in a Git repository and commit the files first"
        ) from None
    states = [_uncommitted(root, commit, record["path"], record["sha256"]) for record in records]
    dirty = [state for state in states if state]
    if dirty and not allow_dirty:
        raise BriefError(
            f"the review would name commit {commit[:12]}, but {'; '.join(dirty)}. "
            "Commit first, or pass --allow-dirty"
        )
    needed = sum(record["bytes"] for record in records) + ANSWER_ROOM
    return ReviewPlan(
        files=paths, commit=commit, provider=provider, focus=focus, answers=answers,
        check_max_chars=max_chars + ANSWER_ROOM if needed > max_chars else None,
        checker_provider=checker,
    ), dirty


def _check_policy_places(plan: ReviewPlan, first: Path | None, second: Path | None) -> None:
    """Refuse policy options that do not fit the number of providers."""
    if second is not None and not plan.two_providers:
        raise BriefError(
            "--checker-policy needs a --checker-provider that differs from the first provider; "
            "with one provider the file of --policy serves both briefs"
        )
    if plan.two_providers and (first is None) != (second is None):
        raise BriefError(
            "a policy is for one provider, so two providers need two files: "
            "give both --policy and --checker-policy, or neither"
        )
    if first is not None and first == second:
        raise BriefError("--policy and --checker-policy must name two different files")


def _next_steps(
    root: str, queue: str, policies: tuple[str, str], review_id: str, check_id: str,
) -> str:
    """Return the three commands that go from the briefs to the triage report."""
    where = [] if root == "." else ["--root", root]
    if queue != DEFAULT_QUEUE:
        where += ["--queue", queue]
    options = "".join(f" {shlex.quote(word)}" for word in where)
    answers = shlex.quote((Path(root) / queue / "answers").as_posix())
    lines = [
        f"  review-ledger brief run{options} --only {brief_id} --policy {policy} --model <{which} model>"
        for brief_id, policy, which in zip(
            (review_id, check_id), policies, ("first", "second"), strict=True
        )
    ]
    return "\n".join([*lines, f"  review-ledger triage scan {answers} --generated --write"])


def _policy_lines(path: Path | None, text: str, what: str, names: str) -> list[str]:
    """Return the output lines about one policy: where it was written, or the policy itself."""
    if path is not None:
        return [f"wrote {path} (approves {names})"]
    return ["", f"Policy that approves {what}. Save it outside the repository:", "", text]


def _place(path: Path | None, placeholder: str) -> str:
    return placeholder if path is None else shlex.quote(str(path))


def new_review(
    files: list[str],
    *,
    root: Path = Path("."),
    queue_rel: str = DEFAULT_QUEUE,
    policy_path: Path | None = None,
    provider_name: str | None = None,
    focus: str = DEFAULT_FOCUS,
    allow_dirty: bool = False,
    checker_provider: str | None = None,
    checker_policy_path: Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> int:
    """Write the briefs for a review of ``files`` (paths below ``root``) and print the next commands.

    Returns ``0`` when they were written, or ``2`` when nothing was.
    """
    env = os.environ if environ is None else environ
    secrets = SecretFilter(env)

    try:
        resolved = checked_path(root)
        if not resolved.is_dir():
            raise BriefError(f"root directory does not exist: {root}")
        queue = checked_path(resolved / queue_rel, resolved)
        target, checker_target = (
            None if path is None else _policy_target(path, resolved)
            for path in (policy_path, checker_policy_path)
        )
        plan, dirty = _plan(
            resolved, queue, files, provider_name, focus, allow_dirty, secrets, checker_provider,
        )
        _check_policy_places(plan, target, checker_target)
        review_id, check_id = _write_all(plan, queue, target, checker_target)
    except (BriefError, OSError, ValueError) as exc:
        report_error(f"{exc}. Nothing was written", environ=env)
        return 2

    out = [f"note: the briefs name commit {plan.commit[:12]}, but {state}" for state in dirty]
    out += [f"wrote {(root / queue_rel / 'briefs' / name).as_posix()}.md" for name in (review_id, check_id)]
    names = ", ".join(plan.files)
    with_answer = f"{names} and the answer to {review_id}"
    if plan.two_providers:
        first = _policy_lines(target, plan.policy(review_id), f"what {review_id} attaches", names)
        second = _policy_lines(
            checker_target, plan.checker_policy(review_id), f"what {check_id} attaches", with_answer,
        )
        out += first + second
        places = (_place(target, "<first policy file>"), _place(checker_target, "<second policy file>"))
    else:
        out += _policy_lines(target, plan.policy(review_id), "what these briefs attach", with_answer)
        places = (_place(target, "<policy file>"),) * 2
    if target is not None:
        out.append("")
    keys = dict.fromkeys(get_provider(name).api_key_env for name in (plan.provider, plan.checked_by))
    out += [
        f"Next, with {' and '.join(keys)} set and a different model for each brief:",
        _next_steps(str(root), queue_rel, places, review_id, check_id),
    ]
    print(terminal_text(secrets.text("\n".join(out)), keep="\n"))
    return 0


def register_subparser(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Attach the ``new`` subcommand to a ``brief`` argument parser."""
    p_new = subparsers.add_parser(
        "new",
        help="write both briefs and the policy for a review of your files (offline)",
        description="Write the two briefs of a review and the policy that approves its files. Sends nothing.",
    )
    p_new.add_argument("files", nargs="+", metavar="FILE", help="file to review, relative to --root")
    p_new.add_argument("--root", type=Path, default=Path("."), help="repository checkout root (default: .)")
    p_new.add_argument(
        "--queue",
        default=DEFAULT_QUEUE,
        help=f"queue directory relative to --root (default: {DEFAULT_QUEUE})",
    )
    p_new.add_argument(
        "--policy",
        type=Path,
        help="write the policy to this new file outside the repository (default: print it)",
    )
    p_new.add_argument(
        "--focus", default=DEFAULT_FOCUS, metavar="TEXT", help=f"what to look for (default: {DEFAULT_FOCUS})",
    )
    p_new.add_argument(
        "--provider",
        help="provider of both briefs, or of the first one with --checker-provider "
        f"(default: from config.json, or {DEFAULT_PROVIDER})",
    )
    p_new.add_argument(
        "--checker-provider", metavar="PROVIDER",
        help="provider of the second brief, so that a model of another company checks the first one",
    )
    p_new.add_argument(
        "--checker-policy", type=Path, metavar="POLICY",
        help="with two providers: write the policy of the second brief to this new file",
    )
    p_new.add_argument(
        "--allow-dirty", action="store_true",
        help="accept files that differ from the commit that the briefs name",
    )


def dispatch(args: argparse.Namespace) -> int:
    """Execute a parsed ``brief new`` command."""
    return new_review(
        args.files,
        root=args.root,
        queue_rel=args.queue,
        policy_path=args.policy,
        provider_name=args.provider,
        focus=args.focus,
        allow_dirty=args.allow_dirty,
        checker_provider=args.checker_provider,
        checker_policy_path=args.checker_policy,
    )
