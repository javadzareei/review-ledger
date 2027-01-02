# review-ledger

Two AI reviewers check each other, and you read only the disagreements.
One model reviews your code and writes structured findings; a second model
verifies each finding against the same files. Triage then separates what a
person must read from what both models agree on, and every record is kept
in Git with its hashes, so a review can be checked later.

Install it with `pip install review-ledger`, then follow the quickstart in
the [README](https://github.com/javadzareei/review-ledger#readme).

## Pages

- [Design and architecture](DESIGN.md) — how the records, the triage and
  the safety rules fit together.
- [Roadmap](ROADMAP.md) — what is planned next.
- [OpenAI and Anthropic providers](upgrades/openai-and-anthropic-providers.md)
  — the plan for supporting more providers (under "Plans").
