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
{ read -r first; read -r second; read -r spare; } < "$input/models.txt"

send() { # $1 = brief, $2 = policy, then the models in the order of choice. Sets answered_by.
  local brief="$1" policy="$2" model status why
  shift 2
  for model in "$@"; do
    # In Actions the package reads its input from a commit only. This one stays on the runner.
    git add -f reviews/queue
    git -c user.name=live-check -c user.email=live-check@example.invalid commit -q --allow-empty -m "Input for $brief"
    status=0
    python -m review_ledger brief run --only "$brief" --model "$model" --policy "$policy" \
      --revision "$(git rev-parse HEAD)" --budget-minutes 20 || status=$?
    if [[ "$status" = 0 ]]; then
      echo "- $brief: answered by \`$model\`" >> "$summary"
      answered_by="$model"
      return
    fi
    why="$(python -c 'import json, sys; print(" ".join(json.load(open(sys.argv[1]))["error"].split()))' \
      "$answers/$brief.failed.json" 2>/dev/null)" || why=""
    if [[ "$status" != 3 ]]; then
      echo "::error::$brief failed on $model with exit code $status. ${why:-The log above says why.}"
      exit "$status"
    fi
    echo "::notice::$model was busy, too slow or out of free quota ($brief). $why"
  done
  echo "::notice::No model answered $brief, so there is no result this time."
  exit 0
}

send REV-001 "$input/policy-1.json" "$first" "$second" "$spare"
# The checker must be another model than the reviewer.
checkers=()
for model in "$second" "$spare" "$first"; do
  [[ "$model" = "$answered_by" ]] || checkers+=("$model")
done
send CHK-001 "$input/policy-2.json" "${checkers[@]}"

# What a model writes can break the record format. That is worth a look, but it is not a fault of the transport.
report="$answers/CHK-001.triage.md"
if python -m review_ledger triage scan "$answers" --generated --write && [[ -f "$report" ]]; then
  cat "$report" >> "$summary"
else
  echo "::warning::Both models answered, but the two records did not pass the triage. The answers are in the artifact."
fi
