# review-ledger

Two AI reviewers check each other, and you read only the disagreements.
One model reviews your code and writes structured findings; a second model
verifies each finding against the same files. Triage then separates what a
person must read from what both models agree on, and every record is kept
in Git with its hashes, so a review can be checked later.

Install it with `pip install review-ledger`, then follow the quickstart in
the [README](https://github.com/javadzareei/review-ledger#readme).

## Pages

- [Providers](providers.md) — endpoints, API key and model environment
  variables, and provider notes.
- [GitHub](github.md) — export to Code Scanning, import review comments,
  and the summary comment on a pull request.
- [Reference](reference.md) — the CLI reference, configuration, brief front
  matter, defaults and limits, and exit codes.
- [Cost, provider terms, and security](cost-and-security.md) — read this
  before you send your own code to a provider.
- [Troubleshooting](troubleshooting.md) — failed briefs, exit code 2,
  skipped briefs and triage errors.
- [Design and architecture](DESIGN.md) — how the records, the triage and
  the safety rules fit together.
- [Roadmap](ROADMAP.md) — what is planned next.
- [OpenAI and Anthropic providers](upgrades/openai-and-anthropic-providers.md)
  — the plan for supporting more providers (under "Plans").
