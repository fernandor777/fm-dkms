#!/usr/bin/env bash
# Opt-in real worker/model integration proof against disposable PostgreSQL and S3 services.
# The Compose project is unique and internal-network-only; cleanup removes only this project.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

PROJECT="dkms-ml-test-$(date +%s)-$$"
export DKMS_TEST_RUN_ID="$PROJECT"
LOG_DIR="${DKMS_CI_LOG_ROOT:-$REPO_ROOT/.ci-logs}/$PROJECT"
COMPOSE=(docker compose -p "$PROJECT" -f compose.test.yaml)

cleanup() {
  local rc=$?
  set +e
  mkdir -p "$LOG_DIR"
  "${COMPOSE[@]}" ps -a >"$LOG_DIR/ps.txt" 2>&1
  "${COMPOSE[@]}" logs --no-color --timestamps >"$LOG_DIR/compose.log" 2>&1
  echo "$rc" >"$LOG_DIR/exit_code.txt"
  "${COMPOSE[@]}" --profile ml-integration down -v --remove-orphans --timeout 20 >"$LOG_DIR/down.log" 2>&1
  local down_rc=$?
  echo "$down_rc" >"$LOG_DIR/teardown_exit_code.txt"
  echo "ml integration: project $PROJECT logs saved to $LOG_DIR (teardown exit $down_rc, test exit $rc)" >&2
  if [[ "$down_rc" -ne 0 ]]; then
    echo "ml integration: TEARDOWN FAILED (exit $down_rc): project $PROJECT may have leaked containers, volumes or ports." >&2
    echo "ml integration: manual cleanup: docker compose -p $PROJECT -f compose.test.yaml --profile ml-integration down -v --remove-orphans" >&2
    # A failed teardown must not leave a green run; a failing test keeps its own exit code.
    if [[ "$rc" -eq 0 ]]; then
      rc=3
    fi
  fi
  exit "$rc"
}
trap cleanup EXIT
trap 'exit 130' INT TERM

echo "ml integration: project $PROJECT"
"${COMPOSE[@]}" build s3dev storage-init migrate test-ml-integration worker-real
"${COMPOSE[@]}" up -d --wait postgres s3dev
"${COMPOSE[@]}" run --rm --no-deps storage-init
"${COMPOSE[@]}" run --rm --no-deps migrate
"${COMPOSE[@]}" --profile ml-integration up -d --wait worker-real
"${COMPOSE[@]}" --profile ml-integration run --rm --no-deps test-ml-integration
