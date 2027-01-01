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

The pages in `docs/` also build into a documentation site. To see a change to
them the way the site shows it (the site tools need Python 3.11 or newer; the
Docs workflow uses 3.13):

```bash
pip install -r .github/requirements-docs.txt
PYTHONPATH=tools zensical build --clean --strict
python tools/check_docs_site.py
```

The site is written to `site/` (not committed); open `site/index.html`, or run
`PYTHONPATH=tools zensical serve` for a preview that reloads. Write the pages
for GitHub as before. A new page also needs a line under `nav` in
`mkdocs.yml`.

## Guidelines

1. **Standard library only at runtime.** Do not add third-party runtime dependencies to `pyproject.toml`. Dev-only tooling belongs under `[project.optional-dependencies].dev`.
2. **Type hints and docstrings.** Every public function and method must include type annotations, a concise docstring, and unit tests.
3. **Offline deterministic tests.** Tests must never make live network calls or depend on real API keys. Use fake transports or mocks for HTTP boundaries and synthetic fixtures for review records.
4. **Provider terms compliance.** Any provider adapter must cite the provider's official terms URL in its definition and respect documented rate limits, retry headers, and access controls. Never add code that circumvents rate limits, geographic restrictions, licences, or access controls.
5. **Security and provenance invariants.** Preserve attachment allowlist and path safety (external policy approval, no traversal, no symlinks, deny list enforcement), keep secrets out of logs and saved files, and keep recorded answers immutable. See [SECURITY.md](SECURITY.md) for threat model notes and vulnerability reporting.
6. **English only.** Write all code, comments, docstrings, documentation, tests, and commit messages in English.

## Where to start

See [ROADMAP.md](ROADMAP.md) for a list of well-scoped good first issues and [docs/ROADMAP.md](docs/ROADMAP.md) for longer-term milestones.

## Changelog line

Please do not edit `CHANGELOG.md` in a pull request. Instead, fill in the
"Changelog line" section of the pull request description with one sentence
for users, or `none` for tests, CI and docs-only changes. The maintainer adds
these lines to `CHANGELOG.md` at release time, so pull requests merged on the
same day never conflict there.

## Recognition

Every merged pull request is credited in [CONTRIBUTORS.md](CONTRIBUTORS.md) and
in the release notes, and issue reports, reviews and discussion count as
contributions too. [GOVERNANCE.md](GOVERNANCE.md#recognition) has the details.

## Code of Conduct

Everyone who takes part in this project is expected to follow the [Code of Conduct](CODE_OF_CONDUCT.md).
