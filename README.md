# review-ledger

[![PyPI](https://img.shields.io/pypi/v/review-ledger)](https://pypi.org/project/review-ledger/)
[![Python](https://img.shields.io/pypi/pyversions/review-ledger)](https://pypi.org/project/review-ledger/)
[![CI](https://github.com/javadzareei/review-ledger/actions/workflows/ci.yml/badge.svg)](https://github.com/javadzareei/review-ledger/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](https://github.com/javadzareei/review-ledger/blob/main/LICENSE)

**Two LLMs review your code and check each other. You only read where they disagree.**

One AI review is cheap but often wrong, and reading every line of every answer defeats the point.
`review-ledger` sends a review brief to one model, has a second model check each finding against the
same source files, and prints a short triage of what a human must look at. Every brief, attachment and
answer is stored in Git with SHA-256 hashes, so you can show later exactly what was reviewed and said.

Here is the triage for a sample review (4 findings, 1 new finding from the checker):

| Id | Severity | Claim | Checker | Why you see it |
| --- | --- | --- | --- | --- |
| REV-001-F1 | high | Retry loop ignores Retry-After header on 503 | disagree | reviewers disagree |
| REV-001-F4 | info | Public API change needs a minor version bump | agree | marked decision-relevant |
| CHK-001-N1 | medium | No upper bound on backoff when Retry-After exceeds the run budget | new | raised by the checker |

The accepted and unverifiable findings are listed separately below the escalated ones. The triage part
runs offline; sending briefs needs a Gemini or xAI (Grok) API key today. More providers are open as
[good first issues](https://github.com/javadzareei/review-ledger/labels/good%20first%20issue).

Python 3.11+, standard library only at runtime: `pip install review-ledger`.

## How it works

Instead of trusting one AI review or reading every line of every model response, `review-ledger` splits review into a reproducible two-pass workflow stored in Git:

1. **Reviewer A finds issues.** You queue a Markdown review request (**brief**) with attached source files; `review-ledger` sends it to an LLM, stores the raw provider response and rendered Markdown under `<queue>/answers/`, and records SHA-256 hashes of the brief, attached files, and stored response. Reviewer A outputs a structured JSON list of issues (`review-findings/1`).
2. **Reviewer B verifies each issue.** A second model independently checks Reviewer A's claims against the same source files and emits a structured JSON verification record (`review-checks/1`).
3. **Triage filters what a human must read.** `review-ledger triage` pairs the two records and surfaces only disagreements, unchecked items, high-severity unverifiable claims, decision-relevant items, new findings raised by Reviewer B, and a **random spot-check drawn from a seed the checker had not seen** (a fresh random seed by default, recorded in the report so the draw can be reproduced afterwards; `--spot-check-seed` lets the operator supply the value).

## What it does

1. **Brief runner (`review-ledger brief`)**
   - Queues Markdown review prompt files (**briefs**) with a `---`-delimited metadata header (**front matter**) under `<queue>/briefs/<ID>.md` (default queue `reviews/queue`). Any unanswered brief waiting in `<queue>/briefs/` (no matching `<queue>/answers/<ID>.md`) is a **due brief**.
   - Attaches listed repository files with 1-based line numbers and SHA-256 provenance while blocking path traversal (`..`), symbolic links, non-UTF-8 files, and sensitive path patterns (case-insensitive `.env`, `secrets/`, `*.key`, `*.pem`, and `.git` directories or worktree/submodule pointer files).
   - Sends due briefs through a pluggable provider transport (Gemini REST and Grok/xAI Responses API included) with model fallback chains, a **wall-clock run budget** (overall time limit for a `brief run` invocation, default `40` minutes), **Git-ref deduplication (`--skip-same-as`)** (verifies the ref exists and compares fingerprints of the brief bytes, attachment bytes, and effective provider settings against a resolved Git revision such as `origin/main`), advisory queue locking to prevent duplicate sends across concurrent runs, and exit code `3` when time runs out or the API stays overloaded (`"service_busy": true` in `<ID>.failed.json`).
   - Stores each answer-mode provider attempt under `<queue>/answers/.runs/<ID>/<fingerprint>/`. A manifest binds the winning raw response and rendered Markdown. An interrupted render can resume from the stored response.
   - Supports a capability `probe` mode to list accessible models and test plain text and code-execution support.

2. **Structured triage (`review-ledger triage`)**
   - Validates structured JSON findings (`review-findings/1`) from Reviewer A and verification checks (`review-checks/1`) from Reviewer B, whether stored in Markdown records or bare `.json` files.
   - Separates **Escalated** items, **Accepted** items (agreed by both reviewers and not escalated), and **Unverified (not escalated)** items (so low-severity `cannot_verify` claims are never mislabelled as accepted).
   - Binds checker verdicts to the exact findings file SHA-256 and its subject revision. Use `--legacy` to read historical unbound checks explicitly.
   - Tolerates immutable malformed historical records via an allowlist keyed by normalized path and exact SHA-256 (`reviews/known-invalid.json`).

## Requirements

- **Python 3.11+** (no third-party runtime dependencies).
- **`git`** on `PATH` (required for `--skip-same-as` deduplication, `--revision` runs, and the GitHub Actions workflow templates).

## Installation

```bash
pip install review-ledger
```

The offline quickstart below uses the example records in the repository, so clone it as well:

```bash
git clone https://github.com/javadzareei/review-ledger.git
cd review-ledger

# Or editable install with dev tools (pytest, ruff)
python -m pip install -e ".[dev]"
```

## Quickstart

### 1. Validate and triage the example records (offline, no API key needed)

From the cloned repository root:

```bash
# Validate schema conformance of one or more findings/checks records
review-ledger triage check examples/records/REV-001.findings.md examples/records/CHK-001.checks.md

# Pair findings (first) with checks (second) and print a Markdown triage report
review-ledger triage triage examples/records/REV-001.findings.md examples/records/CHK-001.checks.md

# Recursively scan a directory, validate records, and pair checks with findings
review-ledger triage scan examples/records

# Strictly validate a single expected answer (block count, trailing text, review ID, and commit prefix)
review-ledger triage answer examples/records/REV-001.findings.md --id REV-001 --commit a1b2c3d
```

**Why `triage triage`, and how the commands differ:**
- `review-ledger` groups subcommands under `brief` and `triage`, so `review-ledger triage triage <findings> <checks>` invokes the `triage` pairing subcommand inside the `triage` command group (not a typo).
- `triage check` validates that one or more files conform to `review-findings/1` or `review-checks/1` (Markdown files must contain exactly one schema block; extra `review-findings/1` / `review-checks/1` fences are rejected so a trailing block cannot hide an earlier one).
- `triage answer` is stricter: for Markdown records it requires **exactly one** schema block with **no non-whitespace text after it**, and it verifies `--id` (and optionally `--commit`, a >= 7-character hex prefix of `subject.commit` for findings records).

#### Export to GitHub Code Scanning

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

#### Sample triage output

Running `review-ledger triage triage examples/records/REV-001.findings.md examples/records/CHK-001.checks.md --spot-check-seed example-seed-3` produces (without `--spot-check-seed` a fresh random seed is drawn and recorded in the report, so the spot-check line will differ) (also saved at [`examples/answers/CHK-001.triage.md`](https://github.com/javadzareei/review-ledger/blob/main/examples/answers/CHK-001.triage.md)):

```markdown
# Triage of REV-001 checked by CHK-001

- Findings: reviewer-a, record SHA-256 `d285e9e028637d61ea915363f47ed641b835d045d1bb9b9e9076483a4e02386d`; subject src/service.py, src/config.py at a1b2c3d4e5f60718293a
- Checks: reviewer-b, record SHA-256 `ce488e582b375e6538fc6cd9344441372d8f4ddfe224bd1cca81d9198a23c2d4`
- 4 findings: 1 accepted (both readers agree; not verified), 1 disputed, 1 not verifiable, 0 unchecked; 1 new from the checker. Escalated: 3.
- Random spot-check: finding 1 of 4 (seed `example-seed-3`)

## Escalated

| Id | Severity | Where | Claim | Check | Checker's reason | Why |
| --- | --- | --- | --- | --- | --- | --- |
| REV-001-F1 | high | src/service.py:42 | Retry loop ignores Retry-After header when status is 503 | disagree | Line 42 already passes retry_after from 503 payloads into sleep() | disagreement; random spot-check |
| REV-001-F4 | info | none | Public API changes require a minor version bump | agree | Matches semantic versioning policy | decision relevant |
| CHK-001-N1 | medium | src/service.py:67 | Missing upper bound on backoff delay when Retry-After exceeds run budget | new | | new finding of the checker |

## Accepted

| Id | Severity | Where | Claim |
| --- | --- | --- | --- |
| REV-001-F2 | low | src/config.py:18 | Default timeout comment says 30s while code uses 60s |

## Unverified (not escalated)

| Id | Severity | Where | Claim | Check | Checker's reason |
| --- | --- | --- | --- | --- | --- |
| REV-001-F3 | low | src/service.py:90-105 | Connection pool metrics are only emitted in verbose mode | cannot_verify | Metrics sink module was not attached to this verification brief |
```

> Note: `accepted` counts only `agree` findings that were **not** escalated. In this sample, `REV-001-F4` has checker verdict `agree` but is escalated because `decision_relevant` is `true`, so the 4 findings split into `1` accepted, `1` disputed, `1` not verifiable, `0` unchecked, and `1` agreed-but-escalated (`3` total escalated including the checker's new finding `CHK-001-N1`).

### 2. Queue and run a review brief (requires an API key)

Use synthetic or approved public material for this example. Copy the example Reviewer A brief into `reviews/queue/briefs/REV-001.md`, replace `<git-sha>` with your current commit hash, and (if you are in another repository) update `attach:` to files that exist in your repository:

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

Create an allowlist outside the reviewed repository. Review the approved files before sending them, and adjust the exact paths for your repository. Set your API key and default model, then send due briefs:

```bash
policy="$(mktemp)"
printf '%s\n' '{"provider":"gemini","attachments":["review_ledger/triage.py"]}' > "$policy"

export GEMINI_API_KEY="your-api-key"
export REVIEW_LEDGER_MODEL="gemini-2.5-flash"

# Send due briefs in reviews/queue/briefs/
review-ledger brief run --root . --queue reviews/queue --policy "$policy"

# Inspect the rendered answer and raw provider response
cat reviews/queue/answers/REV-001.md
ls -l reviews/queue/answers/
```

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

**Second pass (Reviewer B):** The checks record must copy the exact findings-file SHA-256 from its attachment header into `findings_sha256` and copy the findings `subject.commit` into `subject_commit`. Copy [`examples/briefs/CHK-001.md`](https://github.com/javadzareei/review-ledger/blob/main/examples/briefs/CHK-001.md) to `reviews/queue/briefs/CHK-001.md`, attach `reviews/queue/answers/REV-001.md` plus the reviewed source files, explicitly approve each attachment in the external policy, run `review-ledger brief run --policy "$policy"`, and then run `review-ledger triage scan reviews/queue/answers --generated --write` to generate `CHK-001.triage.md`.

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
- **Verification scope:** The `grok` provider (like `gemini`) is verified offline with synthetic fixtures in automated tests and has not been tested against the live xAI API in this repository.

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

## CLI reference

Run `review-ledger --version` to print the installed version, or pass `-h` to any subcommand.

| Command | Purpose | Key flags and defaults |
|---|---|---|
| `review-ledger brief run` | Send unanswered briefs in `<queue>/briefs/` | `--root .`, `--queue reviews/queue`, `--max 3`, `--only ID`, `--skip-same-as REF`, `--budget-minutes 40`, `--provider gemini\|grok`, `--model ID`, `--config PATH`, `--policy PATH`, `--revision REF`, `--output-dir PATH` |
| `review-ledger brief probe` | List accessible models and test text + code execution (needs only the provider's API key) | `--provider gemini\|grok` (default `gemini`), `--extra-model ID` (repeatable), `--budget-minutes 40`, `--out-dir DIR`, `--id ID`, `--json` |
| `review-ledger triage check PATH...` | Validate one or more Markdown or `.json` records | Positional `paths` (`review-findings/1` or `review-checks/1`) |
| `review-ledger triage extract PATH -o FILE` | Extract the validated JSON object from a record | `-o` / `--out FILE` (required) |
| `review-ledger triage triage FINDINGS CHECKS` | Pair findings (first) with checks (second) and render triage report | `--md FILE` (suppresses stdout), `--json FILE`, `--sarif FILE`, `--escalate-severities critical,high,medium`, `--sample-size 1` |
| `review-ledger triage scan DIR...` | Scan directories, validate records, and pair checks with findings (pass answer/record dirs such as `reviews/queue/answers` or `examples/records`, not a parent dir mixing briefs or duplicate copies) | `--write` (writes `<checks-stem>.triage.md` beside checks; errors on filename collisions), `--known PATH` (allowlist kept outside the reviewed repository; none by default), `--escalate-severities critical,high,medium`, `--sample-size 1`; exits `1` on nonexistent/non-directory paths or invalid records |
| `review-ledger triage answer PATH --id ID` | Strictly validate one expected answer (single last-in-file block for Markdown) | `--id ID` (required), `--commit SHA` (optional >= 7-char hex prefix for findings) |
| `review-ledger triage schema` | Print JSON Schema Draft 2020-12 definitions for `review-findings/1` and `review-checks/1` | `--schema all\|findings\|checks` (default `all`), `--legacy` (optional unbound checks schema) |

## Configuration (`<queue>/config.json`)

If `<queue>/config.json` exists (or `--config PATH` is passed to `brief run`), `review-ledger brief run` loads queue-wide defaults from it.

Gemini example ([`examples/config.json`](https://github.com/javadzareei/review-ledger/blob/main/examples/config.json)):

```json
{
  "provider": "gemini",
  "model": "gemini-2.5-flash",
  "fallback": [
    "gemini-2.5-pro"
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
| `system` | string | built-in neutral reviewer prompt | Brief `system:` > `config.json` > built-in default |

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
| `stream` | boolean | `false` | `false` = single non-streaming HTTP response (`"one piece"`), `true` = Server-Sent Events (SSE) streaming (`"streamed"`) |
| `max_output_tokens` | integer | `32768` | Maximum output tokens requested from the model |
| `attach_max_chars` | integer | `400000` | Maximum combined characters across all attached files |
| `attach` | list of strings | `[]` | Repo-relative UTF-8 file paths (in `mode: probe`, optional extra model IDs to probe first) |

## Defaults and limits

| Setting | Default | Notes |
|---|---|---|
| Batch size (`--max`) | `3` briefs / run | Must be `>= 1`; excess due briefs remain queued for the next run |
| Wall-clock run budget (`--budget-minutes`) | `40` minutes | Must be finite and `>= 0`; requests are skipped with exit `3` if fewer than `30 s` remain (`MIN_REQUEST_TIMEOUT`) |
| Provider request timeouts | `600 s` one-piece; `1200 s` total / `240 s` idle streamed | Shared defaults across `gemini` and `grok`, clamped to remaining run budget; probe timeout `120 s`, list timeout `60 s` |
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

`review-ledger triage ...` commands exit `0` on success and `1` on validation or I/O errors (or `2` on invalid CLI arguments).

## Cost, provider terms, and security

- **API cost and quota:** Combining large attachments (up to `400,000` characters) with reasoning models, high reasoning effort (`thinking: high` or `xhigh`), and server-side tools (`code_execution: true` / `search: true`) can consume substantial quota or incur significant API charges. On Grok (xAI), reasoning tokens are billed as output tokens, long-context prompts above a model's threshold are billed at higher rates, and server-side tools (`code_interpreter`, `web_search`) carry per-invocation fees in addition to tokens (see [xAI API Pricing](https://docs.x.ai/developers/pricing)); when returned by the API, `usage.cost_in_usd_ticks` is converted to `cost_usd` in `<ID>.md`. When testing, start with smaller attachments, lower `thinking`, and `code_execution: false`.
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
  repository tokens. Configure the `review-provider` environment with required reviewers and
  deployment rules limited to the protected default branch before adding its provider secret or
  enabling the brief workflow. Use this workflow only if your repository plan supports those controls.
  The workflow reads its attachment policy from the approved environment and disables provider-side
  tools. Unattended triggers ship disabled. Triage without publishing uses read-only validation.
  The protected default branch can generate artifacts containing only the validated output files.
  Inspect artifacts before adding any record to Git, and restrict access and retention to suit the data.
  [GitHub environment protection rules](https://docs.github.com/en/actions/reference/workflows-and-actions/deployments-and-environments)

## Troubleshooting

- **A brief failed or exited `3` — how do I inspect and retry it?**
  Open `<queue>/answers/<ID>.failed.json` to inspect `error`, `service_busy`, `attempts`, and any saved `partial_responses` or `empty_responses`. A failed attempt leaves the current fingerprint due: simply re-run `review-ledger brief run` (in Actions, dispatch the approved commit with the brief ID). Once a later run succeeds, `review-ledger` automatically removes the stale `<ID>.failed.json`.
- **The LLM returned malformed JSON in an immutable answer — how do I keep `triage scan` green?**
  Do not edit the recorded answer in place. Compute its SHA-256 (`sha256sum path/to/file.md`) and add an entry to an allowlist kept outside the reviewed repository, passed with `--known PATH` (see [`examples/known-invalid.json`](https://github.com/javadzareei/review-ledger/blob/main/examples/known-invalid.json)). `triage scan` pins the normalized path (relative paths start at the working directory) and the exact 64-hex SHA-256. Copying or editing the record invalidates the exception.
- **Exit code `2` on `brief run`:**
  Check stderr (or GitHub Actions annotations) for: missing `GEMINI_API_KEY` or `XAI_API_KEY`; `no model configured` (set `REVIEW_LEDGER_MODEL`, `GEMINI_MODEL`/`XAI_MODEL`, `--model`, `<queue>/config.json`, or `model:`); missing, unapproved or denied `attach:` path (including symlinks, `..`, or `attach_max_chars` exceeded); invalid front matter (`thinking: off` is rejected on non-`gemini-2.*` models; `url_context: true` or numeric `thinking` budgets are rejected on `grok`; `mode: answer` requires a non-empty prompt).
- **Why was my brief skipped (`no brief is waiting for an answer`)?**
  `brief run` reuses a complete answer for the same input fingerprint, including when it needs to restore the output files. A brief that already has a non-empty `<queue>/answers/<ID>.md` is not sent again, even after its attachments, settings or `--revision` change, so the recorded answer stays as it is; add a new brief to review changed inputs. It also skips briefs with matching fingerprints at `--skip-same-as REF`, files named `README.md`, files outside `--only`, and sends beyond `--max` (default `3`).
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
