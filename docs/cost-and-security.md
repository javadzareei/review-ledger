# Cost, provider terms, and security

## Cost, provider terms, and security

- **API cost and quota:** Combining large attachments (up to `400,000` characters) with reasoning models, high reasoning effort (`thinking: high` or `xhigh`), and server-side tools (`code_execution: true` / `search: true`) can consume substantial quota or incur significant API charges. On Grok (xAI), reasoning tokens are billed as output tokens, long-context prompts above a model's threshold are billed at higher rates, and server-side tools (`code_interpreter`, `web_search`) carry per-invocation fees in addition to tokens (see [xAI API Pricing](https://docs.x.ai/developers/pricing)); when returned by the API, `usage.cost_in_usd_ticks` is converted to `cost_usd` in `<ID>.md`. When testing, start with smaller attachments, lower `thinking`, and `code_execution: false`.
- **Limit what one run can use.** `--max-tokens-per-run 200000` stops a run once its requests have used that many tokens.
  `--max-cost-usd 0.50` does the same with the cost that the provider reports. Only `grok` reports one, so a cost limit
  refuses `gemini` briefs with exit code `2`.
  - The limit is checked before each brief, not inside one. The last brief that is sent can pass it, with its retries and
    fallback models. The other briefs wait for the next run, and the output says why.
  - Refused, truncated and broken answers count too. After a request without a token count or cost, for example a timeout,
    nothing more is sent, because the limit can no longer be checked. Only an HTTP error without any answer counts as zero.
    If a provider charges for a request that it refuses with an error, a cost limit does not see that fee. xAI lists a fee
    for requests that it stops under its usage guidelines (see [xAI API Pricing](https://docs.x.ai/developers/pricing)).
  - A run does not know what earlier runs used, so also set a spending limit in your provider account.
  - In CI, put the limit on the command line: with `--revision`, `config.json` comes from the reviewed commit.
- **Gemini terms and data retention.** Where Google's unpaid data-use terms apply,
  submitting sensitive, confidential, or personal material is prohibited. Check billing for
  the actual Cloud project, the applicable data-use terms and the supported region before sending
  repository material. [Gemini API Additional Terms](https://ai.google.dev/gemini-api/terms)
- **Grok API terms and data retention.** Before sending repository material, check your plan,
  billing, region, and the agreement governing confidentiality, processing and retention.
  The runner requests `store: false` in the Responses API. Check your API agreement for any other
  applicable retention and processing. [Grok API terms](https://x.ai/legal/terms-of-service-enterprise)
- **Attachment and output controls.** An external JSON policy approves exact repository-relative
  attachment paths. An omitted policy approves zero attachments. Known credential patterns and
  configured provider keys are checked before sending (a key value shorter than 16 characters, such as
  a `test` placeholder, is ignored). The runner redacts matches from responses, diagnostics and
  triage reports before saving them, including raw-response projections. Each attached file sits
  between a start and an end line that carry a fresh random tag, so a file cannot fake its own end
  and pass text off as instructions. Files are opened without following symbolic links. Model and
  file text printed to the terminal or a CI log shows control characters as escapes such as `\x1b`.
  Inspect the input and output
  yourself for confidential material that does not match a credential pattern. Keep the checkout and
  approved output directories writable only by trusted users during a run.
- **Review authority.** Prompts, answers, triage reports and suggested patches are untrusted review
  material. A triage classification, including reviewer agreement, is a signal for a human reviewer.
  Apply a suggested patch only after a human authorizes it.
- **GitHub Actions.** The templates use immutable checkouts, full action SHAs and read-only
  repository tokens. One job is the exception: `comment` in `review-comment.yml` may write to pull requests.
  Configure the `review-provider` environment with required reviewers and deployment rules limited to the
  protected default branch before adding its provider secret or enabling the brief workflow. Use this workflow only if your repository plan supports those controls.
  The workflow reads its attachment policy from the approved environment and disables provider-side
  tools. Unattended triggers ship disabled. Triage without publishing uses read-only validation.
  The protected default branch can generate artifacts containing only the validated output files.
  Inspect artifacts before adding any record to Git, and restrict access and retention to suit the data.
  [GitHub environment protection rules](https://docs.github.com/en/actions/reference/workflows-and-actions/deployments-and-environments)

