# Security Policy

## Reporting a Vulnerability

Please **do not** report security vulnerabilities through public GitHub issues, pull requests, or discussions.

Instead, report vulnerabilities privately using **GitHub Security Advisories** ("Report a vulnerability" under the repository's **Security** tab).

Please include:

- A clear description of the issue and the affected command or module.
- Minimal reproduction steps or a synthetic proof of concept.
- Relevant `review-ledger` version, Python version, and operating system details.

We aim to acknowledge reports within 7 days and coordinate a fix before public disclosure.

## Scope and Threat Model Notes

`review-ledger` is designed around append-only review records, external attachment approval, path safety, and secret redaction. Please keep these boundaries in mind:

- **Record integrity.** If either the saved Markdown or the raw response differs from its manifest hash, `brief run` rewrites both files from the saved attempt and continues silently. A repository writer can change both the records and the manifest. Preserve Git history, protect the branch against force pushes and require independent review of record changes.
- **Prompt injection.** An approved attachment can contain instructions that steer a model. Delimiters help identify file content but cannot prevent a model from following those instructions. When a second reviewer sees the first answer, it can also inherit misleading instructions. Verify findings against the original source before acting on them.
- **External attachment allowlist required.** `review-ledger brief run` requires an explicit JSON policy file outside the reviewed repository to approve exact repository-relative attachment paths; without a policy, zero attachments are approved. Built-in path-traversal, symlink, and sensitive-path checks (`.env`, `secrets/`, `*.key`, `*.pem`, `.git`) are defense-in-depth guardrails, not a substitute for reviewing approved files.
- **Credential scanning and redaction are pattern-based.** The runner checks for configured provider keys and recognizable credential formats before sending and redacts matches from saved responses, diagnostics, and failure records. It cannot detect arbitrary confidential text, proprietary code, or personal data; inspect inputs and outputs yourself before sending or publishing them.
- **Model output has no authority.** Prompts, model answers, triage reports, and suggested patches are untrusted review material. Agreement between reviewers is a signal for a human reviewer, never authorization to apply a patch or trust a claim automatically.
- **Provider terms and data retention.** Review your plan, billing, region, and data-use terms before sending repository material to an external API. Where Google's unpaid Gemini terms apply, submitting sensitive, confidential, or personal material is prohibited. The Grok provider sends `"store": false`, but check your xAI agreement for any other retention or processing terms.
- **GitHub Actions templates.** The example workflows use immutable checkouts (`--revision "$GITHUB_SHA"`), SHA-pinned actions, read-only `contents: read` tokens, and disabled unattended triggers. Protect your default branch and require human reviewers on the `review-provider` environment before storing API keys or running `review-briefs.yml`.
