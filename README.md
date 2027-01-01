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

You need a Gemini API key from [Google AI Studio](https://aistudio.google.com/apikey), or an xAI key (see [Providers](https://github.com/javadzareei/review-ledger/blob/main/docs/providers.md#providers)).
Read [Cost, provider terms, and security](https://github.com/javadzareei/review-ledger/blob/main/docs/cost-and-security.md#cost-provider-terms-and-security) before you send your own code. This example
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

## Reference

The reference sections live in `docs/`, one page each:

- [Providers](https://github.com/javadzareei/review-ledger/blob/main/docs/providers.md#providers) — endpoints, API key and model environment variables, and provider notes.
- [Export to GitHub Code Scanning](https://github.com/javadzareei/review-ledger/blob/main/docs/github.md#export-to-github-code-scanning) — write a SARIF file from a triage report.
- [Import findings from SARIF](https://github.com/javadzareei/review-ledger/blob/main/docs/github.md#import-findings-from-sarif) — turn a SARIF 2.1.0 report into a findings record.
- [Import review comments of a pull request](https://github.com/javadzareei/review-ledger/blob/main/docs/github.md#import-review-comments-of-a-pull-request) — turn another reviewer's comments into a findings record.
- [Summary comment on a pull request](https://github.com/javadzareei/review-ledger/blob/main/docs/github.md#summary-comment-on-a-pull-request) — post and update one triage summary comment.
- [CLI reference](https://github.com/javadzareei/review-ledger/blob/main/docs/reference.md#cli-reference) — every command, its purpose and its key flags.
- [Configuration](https://github.com/javadzareei/review-ledger/blob/main/docs/reference.md#configuration-queueconfigjson) — the keys of `<queue>/config.json` and their precedence.
- [Brief front matter reference](https://github.com/javadzareei/review-ledger/blob/main/docs/reference.md#brief-front-matter-reference) — every brief key, its type and its valid values.
- [Defaults and limits](https://github.com/javadzareei/review-ledger/blob/main/docs/reference.md#defaults-and-limits) — batch size, budgets, timeouts and retries.
- [Exit codes](https://github.com/javadzareei/review-ledger/blob/main/docs/reference.md#exit-codes) — what each exit code means, per command group.
- [Cost, provider terms, and security](https://github.com/javadzareei/review-ledger/blob/main/docs/cost-and-security.md#cost-provider-terms-and-security) — read this before you send your own code to a provider.
- [Troubleshooting](https://github.com/javadzareei/review-ledger/blob/main/docs/troubleshooting.md#troubleshooting) — failed briefs, exit code 2, skipped briefs and triage errors.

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
