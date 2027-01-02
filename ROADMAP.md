# review-ledger roadmap

See [docs/ROADMAP.md](docs/ROADMAP.md) for longer-term milestones.

<!-- status:start -->
## Current status

Last reviewed: 2026-12-30. This section lists the open issues and pull requests on that date, so you can see what is known, what is being worked on and where help is welcome. The issue tracker is always more current: [open issues](https://github.com/javadzareei/review-ledger/issues), [good first issues](https://github.com/javadzareei/review-ledger/issues?q=is%3Aopen+is%3Aissue+label%3A%22good+first+issue%22), [help wanted](https://github.com/javadzareei/review-ledger/issues?q=is%3Aopen+is%3Aissue+label%3A%22help+wanted%22).

### In progress

Pull requests under review or being revised:

- [#15](https://github.com/javadzareei/review-ledger/pull/15) Implement OpenAI-compatible provider adapter
- [#35](https://github.com/javadzareei/review-ledger/pull/35) Draw spot-check from an unseen seed and reject extra schema fences
- [#127](https://github.com/javadzareei/review-ledger/pull/127) accuracy: leave divergent decision records out of the counts
- [#128](https://github.com/javadzareei/review-ledger/pull/128) feat: import SARIF findings into the review ledger

### Known problems

Confirmed bugs. A fix is welcome for any of them; comment on the issue first so two people do not do the same work.

- [#33](https://github.com/javadzareei/review-ledger/issues/33) Spot-check is predictable from the findings file, and a later fence hides an earlier one (help wanted) - pull request #35 open

### Good first issues

Small, self-contained tasks with acceptance criteria, suitable for a first contribution.

- [#40](https://github.com/javadzareei/review-ledger/issues/40) Move CI off GitHub Actions that target the deprecated Node.js 20 (help wanted)

### Help wanted

Larger tasks where outside help is especially welcome.

- [#2](https://github.com/javadzareei/review-ledger/issues/2) OpenAI-compatible provider adapter
- [#3](https://github.com/javadzareei/review-ledger/issues/3) Anthropic Messages provider adapter
- [#24](https://github.com/javadzareei/review-ledger/issues/24) Blind cross-verification between models
- [#61](https://github.com/javadzareei/review-ledger/issues/61) Add OpenAI-compatible and Anthropic providers
- [#97](https://github.com/javadzareei/review-ledger/issues/97) Import findings from a SARIF file - pull request #128 open

### Other planned improvements

Accepted ideas and maintenance work that is not scheduled yet.

- [#96](https://github.com/javadzareei/review-ledger/issues/96) Track record: which AI reviewer was right, and how often
- [#131](https://github.com/javadzareei/review-ledger/issues/131) Keep the results of the spot-check, to see how often two agreeing models are wrong

<!-- status:end -->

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
