# Roadmap

`review-ledger` 0.1.0 establishes the provider-neutral brief runner, the Gemini REST and Grok (xAI) Responses API transports, the structured triage engine (`review-findings/1` and `review-checks/1`), and the unified CLI.

See [ROADMAP.md](../ROADMAP.md) for current good first issues.

## Planned milestones

### 0.2.0 — Additional providers and richer configuration
- OpenAI-compatible Chat Completions / Responses provider adapter (`review_ledger/providers/openai_compat.py`).
- Anthropic Messages API provider adapter (`review_ledger/providers/anthropic.py`).
- Support for reading default settings from `pyproject.toml` (`[tool.review_ledger]`) in addition to `<queue>/config.json`.
- Configurable attachment deny-list additions (never weakening the built-in defaults) and optional per-run token/cost caps.

### 0.3.0 — Interoperability and reporting
- Export JSON Schema files for `review-findings/1` and `review-checks/1`.
- Optional SARIF (Static Analysis Results Interchange Format, used by GitHub Code Scanning) output format from `review-ledger triage triage`.
- `review-ledger triage init-brief` helper to scaffold a brief with pinned `git rev-parse HEAD` commit metadata.
