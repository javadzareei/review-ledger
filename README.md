# review-ledger

[![PyPI](https://img.shields.io/pypi/v/review-ledger)](https://pypi.org/project/review-ledger/)
[![Python](https://img.shields.io/pypi/pyversions/review-ledger)](https://pypi.org/project/review-ledger/)
[![CI](https://github.com/javadzareei/review-ledger/actions/workflows/ci.yml/badge.svg)](https://github.com/javadzareei/review-ledger/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](https://github.com/javadzareei/review-ledger/blob/main/LICENSE)

**Two LLMs review your code and check each other. You read only what still needs a person.**

![Terminal recording: review-ledger triages the example review offline and lists the four findings a person must read](https://raw.githubusercontent.com/javadzareei/review-ledger/main/docs/demo/quickstart.gif)

<sub>A real run of the offline quick start, on made-up data.</sub>

One AI review is cheap but often wrong, and reading every line of every answer defeats the point.
`review-ledger` sends a review brief to one model, has a second model check each finding against the
same source files, and prints a short triage of what a human must look at. Every brief, attachment and
answer is stored in Git with SHA-256 hashes, so you can show later exactly what was reviewed and said.

Here is the triage for a sample review (4 findings, 1 new finding from the checker):

| Id | Severity | Claim | Checker | Why you see it |
| --- | --- | --- | --- | --- |
| REV-001-F1 | high | Retry loop ignores Retry-After header on 503 | disagree | reviewers disagree |
| REV-001-F2 | low | Default timeout comment says 30s, code uses 60s | agree | random spot-check |
| REV-001-F4 | info | Public API change needs a minor version bump | agree | marked decision-relevant |
| CHK-001-N1 | medium | No upper bound on backoff when Retry-After exceeds the run budget | new | raised by the checker |

The accepted and unverifiable findings are listed separately below the escalated ones. The triage part
runs offline; sending briefs needs a Gemini or xAI (Grok) API key today. More providers are open as
[help wanted](https://github.com/javadzareei/review-ledger/labels/help%20wanted) issues.

Python 3.11+, standard library only at runtime: `pip install review-ledger`.

## How it works

Instead of trusting one AI review or reading every line of every model response, `review-ledger` splits review into a reproducible two-pass workflow stored in Git:

1. **Reviewer A finds issues.** You queue a Markdown review request (**brief**) with attached source files; `review-ledger` sends it to an LLM, stores the raw provider response and rendered Markdown under `<queue>/answers/`, and records SHA-256 hashes of the brief, attached files, and stored response. Reviewer A outputs a structured JSON list of issues (`review-findings/1`).
2. **Reviewer B verifies each issue.** A second model independently checks Reviewer A's claims against the same source files and emits a structured JSON verification record (`review-checks/1`).
3. **Triage filters what a human must read.** `review-ledger triage` pairs the two records and surfaces only disagreements, unchecked items, critical and high findings even when both models agree, unverifiable claims from medium up, decision-relevant items, new findings raised by Reviewer B, and a **deterministic SHA-256-seeded random spot-check** of the findings that would otherwise be accepted (repeatable audit sampling that uses the SHA-256 hash of the findings file to pick the same subset of findings every time for human inspection).

## What it does

1. **Brief runner (`review-ledger brief`)**
   - Writes the two briefs of a review and its attachment policy from file names (`brief new`), offline.
   - Queues Markdown review prompt files (**briefs**) with a `---`-delimited metadata header (**front matter**) under `<queue>/briefs/<ID>.md` (default queue `reviews/queue`). Any unanswered brief waiting in `<queue>/briefs/` (no matching `<queue>/answers/<ID>.md`) is a **due brief**.
   - Attaches listed repository files with 1-based line numbers and SHA-256 provenance while blocking path traversal (`..`), symbolic links, non-UTF-8 files, and sensitive path patterns (case-insensitive `.env`, `secrets/`, `*.key`, `*.pem`, and `.git` directories or worktree/submodule pointer files).
   - Sends due briefs through a pluggable provider transport (Gemini REST and Grok/xAI Responses API included) with model fallback chains, a **wall-clock run budget** (overall time limit for a `brief run` invocation, default `40` minutes), **Git-ref deduplication (`--skip-same-as`)** (verifies the ref exists and compares fingerprints of the brief bytes, attachment bytes, and effective provider settings against a resolved Git revision such as `origin/main`, where a file that Git calls unchanged counts as the same, so a checkout with `core.autocrlf` line endings still matches), advisory queue locking to prevent duplicate sends across concurrent runs, and exit code `3` when time runs out or the API stays overloaded (`"service_busy": true` in `<ID>.failed.json`).
   - Stores each answer-mode provider attempt under `<queue>/answers/.runs/<ID>/<fingerprint>/`. A manifest binds the winning raw response and rendered Markdown. An interrupted render can resume from the stored response.
   - Supports a capability `probe` mode to list accessible models and test plain text and code-execution support.

2. **Structured triage (`review-ledger triage`)**
   - Validates structured JSON findings (`review-findings/1`) from Reviewer A and verification checks (`review-checks/1`) from Reviewer B, whether stored in Markdown records or bare `.json` files.
   - Separates **Escalated** items, **Accepted** items (agreed by both reviewers and not escalated), and **Unverified (not escalated)** items (so low-severity `cannot_verify` claims are never mislabelled as accepted).
   - Binds checker verdicts to the exact findings file SHA-256 and its subject revision. Use `--legacy` to read historical unbound checks explicitly.
   - Keeps what a person decided about each finding (`review-decisions/1`), so that you can look up later which finding was right.
   - Tolerates immutable malformed historical records via an allowlist keyed by normalized path and exact SHA-256, kept outside the reviewed repository and passed with `--known PATH`.

## Requirements

- **Python 3.11+** (no third-party runtime dependencies).
- **`git`** on `PATH` (required for `--skip-same-as` deduplication, `--revision` runs, and the GitHub Actions workflow templates).
- **On Windows**, put these two lines into the `.gitattributes` file of the repository you review, commit them, and
  clone the repository again, because files that are already on disk keep their old line endings:

  ```
  * text=auto eol=lf
  reviews/** -text
  ```

  Before you commit the two lines, run `git add --renormalize reviews`. If `git status` then lists records, their line
  endings on disk differ from the stored ones, and only one version matches the other records. Run
  `review-ledger triage triage FINDINGS CHECKS` on the pair: if it works, commit the files as they are, otherwise take
  the stored ones back with `git checkout HEAD -- FILE`.

  Git for Windows changes line endings on checkout by default. Changed bytes have another SHA-256, so records stop
  matching each other. `reviews/` stands for the folder that holds
  your queue and your records: Git then leaves their bytes alone, also when a file was saved with Windows line endings.

## Installation

```bash
pip install review-ledger
```

The offline quickstart below uses the example records in the repository, so clone it as well:

```bash
git clone https://github.com/javadzareei/review-ledger.git
cd review-ledger
```

To work on `review-ledger` itself, see [CONTRIBUTING.md](https://github.com/javadzareei/review-ledger/blob/main/CONTRIBUTING.md) for the editable install.

## Quickstart

### 1. Validate and triage the example records (offline, no API key needed)

From the cloned repository root:

```bash
# Pair findings (first) with checks (second) and print a Markdown triage report
review-ledger triage triage examples/records/REV-001.findings.md examples/records/CHK-001.checks.md

# Validate schema conformance of one or more findings/checks records
review-ledger triage check examples/records/REV-001.findings.md examples/records/CHK-001.checks.md

# Recursively scan a directory, validate records, and pair checks with findings
review-ledger triage scan examples/records

# Strictly validate a single expected answer (block count, trailing text, review ID, and commit prefix)
review-ledger triage answer examples/records/REV-001.findings.md --id REV-001 --commit a1b2c3d
```

The first command prints this report (also saved at [`examples/answers/CHK-001.triage.md`](https://github.com/javadzareei/review-ledger/blob/main/examples/answers/CHK-001.triage.md)). The records are examples and the source files they name do not exist:

```markdown
# Triage of REV-001 checked by CHK-001

- Findings: reviewer-a, record SHA-256 `d285e9e028637d61ea915363f47ed641b835d045d1bb9b9e9076483a4e02386d`; subject src/service.py, src/config.py at a1b2c3d4e5f60718293a
- Checks: reviewer-b, record SHA-256 `ce488e582b375e6538fc6cd9344441372d8f4ddfe224bd1cca81d9198a23c2d4`
- 4 findings: 0 accepted (both readers agree; not verified), 1 disputed, 1 not verifiable, 0 unchecked; 1 new from the checker. Escalated: 4.
- Random spot-check: finding 2 of 4

## Escalated

| Id | Severity | Where | Claim | Check | Checker's reason | Why |
| --- | --- | --- | --- | --- | --- | --- |
| REV-001-F1 | high | src/service.py:42 | Retry loop ignores Retry-After header when status is 503 | disagree | Line 42 already passes retry_after from 503 payloads into sleep() | disagreement |
| REV-001-F2 | low | src/config.py:18 | Default timeout comment says 30s while code uses 60s | agree | Confirmed mismatch between comment and constant on line 18 | random spot-check |
| REV-001-F4 | info | none | Public API changes require a minor version bump | agree | Matches semantic versioning policy | decision relevant |
| CHK-001-N1 | medium | src/service.py:67 | Missing upper bound on backoff delay when Retry-After exceeds run budget | new | | new finding of the checker |

## Accepted

| Id | Severity | Where | Claim |
| --- | --- | --- | --- |

## Unverified (not escalated)

| Id | Severity | Where | Claim | Check | Checker's reason |
| --- | --- | --- | --- | --- | --- |
| REV-001-F3 | low | src/service.py:90-105 | Connection pool metrics are only emitted in verbose mode | cannot_verify | Metrics sink module was not attached to this verification brief |
```

**How to read it:** the rows under `Escalated` are for you, and the last column says why. `Accepted` rows are findings on
which both models agree; nobody has verified them. `Unverified` rows are minor claims the checker could not check. The
sample is small, so most of it is escalated. In a longer review, agreed medium, low and info findings that the spot-check does not draw move
to `Accepted`, and that is the reading you save.

> Note: `accepted` counts only `agree` findings that were **not** escalated. This sample has two `agree` verdicts and both go to a person: `REV-001-F4` because `decision_relevant` is `true`, and `REV-001-F2` because the spot-check drew it as the only finding that would otherwise be accepted. So the 4 findings split into `0` accepted, `1` disputed, `1` not verifiable, `0` unchecked, and `2` agreed-but-escalated (`4` escalated in total, including the checker's new finding `CHK-001-N1`). With more agreed findings, those the spot-check does not draw are listed under `Accepted`.

**Why `triage triage`, and how the commands differ:**
- `review-ledger` groups subcommands under `brief` and `triage`, so `review-ledger triage triage <findings> <checks>` invokes the `triage` pairing subcommand inside the `triage` command group (not a typo).
- `triage check` validates that one or more files conform to `review-findings/1`, `review-checks/1` or `review-decisions/1` (for Markdown files with multiple schema blocks, it checks the last one).
- `triage answer` is stricter: for Markdown records it requires **exactly one** schema block with **no non-whitespace text after it**, and it verifies `--id` (and optionally `--commit`, a >= 7-character hex prefix of `subject.commit` for findings records).

### 2. Let a first model review a file (requires an API key)

You need a Gemini API key from [Google AI Studio](https://aistudio.google.com/apikey), or an xAI key (see [Providers](#providers)).
Read [Cost, provider terms, and security](#cost-provider-terms-and-security) before you send your own code. This example
sends one public file, `review_ledger/triage.py` from this repository (about 63 kB).

Copy the example brief into the queue and fill in the commit under review:

```bash
mkdir -p reviews/queue/briefs
cp examples/briefs/REV-001.md reviews/queue/briefs/REV-001.md

# Replace the <git-sha> placeholder with your repository's current HEAD commit
python -c '
from pathlib import Path
import subprocess
sha = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
p = Path("reviews/queue/briefs/REV-001.md")
p.write_text(p.read_text(encoding="utf-8").replace("<git-sha>", sha), encoding="utf-8")
'
```

Create an allowlist outside the reviewed repository. Only the files it names can be sent, and without it nothing is attached.
Then set your API key and model, and send the brief:

```bash
policy="$(mktemp)"
printf '%s\n' '{"provider":"gemini","attachments":["review_ledger/triage.py"]}' > "$policy"

export GEMINI_API_KEY="your-api-key"
export REVIEW_LEDGER_MODEL="gemini-3.8-flash"

# Send the briefs waiting in reviews/queue/briefs/
review-ledger brief run --policy "$policy"

# Read the answer
cat reviews/queue/answers/REV-001.md
```

### 3. Let a second model check the findings, and read the triage

The second brief attaches the first answer and the same source file. Stay in the same terminal, so that `$policy` and the key are still set:

```bash
cp examples/briefs/CHK-001.md reviews/queue/briefs/CHK-001.md

# Approve both files that this brief attaches
printf '%s\n' '{"provider":"gemini","attachments":["review_ledger/triage.py","reviews/queue/answers/REV-001.md"]}' > "$policy"

# Name another model than in step 2, or the first model checks its own work
review-ledger brief run --only CHK-001 --policy "$policy" --model "gemini-3.6-flash"

# Pair the two answers and write the triage report
review-ledger triage scan reviews/queue/answers --generated --write
cat reviews/queue/answers/CHK-001.triage.md
```

Any two models work. `review-ledger brief probe` lists the ones your key can use. A model from another company may be a
more independent checker. For Grok, set `provider: grok` in `CHK-001.md` and in the policy, set `XAI_API_KEY`, and name a
Grok model with `--model`.

### 4. Review your own code

`brief new` writes both briefs and the policy from your file names. It works offline and needs no clone of this repository.
It is new in 0.3.0; if your version is older, run `pip install --upgrade review-ledger` first.

Commit your files first, then run this from the root of your repository, with your own file names:

```bash
review-ledger brief new src/cart.py src/tax.py --policy ~/cart-review.json

# With the API key from step 2: send the first brief, then the second one to another model
review-ledger brief run --only REV-001 --policy ~/cart-review.json --model "gemini-3.8-flash"
review-ledger brief run --only CHK-001 --policy ~/cart-review.json --model "gemini-3.6-flash"

review-ledger triage scan reviews/queue/answers --generated --write
cat reviews/queue/answers/CHK-001.triage.md
```

- **Send `REV-001` first**, because `CHK-001` attaches its answer. Read that answer before you send it to the second model.
- **What to look for:** `--focus "lost updates and race conditions"` replaces the default question. You can also edit the briefs.
- **The policy** approves exactly these files and the first answer. It never goes into the repository, and an existing file is
  not replaced. Without `--policy` the command prints it, so that you can save it yourself.
- **Two companies** (new in 0.6.0): a model of another company is less likely to share the first one's blind spots, so its
  agreement says more.
  `--checker-provider grok` sends the second brief there, with a policy file of its own:

  ```bash
  review-ledger brief new src/cart.py --checker-provider grok \
    --policy ~/cart-review.json --checker-policy ~/cart-check.json
  ```

  The command prints the two runs with the right file for each. You need both API keys.
- **The commit:** the briefs name the current commit, so files with changes that are not committed are refused.
  `--allow-dirty` accepts them.
- **The next review** gets the next free number, here `REV-002` and `CHK-002`. No brief or answer is ever replaced.

### More about brief runs

For reproducible review, commit the prepared brief and reviewed files, then pass
`--revision "$(git rev-parse HEAD)"` to read their committed bytes. The policy stays outside Git.
With `--revision`, inputs come from the commit but answers are still written to the working tree,
under `<queue>/answers/` unless you pass `--output-dir`. Answers written there are not part of the
reviewed revision until you commit them; use `--output-dir` to keep them in a separate directory you trust.

**Model precedence:** No model identifier is hard-coded. `review-ledger` resolves the model in strict order: (1) `model:` in brief front matter, (2) `--model` on the CLI, (3) `model` in `<queue>/config.json`, (4) `REVIEW_LEDGER_MODEL`, (5) the provider's model env var (`GEMINI_MODEL` for Gemini, `XAI_MODEL` for Grok). `examples/briefs/REV-001.md` leaves `model:` commented out so `REVIEW_LEDGER_MODEL` takes effect; if you uncomment `model:` inside a brief, it overrides `--model`, `config.json`, and `REVIEW_LEDGER_MODEL`.

**Where results are written:**
- `reviews/queue/answers/REV-001.md` — rendered Markdown with YAML-compatible provenance front matter (`brief_sha256`, `response_json_sha256`, attached file hashes, model version, token usage, attempts). See [`examples/answers/REV-001.md`](https://github.com/javadzareei/review-ledger/blob/main/examples/answers/REV-001.md) for a complete sample.
- `reviews/queue/answers/REV-001.response.json` — the winning attempt’s raw API response chunks (including thought parts or encrypted reasoning omitted from the Markdown view).
- `reviews/queue/answers/REV-001.failed.json` — written on failure with error details, attempt log, and any partial/empty responses; automatically deleted once a later run succeeds. The individual attempts remain in `answers/.runs/`.

**What ties the two records together:** the checks record copies the SHA-256 of the exact findings file from its attachment header into `findings_sha256`, and the findings' `subject.commit` into `subject_commit`. `triage` refuses a pair that does not match.

**Keep what you decided** (new in 0.5.0): after you have read a finding, write down whether it was right.

```bash
review-ledger triage decide reviews/queue/answers/REV-001.md REV-001-F1 accepted --by Ada --evidence a1b2c3d
review-ledger triage decide reviews/queue/answers/REV-001.md REV-001-F2 rejected --by Ada --reason "The caller already checks this"
```

This adds to `REV-001.decisions.json` beside the answer; commit that file too. If you change your mind, decide again: nothing is
overwritten, and the newest decision counts. `triage scan` refuses the decisions if the answer they belong to has changed.
[The format and its reasons](https://github.com/javadzareei/review-ledger/blob/main/docs/DESIGN.md#decisions-of-a-person-review-decisions1)
are in the design notes, and [`examples/records/REV-001.decisions.json`](https://github.com/javadzareei/review-ledger/blob/main/examples/records/REV-001.decisions.json) is a small example.

**How often was each reviewer right?** (new in 0.6.0)

```bash
review-ledger triage accuracy reviews/queue/answers
```

This prints one line per reviewer: how many findings were accepted, rejected, duplicates or still undecided, and the share that
was right among the decided ones, with a 95 % range, because 3 of 4 and 75 of 100 are not the same evidence. It says nothing about
faults that nobody found. Keep one decision record for each findings file: when two of them disagree, the longer one
counts, and a line under the table says how many were left out.

**Probing available models:**

```bash
# Gemini: requires only GEMINI_API_KEY (does NOT need REVIEW_LEDGER_MODEL)
review-ledger brief probe

# Grok (xAI): requires only XAI_API_KEY
review-ledger brief probe --provider grok

# Read the probe results as JSON without saving files
review-ledger brief probe --json | jq .probes
```

`brief probe` lists models accessible to the active provider's API key (up to 8 candidate text models, plus any `--extra-model` IDs first), sends each a tiny plain-text check and a code-execution check, and prints a Markdown summary table to stdout (pass `--out-dir DIR` to also write `<id>.md` and `<id>.response.json`). Use `--id ID` with `--out-dir` to name these files. To run a probe through the Git queue and commit the results under `<queue>/answers/`, queue a brief with `mode: probe` instead (see [`examples/briefs/PROBE-001.md`](https://github.com/javadzareei/review-ledger/blob/main/examples/briefs/PROBE-001.md)).

On success, `--json` replaces the table on stdout with one JSON object. It contains the provider name (`provider`), timestamp (`probed_at`), the models returned by the provider (`models_listed`) and the per-model results (`probes`). No files are written unless you also specify `--out-dir`. In that case stdout matches the redacted `<id>.response.json` file.

## Providers

| Provider | Endpoint | API key env var | Default model env var | Terms |
|---|---|---|---|---|
| `gemini` | `https://generativelanguage.googleapis.com/v1beta` (`generateContent` / `streamGenerateContent`) | `GEMINI_API_KEY` | `GEMINI_MODEL` | [Gemini API Terms](https://ai.google.dev/gemini-api/terms) |
| `grok` | `https://api.x.ai/v1/responses` (`GET /v1/models` for `probe`) | `XAI_API_KEY` | `XAI_MODEL` | [xAI Enterprise Terms](https://x.ai/legal/terms-of-service-enterprise) |

- **Shared model env var:** `REVIEW_LEDGER_MODEL` applies to whichever provider is active (and takes precedence over `GEMINI_MODEL` and `XAI_MODEL`).
- **Grok (`grok`) notes:** Uses the xAI Responses API (`POST /v1/responses`) with `Authorization: Bearer <XAI_API_KEY>` and `"store": false` (stateless single-turn briefs). Renders any returned reasoning summary under `## Reasoning summary` before the answer body (omitting `encrypted_content`, which stays in `<ID>.response.json`), and maps `usage` tokens plus `cost_in_usd_ticks` (`cost_usd`) into the answer metadata.
- **Verification scope:** A weekly [workflow](https://github.com/javadzareei/review-ledger/actions/workflows/live-provider.yml) runs the quickstart against the live Gemini API. The `grok` provider is tested offline with synthetic fixtures only, and has not been tested against the live xAI API in this repository.

## Sample rendered answer

When `brief run` succeeds, `<queue>/answers/<ID>.md` starts with a provenance header followed by the rendered response body (full example in [`examples/answers/REV-001.md`](https://github.com/javadzareei/review-ledger/blob/main/examples/answers/REV-001.md)):

```markdown
---
brief: "briefs/REV-001.md"
brief_sha256: "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
provider: "gemini"
model_requested: "gemini-2.5-flash"
model_version: "gemini-2.5-flash-001"
answered_at: "2026-01-15T12:00:00Z"
finish_reason: "STOP"
tools: ["codeExecution"]
attached: [{"path": "src/service.py", "sha256": "1111...", "bytes": 2410}]
response_json_sha256: "3333..."
transport: "one piece"
chunks: 1
---
Rendered from the JSON file next to this one, which is the record: ...
```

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

## CLI reference

Run `review-ledger --version` to print the installed version, or pass `-h` to any subcommand.

| Command | Purpose | Key flags and defaults |
|---|---|---|
| `review-ledger brief new FILE...` | Write both briefs and the policy for a review of these files; sends nothing | `--root .`, `--queue reviews/queue`, `--policy PATH` (a new file outside the repository; printed without it), `--focus TEXT`, `--provider gemini\|grok` (default: from `config.json`, or `gemini`), `--checker-provider gemini\|grok` (default: the same) with `--checker-policy PATH`, `--allow-dirty` |
| `review-ledger brief run` | Send unanswered briefs in `<queue>/briefs/` | `--root .`, `--queue reviews/queue`, `--max 3`, `--only ID`, `--skip-same-as REF`, `--budget-minutes 40`, `--max-tokens-per-run N`, `--max-cost-usd USD`, `--provider gemini\|grok`, `--model ID`, `--config PATH`, `--policy PATH`, `--revision REF`, `--output-dir PATH` |
| `review-ledger brief probe` | List accessible models and test text + code execution (needs only the provider's API key) | `--provider gemini\|grok` (default `gemini`), `--extra-model ID` (repeatable), `--budget-minutes 40`, `--out-dir DIR`, `--id ID`, `--json` |
| `review-ledger triage check PATH...` | Validate one or more Markdown or `.json` records | Positional `paths` (`review-findings/1`, `review-checks/1` or, as `.json`, `review-decisions/1`) |
| `review-ledger triage decide FINDINGS FINDING_ID DECISION` | Add what a person decided about one finding to the decision record; `DECISION` is `accepted`, `wont_fix`, `rejected`, `duplicate` or `undecided` | `--by NAME` (required), `--reason TEXT` (needed for `rejected` and `wont_fix`), `--duplicate-of ID` (needed for `duplicate`), `--evidence COMMIT_OR_LINK`, `-o` / `--out FILE` (default `<review_id>.decisions.json` beside the findings) |
| `review-ledger triage extract PATH -o FILE` | Extract the validated JSON object from a record | `-o` / `--out FILE` (required) |
| `review-ledger triage triage FINDINGS CHECKS` | Pair findings (first) with checks (second) and render triage report | `--md FILE` (suppresses stdout), `--json FILE`, `--sarif FILE`, `--escalate-severities critical,high,medium`, `--sample-size 1` |
| `review-ledger triage scan DIR...` | Scan directories, validate records, and pair checks and decisions with findings (pass answer/record dirs such as `reviews/queue/answers` or `examples/records`, not a parent dir mixing briefs or duplicate copies) | `--write` (writes `<checks-stem>.triage.md` beside checks; errors on filename collisions), `--known PATH` (allowlist kept outside the reviewed repository; none by default), `--summary-json PATH` (writes counts of validated records, paired triages, escalated items, known-invalid matches and errors as JSON; same containment and no-link checks as the Markdown reports; written even when records are invalid, not when the scan itself fails), `--escalate-severities critical,high,medium`, `--sample-size 1`; exits `1` on nonexistent/non-directory paths or invalid records |
| `review-ledger triage answer PATH --id ID` | Strictly validate one expected answer (single last-in-file block for Markdown) | `--id ID` (required), `--commit SHA` (optional >= 7-char hex prefix for findings) |
| `review-ledger triage comment REPORT...` | Post one summary comment of triage JSON reports on a pull request, and edit it on later runs | `--pr N` (required to post), `--ledger-url URL`, `--key default`, `--comment-author github-actions[bot]`, `--repo OWNER/NAME`, `--api-url URL`, `--dry-run` (prints, sends nothing); needs `GITHUB_TOKEN`; exits `3` when the token may not comment |
| `review-ledger triage import REPORT.SARIF --id ID -o FILE` | Import SARIF 2.1.0 into a findings record | `--reader NAME`, `--commit SHA`, `--file PATH`, `--run N` (1-based) |
| `review-ledger triage accuracy DIR` | Show how often each reviewer was right, from the decisions recorded below a folder | `--md PATH`, `--json PATH` (write the result there instead of printing it) |
| `review-ledger triage import-comments COMMENTS.JSON --id ID -o FILE` | Import the review comments of a pull request into a `review-findings/1` record | `--author NAME`, `--commit SHA`, `--severity critical\|high\|medium\|low\|info` (default `medium`) |
| `review-ledger triage schema` | Print JSON Schema Draft 2020-12 definitions for `review-findings/1`, `review-checks/1` and `review-decisions/1` | `--schema all\|findings\|checks\|decisions` (default `all`), `--legacy` (optional unbound checks schema) |

## Configuration (`<queue>/config.json`)

If `<queue>/config.json` exists (or `--config PATH` is passed to `brief run`), `review-ledger brief run` loads queue-wide defaults from it.

Gemini example ([`examples/config.json`](https://github.com/javadzareei/review-ledger/blob/main/examples/config.json)):

```json
{
  "provider": "gemini",
  "model": "gemini-3.8-flash",
  "fallback": [
    "gemini-3.5-flash-lite"
  ],
  "attach_max_chars": 400000,
  "system": "You are an independent technical reviewer. Answer only the task in the prompt."
}
```

Grok (xAI) example ([`examples/config.grok.json`](https://github.com/javadzareei/review-ledger/blob/main/examples/config.grok.json)):

```json
{
  "provider": "grok",
  "model": "grok-4.7",
  "fallback": [
    "grok-4.6"
  ],
  "attach_max_chars": 400000,
  "system": "You are an independent technical reviewer. Answer only the task in the prompt."
}
```

| Key | Type | Default | Precedence |
|---|---|---|---|
| `provider` | string | `"gemini"` | Brief `provider:` > `--provider` > `config.json` > `"gemini"` |
| `model` | string | *(none)* | Brief `model:` > `--model` > `config.json` > `REVIEW_LEDGER_MODEL` > `GEMINI_MODEL` / `XAI_MODEL` |
| `fallback` | list of strings | `[]` | Brief `fallback:` > `config.json` |
| `attach_max_chars` | positive integer | `400000` | Brief `attach_max_chars:` > `config.json` > `400000` |
| `extra_deny_attach` | list of regex strings | `[]` | `config.json` only; added to the built-in deny list |
| `system` | string | built-in neutral reviewer prompt | Brief `system:` > `config.json` > built-in default |
| `max_tokens_per_run` | positive integer | *(no limit)* | `--max-tokens-per-run` > `config.json` |
| `max_cost_usd` | positive number | *(no limit)* | `--max-cost-usd` > `config.json` |

`extra_deny_attach` refuses more `attach:` paths, for example `["\\.csv$", "(^|/)customers/"]`. Each pattern is a Python regular expression, searched case-insensitively anywhere in the repo-relative path, so use `^`, `$` or `(^|/)` to anchor it. The built-in deny list (`.env`, `secrets/`, `*.key`, `*.pem`, `.git`) and the `--policy` approval always apply as well. A denied path or an invalid pattern exits `2`.

> Note: `<queue>/config.json` is strictly validated (unknown keys or wrong types exit `2`). Triage escalation settings (`--escalate-severities` and `--sample-size`) are CLI flags on `triage triage` and `triage scan`, not `<queue>/config.json` keys.

## Brief front matter reference

Briefs live at `<queue>/briefs/<ID>.md` (filenames must match `^[A-Za-z0-9][A-Za-z0-9._-]{0,80}$`; `README.md` is ignored). Opening and closing `---` delimiters must start at column 0; inline `#` comments after unquoted values are stripped; unknown keys raise exit code `2`.

| Key | Type | Default | Valid values / notes |
|---|---|---|---|
| `id` | string | *(optional)* | Human-readable brief ID; the filename stem determines `<ID>` in `<queue>/answers/` |
| `provider` | string | `"gemini"` | Registered provider name (`gemini`, `grok`); API keys are resolved lazily per brief's effective provider |
| `model` | string | *(unset)* | Highest-precedence model ID override |
| `fallback` | list of strings | `[]` | Models tried in order on overload, timeout, network, HTTP `400`/`404` errors or empty/blocked answers (not on `401`/`403`) |
| `mode` | string | `"answer"` | `"answer"` (normal review; non-empty prompt required) or `"probe"` (capability probe; prompt may be empty) |
| `thinking` | string | `"high"` *(Gemini)*; *(unset on Grok)* | Gemini: `"minimal"`, `"low"`, `"medium"`, `"high"`, `"off"` (`gemini-2.*` only), or a non-negative integer token budget (`"4096"`). Grok: `"none"` (alias `"off"`), `"low"`, `"medium"`, `"high"`, or `"xhigh"` (omitted by default so the model uses its own default). |
| `temperature` | float | *(unset)* | Any finite number |
| `system` | string | built-in default | Supports single/double quotes and YAML `\|` / `>` block scalars |
| `note` | string | *(unset)* | Free-form metadata note (may be empty, including unquoted `note:`; not sent to the API) |
| `code_execution` | boolean | `false` | Enables server-side Python code execution (`codeExecution` on Gemini, `code_interpreter` on Grok) |
| `url_context` | boolean | `false` | Enables Gemini URL context tool (rejected on Grok) |
| `search` | boolean | `false` | Enables Google Search grounding on Gemini or `web_search` on Grok |
| `stream` | boolean | `false` | `false` = single non-streaming HTTP response (`"one piece"`), `true` = Server-Sent Events (SSE) streaming (`"streamed"`). Use `true` for long answers: a streamed one may take 20 minutes, one piece only 10 |
| `max_output_tokens` | integer | `32768` | Maximum output tokens requested from the model. On Gemini, thinking counts too: when an answer is cut off, lower `thinking` or raise this |
| `attach_max_chars` | integer | `400000` | Maximum combined characters across all attached files |
| `attach` | list of strings | `[]` | Repo-relative UTF-8 file paths (in `mode: probe`, optional extra model IDs to probe first) |

## Defaults and limits

| Setting | Default | Notes |
|---|---|---|
| Batch size (`--max`) | `3` briefs / run | Must be `>= 1`; excess due briefs remain queued for the next run |
| Wall-clock run budget (`--budget-minutes`) | `40` minutes | Must be finite and `>= 0`; requests are skipped with exit `3` if fewer than `30 s` remain (`MIN_REQUEST_TIMEOUT`) |
| Tokens and cost of a run (`--max-tokens-per-run`, `--max-cost-usd`) | no limit | Checked before each brief, so one brief can pass it ([details](#cost-provider-terms-and-security)) |
| Provider request timeouts | `600 s` one-piece; streamed `600 s` until the first output, then `240 s` idle, `1200 s` in total | Shared defaults across `gemini` and `grok`, clamped to remaining run budget; probe timeout `120 s`, list timeout `60 s` |
| Retries per model | `3` tries, max wait `90 s` | Retries HTTP `429` and `5xx`, honoring server `Retry-After` / `retryDelay`; drops/timeouts fall through to next fallback model |
| `attach_max_chars` | `400,000` chars | Combined length across all files in `attach:` |
| `max_output_tokens` | `32,768` tokens | Configurable per brief |
| Probe model cap | `8` models | `probe` tests at most 8 candidate text models (`--extra-model` / `attach:` entries first) |

## Exit codes

`review-ledger brief run` and `review-ledger brief probe`:

| Exit code | Meaning |
|---|---|
| `0` | Every due brief received a non-empty answer (or no briefs were due). |
| `1` | At least one brief failed permanently (non-`429` 4xx refusal, blocked prompt, truncation, empty answer, malformed response, or a network failure such as DNS, TLS or a refused connection). |
| `2` | Invalid brief, bad configuration, invalid flags/Git ref/path/symlink, missing API key, or a file error on one brief (the other briefs still run). |
| `3` | Every model tried was busy: rate limiting (HTTP `429`), transient overload (HTTP `500`/`502`/`503`/`504`), a timeout or dropped connection, or an exhausted wall-clock budget (`"service_busy": true` in `<ID>.failed.json`). Retry later. |

`review-ledger brief new` exits `0` when it wrote the briefs, and `2` when it wrote nothing.

`review-ledger triage ...` commands exit `0` on success and `1` on validation or I/O errors (or `2` on invalid CLI arguments). `triage comment` exits `3` when GitHub refuses the token (HTTP `401`, `403` or `404`, as on a pull request from a fork); nothing was posted.

## Cost, provider terms, and security

- **API cost and quota:** Combining large attachments (up to `400,000` characters) with reasoning models, high reasoning effort (`thinking: high` or `xhigh`), and server-side tools (`code_execution: true` / `search: true`) can consume substantial quota or incur significant API charges. On Grok (xAI), reasoning tokens are billed as output tokens, long-context prompts above a model's threshold are billed at higher rates, and server-side tools (`code_interpreter`, `web_search`) carry per-invocation fees in addition to tokens (see [xAI API Pricing](https://docs.x.ai/developers/pricing)); when returned by the API, `usage.cost_in_usd_ticks` is converted to `cost_usd` in `<ID>.md`. When testing, start with smaller attachments, lower `thinking`, and `code_execution: false`.
- **Limit what one run can use.** `--max-tokens-per-run 200000` stops a run once its requests have used that many tokens.
  `--max-cost-usd 0.50` does the same with the cost that the provider reports. Only `grok` reports one, so a cost limit
  refuses `gemini` briefs with exit code `2`.
  - The limit is checked before each brief, not inside one. The last brief that is sent can pass it, with its retries and
    fallback models. The other briefs wait for the next run, and the output says why.
  - Refused, truncated and broken answers count too. After a request without a token count or cost, for example a timeout,
    nothing more is sent, because the limit can no longer be checked. Only an HTTP error without any answer counts as zero.
    If a provider charges for a request that it refuses with an error, a cost limit does not see that fee. xAI lists a fee
    for requests that it stops under its usage guidelines (see [xAI API Pricing](https://docs.x.ai/developers/pricing)).
  - A run does not know what earlier runs used, so also set a spending limit in your provider account.
  - In CI, put the limit on the command line: with `--revision`, `config.json` comes from the reviewed commit.
- **Gemini terms and data retention.** Where Google's unpaid data-use terms apply,
  submitting sensitive, confidential, or personal material is prohibited. Check billing for
  the actual Cloud project, the applicable data-use terms and the supported region before sending
  repository material. [Gemini API Additional Terms](https://ai.google.dev/gemini-api/terms)
- **Grok API terms and data retention.** Before sending repository material, check your plan,
  billing, region, and the agreement governing confidentiality, processing and retention.
  The runner requests `store: false` in the Responses API. Check your API agreement for any other
  applicable retention and processing. [Grok API terms](https://x.ai/legal/terms-of-service-enterprise)
- **Attachment and output controls.** An external JSON policy approves exact repository-relative
  attachment paths. An omitted policy approves zero attachments. Known credential patterns and
  configured provider keys are checked before sending (a key value shorter than 16 characters, such as
  a `test` placeholder, is ignored). The runner redacts matches from responses, diagnostics and
  triage reports before saving them, including raw-response projections. Each attached file sits
  between a start and an end line that carry a fresh random tag, so a file cannot fake its own end
  and pass text off as instructions. Files are opened without following symbolic links. Model and
  file text printed to the terminal or a CI log shows control characters as escapes such as `\x1b`.
  Inspect the input and output
  yourself for confidential material that does not match a credential pattern. Keep the checkout and
  approved output directories writable only by trusted users during a run.
- **Review authority.** Prompts, answers, triage reports and suggested patches are untrusted review
  material. A triage classification, including reviewer agreement, is a signal for a human reviewer.
  Apply a suggested patch only after a human authorizes it.
- **GitHub Actions.** The templates use immutable checkouts, full action SHAs and read-only
  repository tokens. One job is the exception: `comment` in `review-comment.yml` may write to pull requests.
  Configure the `review-provider` environment with required reviewers and deployment rules limited to the
  protected default branch before adding its provider secret or enabling the brief workflow. Use this workflow only if your repository plan supports those controls.
  The workflow reads its attachment policy from the approved environment and disables provider-side
  tools. Unattended triggers ship disabled. Triage without publishing uses read-only validation.
  The protected default branch can generate artifacts containing only the validated output files.
  Inspect artifacts before adding any record to Git, and restrict access and retention to suit the data.
  [GitHub environment protection rules](https://docs.github.com/en/actions/reference/workflows-and-actions/deployments-and-environments)

## Troubleshooting

- **A brief failed or exited `3` — how do I inspect and retry it?**
  Open `<queue>/answers/<ID>.failed.json` to inspect `error`, `service_busy`, `attempts`, and any saved `partial_responses` or `empty_responses`. A failed attempt leaves the current fingerprint due: simply re-run `review-ledger brief run` (in Actions, dispatch the approved commit with the brief ID). An answer that was cut off (`finish reason MAX_TOKENS` on Gemini, `max_output_tokens` on Grok) needs a change first: lower `thinking` or raise `max_output_tokens` in the brief. Once a later run succeeds, `review-ledger` automatically removes the stale `<ID>.failed.json`.
- **The LLM returned malformed JSON in an immutable answer — how do I keep `triage scan` green?**
  Do not edit the recorded answer in place. Compute its SHA-256 (`sha256sum path/to/file.md`) and add an entry to an allowlist kept outside the reviewed repository, passed with `--known PATH` (see [`examples/known-invalid.json`](https://github.com/javadzareei/review-ledger/blob/main/examples/known-invalid.json)). `triage scan` pins the normalized path (relative paths start at the working directory) and the exact 64-hex SHA-256. Copying or editing the record invalidates the exception.
- **Exit code `2` on `brief run`:**
  Check stderr (or GitHub Actions annotations) for: missing `GEMINI_API_KEY` or `XAI_API_KEY`; `no model configured` (set `REVIEW_LEDGER_MODEL`, `GEMINI_MODEL`/`XAI_MODEL`, `--model`, `<queue>/config.json`, or `model:`); the placeholder `"<git-sha>"` still in the brief; missing, unapproved or denied `attach:` path (including symlinks, `..`, or `attach_max_chars` exceeded); invalid front matter (`thinking: off` is rejected on non-`gemini-2.*` models; `url_context: true` or numeric `thinking` budgets are rejected on `grok`; `mode: answer` requires a non-empty prompt).
- **`subject_commit must be a lowercase Git revision in hex`:**
  The first brief was sent with `<git-sha>` still in it (releases up to 0.2.2 allow that), and the checker copied it. Recorded answers are not edited, so send a new pair of briefs; `brief new` fills in the commit.
- **Why was my brief skipped (`no brief is waiting for an answer`)?**
  `brief run` looks in `reviews/queue/briefs/` below the current directory, so start it in the root of your repository or pass `--root`.
  `brief run` reuses a complete answer for the same input fingerprint, including when it needs to restore the output files. A brief that already has a non-empty `<queue>/answers/<ID>.md` is not sent again, even after its attachments, settings or `--revision` change, so the recorded answer stays as it is; add a new brief to review changed inputs. It also skips briefs with matching fingerprints at `--skip-same-as REF`, files named `README.md`, files outside `--only`, and sends beyond `--max` (default `3`), `--max-tokens-per-run` or `--max-cost-usd`.
- **`triage triage` or `triage answer` reports an error:**
  Verify argument order for `triage triage` (`<findings>` first, `<checks>` second) and that `checks_review` matches the findings `review_id`. For `triage answer`, ensure the Markdown file ends with a single ```json block and no trailing prose, and that `<git-sha>` was replaced with the real commit hash matching `--commit`. For generated structured records, `triage scan --generated` checks final placement, uniqueness, and the ID in the filename.

## Documentation

- [Design and architecture](https://github.com/javadzareei/review-ledger/blob/main/docs/DESIGN.md)
- [Roadmap and good first issues](https://github.com/javadzareei/review-ledger/blob/main/ROADMAP.md)
- [Changelog](https://github.com/javadzareei/review-ledger/blob/main/CHANGELOG.md)
- [Contributing guide](https://github.com/javadzareei/review-ledger/blob/main/CONTRIBUTING.md)
- [Security policy](https://github.com/javadzareei/review-ledger/blob/main/SECURITY.md)
- [Workflow, brief, config, and record templates](https://github.com/javadzareei/review-ledger/tree/main/examples)

## Related tools

- [coordledger](https://github.com/javadzareei/coordledger): a fail-closed "may I run this?" gate for AI
  agents and people sharing one machine.

## Contributing

New here? Pick an issue nobody is working on yet:

- [Good first issues nobody has opened a pull request for yet](https://github.com/javadzareei/review-ledger/issues?q=is%3Aissue%20is%3Aopen%20label%3A%22good%20first%20issue%22%20-linked%3Apr).
  Each one names the code to change and how to check the result.
- [Help wanted](https://github.com/javadzareei/review-ledger/issues?q=is%3Aissue%20is%3Aopen%20label%3A%22help%20wanted%22%20-linked%3Apr): larger tasks. Please comment with your plan before
  you start.

The most wanted larger contributions are provider adapters:
[OpenAI-compatible](https://github.com/javadzareei/review-ledger/issues/2) and
[Anthropic Messages](https://github.com/javadzareei/review-ledger/issues/3).

Comment on the issue before you start so two people don't work on the same change. See
[CONTRIBUTING.md](https://github.com/javadzareei/review-ledger/blob/main/CONTRIBUTING.md) for setup and
checks. Every merged pull request is credited to its author in the GitHub release notes.

## AI use

The code, tests, and documentation were written with AI coding agents and reviewed by people and other AI reviewers. `review-ledger` is licensed under the MIT license and provided with no warranty.

## License

MIT — see [LICENSE](https://github.com/javadzareei/review-ledger/blob/main/LICENSE).
