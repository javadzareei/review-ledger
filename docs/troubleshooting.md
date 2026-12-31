# Troubleshooting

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

