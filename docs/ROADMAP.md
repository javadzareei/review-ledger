# Roadmap

`review-ledger` 0.6.0 provides the provider-neutral brief runner, `brief new` for writing the briefs of a review, the Gemini REST and Grok (xAI) Responses API transports, the structured triage engine (`review-findings/1` and `review-checks/1`), the record of what a person decided (`review-decisions/1`) and how often each reviewer was right, the import of review comments from GitHub, the summary comment on a pull request, and the unified CLI.

See [ROADMAP.md](https://github.com/javadzareei/review-ledger/blob/main/ROADMAP.md) for current good first issues.

## Planned milestones

### Additional providers and richer configuration
- OpenAI-compatible Chat Completions / Responses provider adapter (`review_ledger/providers/openai_compat.py`).
- Anthropic Messages API provider adapter (`review_ledger/providers/anthropic.py`).
- Support for reading default settings from `pyproject.toml` (`[tool.review_ledger]`) in addition to `<queue>/config.json`.

### Interoperability and reporting
- Export JSON Schema files for `review-findings/1` and `review-checks/1`.
