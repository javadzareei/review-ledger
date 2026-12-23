#!/usr/bin/env bash
# Sends the two briefs from live_provider_briefs.py to the real provider.
set -euo pipefail
cd "$(dirname "$0")/.."
summary="${GITHUB_STEP_SUMMARY:-/dev/stdout}"
answers=reviews/queue/answers

if [[ -z "${GEMINI_API_KEY:-}" ]]; then
  echo "::notice::No GEMINI_API_KEY in the environment live-provider, so nothing was sent."
  exit 0
fi
input="$(python scripts/live_provider_briefs.py)"
{ read -r first; read -r second; } < "$input/models.txt"

send() { # $1 = brief, $2 = model, $3 = policy
  local status=0
  # In Actions the package reads its input from a commit only. This one stays on the runner.
  git add -f reviews/queue
  git -c user.name=live-check -c user.email=live-check@example.invalid commit -q -m "Input for $1"
  python -m review_ledger brief run --only "$1" --model "$2" --policy "$3" --revision "$(git rev-parse HEAD)" \
    --budget-minutes 15 || status=$?
  if [[ "$status" = 3 ]]; then
    echo "::notice::$2 was busy or the free quota is used up ($1). Nothing is wrong with the package."
    exit 0
  fi
  if [[ "$status" != 0 ]]; then
    local why=""
    why="$(python -c 'import json, sys; print(" ".join(json.load(open(sys.argv[1]))["error"].split()))' \
      "$answers/$1.failed.json" 2>/dev/null)" || true
    echo "::error::$1 failed on $2 with exit code $status. ${why:-The log above says why.}"
    exit "$status"
  fi
  echo "- $1: answered by \`$2\`" >> "$summary"
}

send REV-001 "$first" "$input/policy-1.json"
send CHK-001 "$second" "$input/policy-2.json"

# What a model writes can break the record format. That is worth a look, but it is not a fault of the transport.
report="$answers/CHK-001.triage.md"
if python -m review_ledger triage scan "$answers" --generated --write && [[ -f "$report" ]]; then
  cat "$report" >> "$summary"
else
  echo "::warning::Both models answered, but the two records did not pass the triage. The answers are in the artifact."
fi
