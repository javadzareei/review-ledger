# GitHub

## Export to GitHub Code Scanning

```bash
review-ledger triage triage examples/records/REV-001.findings.md examples/records/CHK-001.checks.md --sarif review.sarif
```

`--sarif FILE` writes a SARIF 2.1.0 file alongside any `--json` or `--md` output. Markdown still
prints unless you use `--md`. Nothing is uploaded. Review the claims before sharing the file.

Each original and checker-added finding appears once, including disagreements. The rule ID is
`review-ledger/<finding verdict>`; critical/high map to `error`, medium to `warning`, and low/info
to `note`. The message includes the check status; result properties retain the finding ID, severity
and escalation reasons. Repository-relative paths preserve line numbers and inclusive ranges.
`none`, absolute paths and parent traversal produce results without a source location, so they
cannot be annotated inline. The example records refer to fictional source files.

## Import findings from SARIF

Import a local SARIF 2.1.0 report without calling a provider:

```bash
review-ledger triage import codeql.sarif --id REV-012 --commit 4f2c1ab -o REV-012.findings.json
review-ledger triage check REV-012.findings.json
```

Use `--run 1` (or another 1-based index) when the report has multiple runs,
`--file PATH` to add subject files and `--reader NAME` to override the tool name.
When available, version-control provenance supplies the commit. Suppressed and
non-finding results are skipped; absolute or unsafe paths are not imported.

## Import review comments of a pull request

New in 0.6.0: the comments that another reviewer left on a pull request become a findings record.

```bash
gh api repos/OWNER/REPO/pulls/42/comments --paginate > comments.json
review-ledger triage import-comments comments.json --id REV-042 --author "coderabbitai[bot]" -o REV-042.findings.json
review-ledger triage check REV-042.findings.json
```

`triage import-comments` reads the saved paged output of `gh api .../pulls/N/comments --paginate` —
either a single JSON list or several concatenated lists, one per page — and writes one
`review-findings/1` record. Each finding is one comment classified by the rules on the issue:
`finding_id` is `C` plus the comment's `id`, `file_line` is the path with `original_start_line` and
`original_line` (the path alone for a whole-file comment), `claim` is the comment text with
HTML comments and `<details>` blocks removed and whitespace shortened, and `patch` is the first
`suggestion` block (else `null`). Replies are not findings; they are counted in the summary line.
Without `--author` the comments must come from one author; without `--commit` they must come from
one commit. `--severity` sets every finding's severity (default `medium`), and `--commit` picks one
commit when the file spans more than one. An existing output file is never overwritten.

## Summary comment on a pull request

```bash
review-ledger triage triage REV.findings.md CHK.checks.md --json triage.json --md triage.md
review-ledger triage comment triage.json --pr 42 --ledger-url https://github.com/OWNER/REPO/tree/main/reviews
```

New in 0.4.0. `triage comment` reads one or more reports written by `triage triage --json` and posts one comment on
the pull request: counts per severity, how many findings were accepted and escalated, the escalated
findings in a short table, and the ledger link. The comment starts with a hidden line
`<!-- review-ledger:summary key=default -->`. The next run looks for a comment with that line written
by `--comment-author` (default `github-actions[bot]`) and edits it, so the pull request keeps one
summary. `--key NAME` keeps a second summary apart.

It needs `GITHUB_TOKEN` with `pull-requests: write` and nothing else; `GITHUB_REPOSITORY` and
`GITHUB_API_URL` come from Actions, or pass `--repo` and `--api-url`. Only the triage reports are read,
never records, briefs or attached files. Model text is redacted, cut to one line, shortened and put
in a code span, so it cannot add mentions, issue links, HTML, links, emoji or images. Long runs list the first 50 escalated findings and say how
many more there are. `--dry-run` prints the comment and sends nothing. On a pull request from a fork
the token is read-only: the command posts nothing and exits `3`.
[examples/workflows/review-comment.yml](https://github.com/javadzareei/review-ledger/blob/main/examples/workflows/review-comment.yml) runs it for pull
requests from branches of the same repository only.

