# Design and architecture

AI review records are **append-only by convention**. Keep raw answers unchanged in Git and record follow-up work separately. If a saved answer differs from its manifest hash, the runner restores the Markdown and raw response from the saved attempt. Because the manifest lives alongside the answers, evidence of changes to both depends on preserving Git history and protecting the branch.

## Components

```text
review_ledger/
  _security.py         # External attachment allowlist, containment/symlink checks, credential scan & redaction
  brief.py             # Provider-neutral brief parser, attachments, queue runner, provenance
  brief_new.py         # `brief new`: writes both briefs and the policy from file names, offline
  triage.py            # Fence parser, schema validation, pairing, deterministic spot-check, Markdown renderer
  decisions.py         # `triage decide`: the record of what a person decided about each finding
  cli.py               # Unified CLI: `review-ledger brief ...` and `review-ledger triage ...`
  providers/
    base.py            # Provider protocol, ApiError/BriefError, deadline-aware retry helpers
    gemini.py          # Gemini REST transport (single non-streaming HTTP response, Server-Sent Events (SSE) streaming, capability probe)
    grok.py            # Grok (xAI) Responses API transport (POST /v1/responses, SSE streaming, GET /v1/models capability probe)
```

Runtime dependencies are strictly limited to the Python 3.11+ standard library (`urllib.request`, `json`, `hashlib`, `re`, `argparse`, `subprocess`, `dataclasses`).

---

## 1. Brief runner (`review_ledger/brief.py`)

### Front matter parser (no PyYAML)

Briefs live at `<queue>/briefs/<ID>.md` (default queue `reviews/queue`; any `README.md` in `briefs/` is ignored) with a YAML-subset front matter block (a `---`-delimited metadata header) followed by the Markdown prompt:

- **Scalar keys**: `id`, `provider` (default `"gemini"`; built-in providers: `"gemini"`, `"grok"`), `model`, `thinking` (Gemini default `"high"`: `"minimal"`, `"low"`, `"medium"`, `"high"`, `"off"` on `gemini-2.*` only, or a non-negative integer token budget; Grok omitted by default so the model uses its own default, accepting `"none"` / `"off"`, `"low"`, `"medium"`, `"high"`, `"xhigh"`), `temperature` (finite float), `system`, `mode` (default `"answer"`; valid values: `"answer"` or `"probe"`), `note`.
- **Boolean keys**: `code_execution` (`false`), `url_context` (`false`; Gemini only, rejected by Grok), `search` (`false`; Google Search on Gemini, `web_search` on Grok), `stream` (`false`; `false` = single non-streaming HTTP response, `true` = Server-Sent Events (SSE) streaming).
- **Integer keys**: `max_output_tokens` (default `32768`), `attach_max_chars` (default `400000`).
- **List keys**: `attach` (repo-relative file paths, or extra model IDs when `mode: probe`), `fallback` (`key:` followed by `  - item` lines, or `key: []`).

Optional queue defaults can be placed in `<queue>/config.json` (or passed with `--config`). Supported keys: `provider` (non-empty string), `model` (valid model ID string), `fallback` (list of valid model ID strings), `attach_max_chars` (positive integer), `extra_deny_attach` (list of non-empty regex strings), and `system` (non-empty string). Unknown keys, wrong types or invalid regex patterns raise `BriefError` (exit code `2`).

The parser supports:
- Column-0 `---` opening and closing front matter delimiters (so indented `  ---` lines inside block scalars do not truncate front matter).
- Single-quoted (`'...'` with `''` escaping) and double-quoted (`"..."` with `\"`, `\\`, `\n`, `\r`, `\t`) scalars and list items, plus unquoted inline `#` comment stripping (preceded by whitespace).
- Literal (`|`, `|-`, `|+`) and folded (`>`, `>-`, `>+`) multiline block scalars with optional ASCII indentation indicators.
- Strict validation: unknown keys, invalid model IDs, empty scalar keys (except `note:`, which may be empty), non-ASCII digits in integer fields, non-finite or non-numeric `temperature`, unterminated quotes, and empty block scalars all raise `BriefError` (CLI exit code `2`).

### Attachment safety and provenance

Files listed under `attach:` are validated before reading:
- Requires explicit approval in an external JSON policy (`--policy`, located outside the reviewed tree); without a policy, zero attachments are approved.
- Rejects absolute paths, `..` traversal components, symbolic links at any path segment, non-UTF-8 files, and paths matching the case-insensitive deny list (`.env`, `secrets/`, `*.key`, `*.pem`, and `.git` directories or worktree/submodule pointer files). `extra_deny_attach` patterns in the queue config are checked in addition to this list and cannot weaken it.
- Scans prompts and attachments for configured provider keys (values of 16 characters or more) and recognizable credential patterns before sending, and redacts matches in saved responses, diagnostics, failure records and triage reports (`review_ledger/_security.py`). Attachments and briefs are read with `read_no_follow()`, which opens each folder relative to the one before it with `O_NOFOLLOW`. Each attached file is framed by `=== FILE path [tag] ...` and `=== END FILE path [tag] ===` lines with a fresh random tag that does not occur in the file, and a note at the top of the attachments tells the model that only lines with the matching tag start or end a file. Text printed to the terminal goes through `terminal_text()`, which shows control characters as escapes. Pattern checks do not detect arbitrary confidential prose, so inspect approved files and outputs before sending or publishing.
- Pre-checks file byte size (`st_size`) against the remaining `attach_max_chars * 4` budget before reading bytes, and enforces `attach_max_chars` across the combined attached text.
- Prepends 1-based line numbers to every line and records `path`, `sha256`, and `bytes` in the rendered answer's front matter header.

### Writing briefs from file names (`review_ledger/brief_new.py`)

`brief new FILE...` writes `REV-NNN.md`, `CHK-NNN.md` and the policy without a network request:
- The files go through the same `attachments()` as in `brief run`. Names that a finding could not cite as `path:line`, or that front matter cannot hold, are refused too.
- The briefs name the resolved `HEAD`. A file that differs from it is refused unless `--allow-dirty` is given; bytes that differ only because Git converts them (line endings, filters) do not count.
- `NNN` is one higher than every number in `briefs/`, `answers/` and `answers/.runs/`. All files are created exclusively, so nothing is replaced, and a failure removes the files of that call.
- The policy is a person's approval. It is written only to a place that the person names, outside the Git work tree, and printed otherwise. It approves the reviewed files and the first answer, which the second brief attaches.
- `--checker-provider` sends the second brief to another provider. A policy is for one provider, so each brief then gets its own, and the policy of the first one does not approve the answer, which only the second brief attaches. Both places are named (`--policy` and `--checker-policy`) or neither, so that no approval is printed where it could be missed.
- When the files leave too little room for that answer, the second brief raises `attach_max_chars` by 100,000.
- The text of both briefs is the same as in `examples/briefs/`; a test compares them.

### Immutability, failures, concurrency, and provenance

- Answer-mode briefs are deduplicated by input fingerprint (reusing any complete attempt under `answers/.runs/<brief-id>/<input-fingerprint>/` without calling the API again). A brief with a non-empty `<queue>/answers/<ID>.md` is never sent again, and its answer is not replaced, when its inputs or `--revision` change; only output files for the fingerprint that the answer records are restored from the stored attempt. Queued `mode: probe` briefs skip existing non-empty `<queue>/answers/<ID>.md` files while treating a 0-byte `<ID>.md` left by an interrupted tool as unanswered.
- Each answer-mode attempt gets a new ID under `answers/.runs/<brief-id>/<input-fingerprint>/`, including failed requests, retries, and partial results. A complete attempt retains raw chunks. The run manifest binds the winning attempt and its staged Markdown by digest. It is written before the compatibility projections `<ID>.response.json` and `<ID>.md`; an interruption is recovered from the stored response without another API request.
- The fingerprint covers the brief digest, ordered attachment digests, and effective provider settings. The runner checks the bytes against resolved Git HEAD when available. Inputs that differ, or whose source cannot be verified, are marked as workspace inputs. `--skip-same-as` compares against the brief, attachments and repository configuration from the resolved comparison revision.
- `brief_sha256` is computed from the exact brief bytes read before the API call, so in-flight edits cannot tamper with recorded provenance.
- Concurrent `brief run` processes or threads targeting the same queue directory are serialized via an advisory lockfile (`fcntl.flock` on POSIX plus an in-process thread lock). The lockfile is per user (`review-ledger-<uid>-<queue digest>.lock`) and kept outside the queue so the Git working tree stays clean and a read-only checkout works: in `$XDG_RUNTIME_DIR` when that folder is private to the user, otherwise in the system temp directory. It is opened without following links, and a lockfile owned by another user is refused with exit code `2`.
- If `fcntl` is unavailable (for example on Windows), the in-process thread lock still applies, but there is no cross-process lock. Run only one process at a time per queue on those platforms.
- The canonical record is `<queue>/answers/<ID>.response.json` (the exact list of response chunks returned by the API).
- `<queue>/answers/<ID>.md` renders visible parts (omitting model thought parts and using backtick fences strictly longer than any backtick run inside code or execution output) with a metadata header recording `brief_sha256`, `response_json_sha256`, attached file hashes, model version, usage metadata, transport mode (`"one piece"` or `"streamed"`), and attempt log.
- Failed attempts write `<queue>/answers/<ID>.failed.json` preserving partial stream chunks (`partial_responses`) and empty/blocked responses (`empty_responses`) — including when a fallback model raises `BriefError` after an earlier partial failure — for a convenient failure summary. A subsequent successful run removes the summary. Answer-mode attempts remain in the append-only history.

### Wall-clock budgets, batch limits, and exit codes

Each `brief run` validates `--max >= 1`, finite non-negative `--budget-minutes`, `--root` directory existence, `<queue>/config.json`, and `--skip-same-as` Git ref existence before creating `<queue>/answers/`. API keys are resolved lazily per brief's effective provider, and every model in the fallback chain is pre-validated before the first API call. It processes at most `--max` due briefs per invocation (default `3`; remaining briefs wait for the next run) within `--budget-minutes` (default `40` minutes, `RUN_BUDGET = 2400 s`). Every run computes a monotonic `deadline` and passes it explicitly down the call stack (no module-level mutable globals). Before each attempt, the per-request timeout (Gemini defaults: `600 s` one-piece; streamed `600 s` until the first output, then `240 s` idle, `1200 s` in total) is clamped to `min(desired_timeout, remaining)` whenever `remaining >= MIN_REQUEST_TIMEOUT` (`30 s`). If fewer than `30 s` remain (or if a probe exhausts the budget before probing its first model), the request is not started and exits with status `3` (`BUSY`, recording `"service_busy": true` in `<ID>.failed.json`).

`--max-tokens-per-run` and `--max-cost-usd` (or `max_tokens_per_run` and `max_cost_usd` in `config.json`; the command line wins) stop a run before the next brief once its finished requests have used that much. Every answer counts, also a refused or truncated one, and so does what a dropped stream reported before it broke. A request whose usage is unknown (a timeout, a dropped connection, an answer without a usage field, a probe) is never counted as free: with a limit set, no further brief is sent after it. An HTTP error without any answer counts as zero. If the provider charges for a request that it refuses this way, the cost limit does not see the fee. A provider with `reports_cost = False` cannot run under a cost limit. The limits are not part of the input fingerprint, so changing them never sends an answered brief again.

- `0`: success (or no due briefs, or the other briefs wait because of `--max` or a usage limit).
- `1`: permanent failure (non-`429` 4xx refusal, blocked prompt, truncation, empty answer, malformed response, or a DNS, TLS or refused-connection failure).
- `2`: invalid brief, bad config, invalid CLI flags/Git ref/probe ID, non-UTF-8 or symlinked brief, missing API key, or a file error on one brief. The queue goes on with the next brief.
- `3`: every model tried was busy: rate limiting (`429`), transient overload (`500`/`502`/`503`/`504`), a timeout or dropped connection, or an exhausted run budget. One model that answered, rejected the request or could not be reached makes the brief exit `1` instead.

A model that returns HTTP `400` or `404` (for example an unknown or retired model ID) moves on to the next fallback model; `401` and `403` stop, since every model shares the key. Each `ApiError` carries `busy`, set from the status or by the transport (`transport_busy()` in `providers/base.py`), and a stream line longer than `MAX_LINE_BYTES` (8 MiB) ends the attempt.

GitHub Actions `::error::` annotations (with workflow-command escaping for `%`, `\r`, `\n`, `:`, and `,`) are emitted only when `GITHUB_ACTIONS` is set; local runs print standard errors to `stderr`.

### Provider interface (`review_ledger/providers/base.py`)

Providers implement the small `Provider` protocol (`name`, `api_key_env`, `default_model_env`, `terms_url`, `send(...)`, `probe(...)`) and return `ProviderResult` or `ProbeResult`. For the usage limits, a provider module also has `extract_usage(merged)`, which returns `total_tokens` (or Gemini's `totalTokenCount`) and, where the service reports it, `cost_usd`; the class says with `reports_cost` whether that price exists. Built-in providers registered in `review_ledger/providers/__init__.py`:

- **`gemini`** (`review_ledger/providers/gemini.py`): Gemini Developer API (`https://generativelanguage.googleapis.com/v1beta`, `x-goog-api-key` header, `GEMINI_API_KEY`, `GEMINI_MODEL`).
- **`grok`** (`review_ledger/providers/grok.py`): Grok / xAI Responses API (`https://api.x.ai/v1`, `Authorization: Bearer <XAI_API_KEY>`, `XAI_API_KEY`, `XAI_MODEL`).

Additional adapters (such as generic OpenAI-compatible or Anthropic transports) can register in `review_ledger/providers/__init__.py` without modifying `brief.py`.

#### Grok (xAI) provider (`review_ledger/providers/grok.py`)

- **Endpoints and auth**: Uses `POST https://api.x.ai/v1/responses` (the Responses API recommended by xAI for new integrations; Chat Completions `/v1/chat/completions` is deprecated/legacy) for `send()` and probe checks, and `GET https://api.x.ai/v1/models` for model listing in `probe()`. Authenticates with `Authorization: Bearer <XAI_API_KEY>`.
- **Stateless requests**: Sets `"store": false` on every request so single-turn review briefs are not unnecessarily retained on xAI servers (the Git repository holds the canonical `<ID>.response.json`).
- **Model resolution**: No model ID is hard-coded. Resolution follows the standard precedence chain: brief `model:` > `--model` > `config.json` `model` > `REVIEW_LEDGER_MODEL` > `XAI_MODEL`.
- **Reasoning, tools, and rendering**: Maps brief `thinking:` (`none`/`off`, `low`, `medium`, `high`, `xhigh`) to `reasoning: {"effort": ...}` (retried once without `reasoning` if HTTP 400 rejects `reasoning`); maps `code_execution: true` to `{"type": "code_interpreter"}` with `include: ["code_interpreter_call.outputs"]`, `search: true` to `{"type": "web_search"}`, and rejects `url_context: true`. Keeps raw responses (or raw SSE events when `stream: true`) canonical in `<ID>.response.json`. Renders visible text and any `reasoning` summary (`summary_text`) into `<ID>.md`, placing `## Reasoning summary` before the answer body so trailing structured JSON blocks remain last for `triage answer`, while keeping `encrypted_content` out of Markdown. Refusals (`content[].type == "refusal"`), `content_filter` stops, empty `output`, or reasoning-only truncations render empty and fail with diagnostic evidence in `<ID>.failed.json`.
- **Usage and cost mapping**: Normalizes `input_tokens`, `output_tokens`, `total_tokens`, `cached_tokens`, `reasoning_tokens`, server-side tool counters, and `cost_in_usd_ticks` (converted to `cost_usd = cost_in_usd_ticks / 1e10`) into both `summary["usage"]` and `ProviderResult.usage`.
- **Retries and errors**: Shares `call_with_retry()` from `base.py` (retrying HTTP `429` and `5xx`, honoring `Retry-After` headers and run budgets; treating `401` and other `4xx` as non-retryable failures; converting malformed or non-object JSON responses into `ApiError(0, ...)`).
- **Documentation consulted (2026-12-06)** (`docs.x.ai`, which redirects to `docs.grok.com`):
  - REST API overview & auth: `https://docs.x.ai/developers/rest-api-reference/inference`
  - Responses API reference: `https://docs.x.ai/developers/rest-api-reference/inference/responses`
  - Models list API reference: `https://docs.x.ai/developers/rest-api-reference/inference/models`
  - Migrating to Responses API: `https://docs.x.ai/developers/model-capabilities/text/comparison`
  - Best Practices Guide: `https://docs.x.ai/developers/model-capabilities/text/best-practices`
  - Reasoning (`reasoning.effort` & summaries): `https://docs.x.ai/developers/model-capabilities/text/reasoning`
  - Streaming (Responses API SSE events): `https://docs.x.ai/developers/model-capabilities/text/streaming`
  - Code execution tool (`code_interpreter`): `https://docs.x.ai/developers/tools/code-execution`
  - Cost tracking (`cost_in_usd_ticks`): `https://docs.x.ai/developers/cost-tracking`
  - API Pricing & Billing FAQ: `https://docs.x.ai/developers/pricing`, `https://docs.x.ai/developers/faq/billing`
  - Enterprise API Terms & Acceptable Use: `https://x.ai/legal/terms-of-service-enterprise`, `https://x.ai/legal/acceptable-use-policy`

---

## 2. Structured triage (`review_ledger/triage.py`)

### Schemas

Two JSON schemas are read from the answers of models. A third one, `review-decisions/1`, holds what a person decided ([below](#decisions-of-a-person-review-decisions1)).

1. **`review-findings/1`** (Reviewer A):
   - Required top-level keys: `schema`, `review_id` (short ID matching `ID_RE`), `reader`, `subject` (`commit`, non-empty list of non-blank `files`), `findings`.
   - Each finding requires `finding_id` (matching `ID_RE`), `file_line` (`path`, `path:line`, `path:a-b`, or `none`, supporting spaces in repository paths while requiring positive ASCII line numbers with `a <= b`), `severity` (`critical`, `high`, `medium`, `low`, `info`), `claim`, `verdict` (`defect`, `gap`, `question`, `confirmed`), `patch` (string or `null`), and optional boolean `decision_relevant`.
2. **`review-checks/1`** (Reviewer B):
   - Required top-level keys: `schema`, `review_id` (matching `ID_RE`), `checks_review` (matching `ID_RE` and findings `review_id`), `findings_sha256`, `subject_commit`, `reader`, `checks`, `new_findings`. The digest hashes the exact reviewed file bytes, including Markdown and line endings. `--legacy` permits historical checks that omit both provenance fields.
   - Each check requires `finding_id` (matching `ID_RE`), `verdict` (`agree`, `disagree`, `cannot_verify`), `reason`, and optional `file_line`.

### Markdown fence state machine

Markdown records often include Python code blocks, execution output (`text`), or `diff` blocks ahead of the JSON summary. `iter_fenced_blocks()` uses a line-by-line state machine compliant with CommonMark fenced blocks:
- Supports backtick (`` ` ``) and tilde (`~`) fences of length >= 3, with 0–3 leading spaces on opening and closing fences.
- Rejects backticks inside backtick fence info strings (the language label written after an opening `` ``` `` code fence) and ignores unclosed blocks at EOF in `iter_fenced_blocks()`.
- Only complete blocks whose language tag is `""` or `"json"` are inspected for review schemas; `load()` and `scan()` reject trailing unclosed JSON fences containing a review schema as well as Markdown records whose final schema block is malformed JSON (unless pinned in `known-invalid.json`).
- File suffix matching (`.json` / `.md`) is case-insensitive.

`expect_answer()` enforces strict single-block, last-in-file rules for Markdown records, skips fence checks for bare `.json` records, and validates hexadecimal `--commit` prefixes (`>= 7` hex chars). `scan()` rejects nonexistent or non-directory arguments, validates `--sample-size >= 0` upfront, deduplicates overlapping directories by resolved path, routes broken `.json` records mentioning a review schema through validation/`known-invalid.json`, and writes reports only after validation and pairing succeed. A repeated checker ID or a `.triage.md` filename collision fails the scan. Workflow scans use `--generated` to enforce the strict loader using the recorded file’s stem as the expected ID.

### Escalation and deterministic spot-checks

A finding is escalated for human review if any of the following hold:
- Checker verdict is `disagree` or the finding was `unchecked`.
- Checker verdict is `cannot_verify` and the finding's severity is in `escalation_severities` (default `critical`, `high`, `medium`; configurable via `--escalate-severities`).
- Checker verdict is `agree` and the finding's severity is `critical` or `high`. `--escalate-severities` does not change this.
- `decision_relevant` is `true`.
- It is selected by the deterministic SHA-256-seeded spot-check, which draws only from the findings the checker agreed with and no other rule escalated — repeatable audit sampling that uses the SHA-256 hash of the findings file (`1 + int(sha[:8], 16) % n` for the first pick, where `n` is the number of those findings) to pick the same subset of findings every time (`--sample-size`, default `1`).
- All `new_findings` raised by the checker are escalated.

In rendered Markdown:
- `## Escalated` lists every escalated finding and every new finding.
- `## Accepted` lists only findings where the checker answered `agree` and no escalation rule fired.
- `## Unverified (not escalated)` lists any low-severity `cannot_verify` findings that were not escalated, ensuring unverified items are never mislabelled as accepted.
- Header and table fields collapse whitespace/newlines and escape pipe characters so untrusted metadata cannot inject Markdown headings or break table structure.

Two readers agreeing is not proof, so a `critical` or `high` finding is escalated even when the checker answers `agree`; it never counts as accepted. The spot-check therefore draws from agreed `medium`, `low` and `info` findings only. When `--sample-size 0` turns the spot-check off and the review has findings, the report says so in its header, so a reader can tell that no agreed finding was sampled. The header also says when there was no accepted finding to sample.

### SHA-256 known-invalid allowlist

To preserve recorded answers without editing them, `triage scan --known PATH` accepts an allowlist pinning each malformed historical file by normalized path (relative to the working directory) and exact 64-hex SHA-256 digest. Duplicate normalized paths fail validation. The scanner reads, validates and hashes the same snapshot.

The allowlist must live outside the repository under review: a list inside `--root`, or inside the Git work tree of a scanned directory, is refused, so a change under review cannot add its own exceptions. Nothing is read by default. Earlier versions read `reviews/known-invalid.json` automatically; `triage scan` now only prints a note when it finds that file. Revision scans (`--revision`) never use an allowlist.

### Decisions of a person: `review-decisions/1`

Findings say what a reviewer claims, checks say what a second reviewer thinks of it. Neither says what a person decided. `review-decisions/1` (`review_ledger/decisions.py`) keeps that, so that somebody can later count how often each reviewer was right.

One record is one `.json` file for one findings file, by default `<review_id>.decisions.json` beside it:

| Field | Rule |
|---|---|
| `schema`, `review_id` | `review-decisions/1`, and the `review_id` of the findings |
| `findings_sha256` | SHA-256 of the exact bytes of the findings file; a changed file is refused |
| `decisions` | list with at least one entry, oldest first |
| `finding_id` | a finding of that file |
| `decision` | `accepted`, `wont_fix`, `rejected`, `duplicate` or `undecided` |
| `reason` | text on one line; needed for `rejected` and `wont_fix` |
| `duplicate_of` | the finding that is kept; needed for `duplicate`, not allowed otherwise |
| `decided_by`, `decided_at` | a name, and a UTC time such as `2026-12-25T09:30:00Z` |
| `evidence` | optional: a commit hash or an `https://` link to the fix |

**Entries are only added, and the newest entry of a finding counts.** A changed mind is a new entry, so the earlier one stays visible. `triage decide` writes only at the end of the list, and `decided_at` may not go backwards: when the last entry is ahead of this computer's clock, the new one gets the same time. In a Git work tree it also refuses to go on when an entry of the last commit is missing or changed. `triage check` and `triage scan` see one version of the file, so they cannot tell that somebody rewrote an entry and committed it; that shows in the Git diff, where an honest change only adds lines at the end.

**No model decides.** Decisions are read from a `.json` file only. A block with this schema inside a Markdown answer does not count, and `triage scan` says so. Nothing is guessed from a merged pull request either.

These questions were open when the format was made ([#96](https://github.com/javadzareei/review-ledger/issues/96)). Nobody had answered there yet, so the answers are ours, and the reasons are here to argue with:

1. **Are four decisions enough?** No, a fifth one is needed: `wont_fix`, for a finding that is right but not worth a change. Without it such a finding ends up under `accepted`, which looks like a fix that never came, or under `rejected`, which counts a correct reviewer as wrong. A decision answers whether the finding was right (`accepted`, `wont_fix`) or wrong (`rejected`), and keeps right-but-not-useful findings apart, because a reviewer that reports many of them costs time.
2. **Does a finding that nobody answered count against the reviewer?** No. It is left out of the share of right findings, and so is `undecided`: both say something about the people, not about the reviewer. The number of open findings belongs next to the share, so that a good share of only a few answers is not mistaken for a good reviewer.
3. **Two reviewers report the same fault. Who gets the credit?** Both. Each has its own findings file and is judged on that file alone; which one was first is chance, because they usually run at the same time. `duplicate` is for a fault that one reviewer reports twice: it names the finding that is kept and is left out of the share, so that saying the same thing twice earns nothing. A duplicate cannot point to another duplicate, because then no finding would be kept.

Not covered yet: the `new_findings` of a checks record. They live in another file with another digest, so `triage decide` refuses their IDs.

---

## 3. GitHub Actions trust model

The workflow templates in `examples/workflows/` use `workflow_dispatch`, read-only `contents: read` tokens, full commit SHAs for all GitHub Actions dependencies, and immutable checkouts (`--revision "$GITHUB_SHA"`). Both templates install `review-ledger` from a full 40-hex commit SHA (`vars.REVIEW_LEDGER_COMMIT`) rather than from the reviewed tree, and unattended triggers ship commented out until a repository defines its policy. In `review-briefs.yml`, the secret-bearing job runs only on the protected default branch behind the `review-provider` environment (configured with required reviewers), reads its attachment allowlist from `vars.REVIEW_ATTACHMENT_POLICY` outside the reviewed tree, disables provider-side tools, and uploads validated outputs as a short-lived artifact for human review. In `review-triage.yml`, manual runs perform read-only `--generated` validation of `reviews/queue/answers` at `$GITHUB_SHA`, and optional report artifact publishing (`publish: true`) is restricted to the protected default branch.
