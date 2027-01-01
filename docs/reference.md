# Reference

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
| Tokens and cost of a run (`--max-tokens-per-run`, `--max-cost-usd`) | no limit | Checked before each brief, so one brief can pass it ([details](cost-and-security.md#cost-provider-terms-and-security)) |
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

