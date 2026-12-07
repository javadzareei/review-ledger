# Contributing to review-ledger

Thank you for your interest in contributing to `review-ledger`.

## Development setup

Requires Python 3.11 or newer.

```bash
python -m pip install -e ".[dev]"
```

## Quality gates

Run both linting and the test suite before submitting changes:

```bash
ruff check .
python -m pytest -q
```

## Guidelines

1. **Standard library only at runtime.** Do not add third-party runtime dependencies to `pyproject.toml`. Dev-only tooling belongs under `[project.optional-dependencies].dev`.
2. **Type hints and docstrings.** Every public function and method must include type annotations, a concise docstring, and unit tests.
3. **Offline deterministic tests.** Tests must never make live network calls or depend on real API keys. Use fake transports or mocks for HTTP boundaries and synthetic fixtures for review records.
4. **Provider terms compliance.** Any provider adapter must cite the provider's official terms URL in its definition and respect documented rate limits, retry headers, and access controls. Never add code that circumvents rate limits, geographic restrictions, licences, or access controls.
5. **Security and provenance invariants.** Preserve attachment allowlist and path safety (external policy approval, no traversal, no symlinks, deny list enforcement), keep secrets out of logs and saved files, and keep recorded answers immutable. See [SECURITY.md](SECURITY.md) for threat model notes and vulnerability reporting.
6. **English only.** Write all code, comments, docstrings, documentation, tests, and commit messages in English.

## Where to start

See [ROADMAP.md](ROADMAP.md) for a list of well-scoped good first issues and [docs/ROADMAP.md](docs/ROADMAP.md) for longer-term milestones.
