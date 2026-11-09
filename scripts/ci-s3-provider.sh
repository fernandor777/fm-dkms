#!/usr/bin/env bash
# S3 provider contract run (MVP-032f). Modeled on scripts/ci-gateway.sh and scripts/ci-e2e.sh.
#
# Starts a uniquely named Compose project (dkms-s3p-<ts>-<pid>) from compose.test.yaml with profile
# `s3-provider`: SeaweedFS (pinned image, auth enabled through infra/seaweedfs/s3.json), the
# storage-init-sw bucket step and the test-s3-provider runner. The runner executes
# tests/integration/test_s3_adapter.py and tests/s3_provider against SeaweedFS only.
#
# This is a TEST CONTAINER SERVER, not a production provider. Real-provider smoke is deferred
# (docs/s3-provider-smoke.md). A trap saves ps.txt, compose.log, exit_code.txt and
# teardown_exit_code.txt, then removes ONLY this project with `down -v --remove-orphans`.
# The `--profile s3-provider` flag is required on teardown: without it Compose leaves the
# profiled services behind. Exit 3 when the suite passed but teardown failed.
#
# Usage: scripts/ci-s3-provider.sh        (or `make test-s3-provider`)
# Env:   DKMS_CI_LOG_ROOT (default ./.ci-logs)
# Logs:  <log root>/<project>/
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"
export PATH="$HOME/.local/bin:$PATH"

PROJECT="dkms-s3p-$(date +%s)-$$"
export DKMS_TEST_RUN_ID="$PROJECT"
LOG_DIR="${DKMS_CI_LOG_ROOT:-$REPO_ROOT/.ci-logs}/$PROJECT"
COMPOSE=(docker compose -p "$PROJECT" -f compose.test.yaml --profile s3-provider)

cleanup() {
  local rc=$?
  set +e
  mkdir -p "$LOG_DIR"
  "${COMPOSE[@]}" ps -a >"$LOG_DIR/ps.txt" 2>&1
  "${COMPOSE[@]}" logs --no-color --timestamps >"$LOG_DIR/compose.log" 2>&1
  echo "$rc" >"$LOG_DIR/exit_code.txt"
  "${COMPOSE[@]}" down -v --remove-orphans --timeout 20 >"$LOG_DIR/down.log" 2>&1
  local down_rc=$?
  echo "$down_rc" >"$LOG_DIR/teardown_exit_code.txt"
  echo "ci-s3-provider: project $PROJECT logs saved to $LOG_DIR (teardown exit $down_rc, suite exit $rc)" >&2
  if [[ "$down_rc" -ne 0 ]]; then
    echo "ci-s3-provider: TEARDOWN FAILED (exit $down_rc): project $PROJECT may have leaked containers or networks." >&2
    echo "ci-s3-provider: manual cleanup: docker compose -p $PROJECT -f compose.test.yaml --profile s3-provider down -v --remove-orphans" >&2
    if [[ "$rc" -eq 0 ]]; then
      rc=3
    fi
  fi
  exit "$rc"
}
trap cleanup EXIT
trap 'exit 130' INT TERM

mkdir -p "$LOG_DIR"
echo "ci-s3-provider: project $PROJECT"
"${COMPOSE[@]}" build test-s3-provider storage-init-sw
# SeaweedFS is pulled by digest (compose.test.yaml); it is not built. Healthy means the S3 port
# answers an unsigned request with 403 (auth on). The bucket is created by storage-init-sw, which
# must exit 0 before the runner starts.
"${COMPOSE[@]}" up -d --wait seaweedfs
"${COMPOSE[@]}" run --rm --no-deps storage-init-sw

set +e
"${COMPOSE[@]}" run --rm --no-deps test-s3-provider >"$LOG_DIR/run.log" 2>&1
rc=$?
set -e
cat "$LOG_DIR/run.log"
printf 'command: pytest -v tests/integration/test_s3_adapter.py tests/s3_provider\nexit=%s\n' "$rc" >"$LOG_DIR/run.exit"
if [[ "$rc" -ne 0 ]]; then
  echo "ci-s3-provider: S3 provider tests exit=$rc" >&2
  exit "$rc"
fi

# A green run must execute every test: no skips, xfails or xpasses are accepted.
if grep -Eq '[0-9]+ (skipped|xfailed|xpassed|deselected)' "$LOG_DIR/run.log"; then
  echo "ci-s3-provider: FAIL: the run skipped, xfailed or deselected tests" >&2
  grep -E '[0-9]+ (skipped|xfailed|xpassed|deselected)' "$LOG_DIR/run.log" >&2
  exit 4
fi
adapter="$(grep -c '^tests/integration/test_s3_adapter.py::.* PASSED' "$LOG_DIR/run.log" || true)"
provider="$(grep -c '^tests/s3_provider/.* PASSED' "$LOG_DIR/run.log" || true)"
echo "ci-s3-provider: passed tests: test_s3_adapter.py=$adapter, tests/s3_provider=$provider"
echo "ci-s3-provider: all S3 provider checks passed (project $PROJECT)"
exit 0
