#!/usr/bin/env bash
# Fail-closed release gate (MVP-030): check, unit, integration and process E2E (3 repetitions).
# Every step records its command, exit code and full log under ${DKMS_CI_LOG_ROOT:-.ci-logs}/verify-<epoch>-<pid>/.
# Stops at the first failing step and exits non-zero. Never marks a skipped step as passed.
set -uo pipefail
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"
export PATH="$HOME/.local/bin:$PATH"
# Fail closed: the release gate requires at least 3 consecutive green e2e runs. Refuse before running anything.
REPEAT="${DKMS_E2E_REPEAT:-3}"
if ! [[ "$REPEAT" =~ ^[1-9][0-9]*$ ]] || [ "$REPEAT" -lt 3 ]; then
  echo "verify: DKMS_E2E_REPEAT must be an integer >= 3 for the release gate (got '$REPEAT'); nothing was run" >&2
  echo "verify: for a single local e2e run use 'make test-e2e' with DKMS_E2E_REPEAT=1 instead" >&2
  exit 2
fi
OUT="${DKMS_CI_LOG_ROOT:-$REPO_ROOT/.ci-logs}/verify-$(date +%s)-$$"
mkdir -p "$OUT"
SUMMARY="$OUT/summary.txt"
printf 'e2e_repeat=%s\n' "$REPEAT" >"$SUMMARY"
rc=0
for step in check test-unit test-integration test-e2e; do
  cmd="make $step"
  echo "verify: $cmd" >&2
  DKMS_E2E_REPEAT="$REPEAT" $cmd >"$OUT/$step.log" 2>&1
  code=$?
  printf '%s\t%s\texit=%s\tlog=%s\n' "$step" "$cmd" "$code" "$OUT/$step.log" >>"$SUMMARY"
  echo "$code" >"$OUT/$step.exit"
  if [ "$code" -ne 0 ]; then
    rc=$code
    echo "verify: FAILED at $step (exit $code); later steps NOT run" >&2
    for rest in check test-unit test-integration test-e2e; do
      [ -e "$OUT/$rest.exit" ] || printf '%s\tNOT RUN\n' "$rest" >>"$SUMMARY"
    done
    break
  fi
done
cat "$SUMMARY" >&2
echo "verify: artifacts in $OUT (overall exit $rc)" >&2
exit "$rc"
