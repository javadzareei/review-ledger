# Providers

## Providers

| Provider | Endpoint | API key env var | Default model env var | Terms |
|---|---|---|---|---|
| `gemini` | `https://generativelanguage.googleapis.com/v1beta` (`generateContent` / `streamGenerateContent`) | `GEMINI_API_KEY` | `GEMINI_MODEL` | [Gemini API Terms](https://ai.google.dev/gemini-api/terms) |
| `grok` | `https://api.x.ai/v1/responses` (`GET /v1/models` for `probe`) | `XAI_API_KEY` | `XAI_MODEL` | [xAI Enterprise Terms](https://x.ai/legal/terms-of-service-enterprise) |

- **Shared model env var:** `REVIEW_LEDGER_MODEL` applies to whichever provider is active (and takes precedence over `GEMINI_MODEL` and `XAI_MODEL`).
- **Grok (`grok`) notes:** Uses the xAI Responses API (`POST /v1/responses`) with `Authorization: Bearer <XAI_API_KEY>` and `"store": false` (stateless single-turn briefs). Renders any returned reasoning summary under `## Reasoning summary` before the answer body (omitting `encrypted_content`, which stays in `<ID>.response.json`), and maps `usage` tokens plus `cost_in_usd_ticks` (`cost_usd`) into the answer metadata.
- **Verification scope:** The `grok` provider (like `gemini`) is verified offline with synthetic fixtures in automated tests and has not been tested against the live xAI API in this repository.

