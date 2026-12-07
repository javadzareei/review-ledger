# review-ledger roadmap

See [docs/ROADMAP.md](docs/ROADMAP.md) for longer-term milestones.

## Good first issues

These self-contained tasks are good entry points for outside contributors. Each requires Python 3.11+ standard library only at runtime, type hints, docstrings, and offline unit tests.

1. **OpenAI-compatible provider adapter**  
   Implement `review_ledger/providers/openai_compat.py` conforming to the `Provider` protocol with `OPENAI_API_KEY`, `OPENAI_BASE_URL`, `OPENAI_MODEL`, retry-after handling, and `GET /v1/models` probing.  
   Cite the official API terms URL, register `"openai"` in `review_ledger/providers/__init__.py`, and cover error and completion states with offline tests.

2. **Anthropic Messages provider adapter**  
   Implement `review_ledger/providers/anthropic.py` using `urllib.request` with `ANTHROPIC_API_KEY`, `ANTHROPIC_MODEL`, extended thinking configuration, and SSE streaming.  
   Preserve partial chunks on mid-stream errors, map completion states cleanly, and cite the official API terms URL.

3. **JSON output flag for `review-ledger brief probe`**  
   Add a `--json` flag to `review-ledger brief probe` so callers can pipe structured probe results into `jq` or CI checks without writing files to disk.  
   Document the output structure and cover both Gemini and Grok probe fixtures in offline unit tests.

4. **JSON Schema export command (`review-ledger triage schema`)**  
   Add a subcommand that prints formal JSON Schema Draft 2020-12 definitions for `review-findings/1` and `review-checks/1`.  
   Verify the exported schemas stay aligned with `review_ledger.triage.validate()` across valid and invalid fixtures.

5. **Configurable extra deny patterns for attachments**  
   Allow `<queue>/config.json` to define `extra_deny_attach` regex patterns applied in addition to the built-in `DENY_ATTACH` guardrails without weakening defaults.  
   Validate invalid patterns with exit code `2` and test path matching across nested directories.

6. **Summary JSON output for `review-ledger triage scan`**  
   Add a `--summary-json PATH` option to `review-ledger triage scan` emitting aggregate counts of validated records, paired triages, escalated items, known-invalid matches, and errors.  
   Enforce the same root-containment and no-symlink checks used for triage Markdown outputs.

7. **Add per-run token and cost caps**  
   Support optional per-run token or estimated cost limits in queue configuration and external run policies alongside `--max` and `--budget-minutes`.  
   Stop before dispatching the next brief when a run would exceed the configured limit and report the reason clearly.

8. **Verify distribution archive contents in CI**  
   Add a CI check that inspects the built wheel and sdist member lists to assert only expected package, license, and metadata files are included.  
   Fail the build if unexpected temporary, cache, or non-public development files appear in either archive.
