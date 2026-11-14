#!/usr/bin/env bash
# Process-level E2E run (plan section 4.1, MVP-030a). Modeled on scripts/ci.sh.
#
# Starts a uniquely named Compose project from compose.test.yaml, runs the e2e suite
# (`pytest -m e2e tests/e2e`) in the `test` service DKMS_E2E_REPEAT times (default 3), and stops at
# the first failing run. The API and worker run as child processes inside the test container, so
# no service is added to the Compose topology.
#
# A trap saves ps.txt, compose.log, exit_code.txt and teardown_exit_code.txt, then removes ONLY this
# project (`down -v --remove-orphans`). The project name always starts with "dkms-e2e-", so this script
# can never address the persistent dev stack (dkms-dev) or the integration project (dkms-test-*).
# If that teardown fails, the script prints the leaked project and manual cleanup command and exits 3
# when the suite passed (a failing suite keeps its own exit code).
#
# S11-016f: after the Compose logs are saved, tests/e2e/log_hygiene.py scans compose.log (the
# PostgreSQL server log and the other services) and every run log for the forbidden fixture
# values, and requires the PostgreSQL control in compose.log. A leak with a passing suite exits 6.
# Output: <log root>/<project>/log_hygiene.txt (names only, never the values).
#
# Usage: scripts/ci-e2e.sh            (or `make test-e2e`)
# Env:   DKMS_E2E_REPEAT (default 3, at least 1), DKMS_CI_LOG_ROOT (default ./.ci-logs)
# Logs:  <log root>/<project>/run-<n>.log and run-<n>.exit (command, then exit=<code>)
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"
export PATH="$HOME/.local/bin:$PATH"

REPEAT="${DKMS_E2E_REPEAT:-3}"
if ! [[ "$REPEAT" =~ ^[1-9][0-9]*$ ]]; then
  echo "ci-e2e: DKMS_E2E_REPEAT must be a positive integer" >&2
  exit 2
fi

PROJECT="dkms-e2e-$(date +%s)-$$"
export DKMS_TEST_RUN_ID="$PROJECT"
LOG_DIR="${DKMS_CI_LOG_ROOT:-$REPO_ROOT/.ci-logs}/$PROJECT"
COMPOSE=(docker compose -p "$PROJECT" -f compose.test.yaml)
E2E_COMMAND=(pytest -m e2e -v tests/e2e)

cleanup() {
  local rc=$?
  set +e
  mkdir -p "$LOG_DIR"
  # Evidence first, then teardown of this project only.
  "${COMPOSE[@]}" ps -a >"$LOG_DIR/ps.txt" 2>&1
  "${COMPOSE[@]}" logs --no-color --timestamps >"$LOG_DIR/compose.log" 2>&1
  # S11-016f: host-side log hygiene (the PostgreSQL server log exists only in compose.log).
  python3 "$REPO_ROOT/tests/e2e/log_hygiene.py" scan --require "pg=$LOG_DIR/compose.log" \
    "$LOG_DIR/compose.log" "$LOG_DIR"/run-*.log >"$LOG_DIR/log_hygiene.txt" 2>&1
  local hygiene_rc=$?
  echo "$hygiene_rc" >"$LOG_DIR/log_hygiene_exit_code.txt"
  echo "$rc" >"$LOG_DIR/exit_code.txt"
  "${COMPOSE[@]}" down -v --remove-orphans --timeout 20 >"$LOG_DIR/down.log" 2>&1
  local down_rc=$?
  echo "$down_rc" >"$LOG_DIR/teardown_exit_code.txt"
  echo "ci-e2e: project $PROJECT logs saved to $LOG_DIR (teardown exit $down_rc, suite exit $rc)" >&2
  if [[ "$down_rc" -ne 0 ]]; then
    echo "ci-e2e: TEARDOWN FAILED (exit $down_rc): project $PROJECT may have leaked containers, volumes or ports." >&2
    echo "ci-e2e: manual cleanup: docker compose -p $PROJECT -f compose.test.yaml down -v --remove-orphans" >&2
    # A failed teardown must not leave a green gate; a failing suite keeps its own exit code.
    if [[ "$rc" -eq 0 ]]; then
      rc=3
    fi
  fi
  if [[ "$hygiene_rc" -ne 0 ]]; then
    echo "ci-e2e: LOG HYGIENE FAILED (exit $hygiene_rc): see $LOG_DIR/log_hygiene.txt" >&2
    # A failing suite keeps its own exit code; a passing suite with a leak exits 6.
    if [[ "$rc" -eq 0 ]]; then
      rc=6
    fi
  fi
  exit "$rc"
}
trap cleanup EXIT
trap 'exit 130' INT TERM

mkdir -p "$LOG_DIR"
echo "ci-e2e: project $PROJECT repeat=$REPEAT"
"${COMPOSE[@]}" build test s3dev storage-init migrate
# Same bring-up order as scripts/ci.sh: long-running services, bucket init, migrations to head.
"${COMPOSE[@]}" up -d --wait postgres s3dev
"${COMPOSE[@]}" run --rm --no-deps storage-init
"${COMPOSE[@]}" run --rm --no-deps migrate

passed=0
final_rc=0
failed_run=0
for ((n = 1; n <= REPEAT; n++)); do
  log="$LOG_DIR/run-$n.log"
  exit_file="$LOG_DIR/run-$n.exit"
  echo "ci-e2e: run $n of $REPEAT"
  set +e
  "${COMPOSE[@]}" run --rm --no-deps test "${E2E_COMMAND[@]}" >"$log" 2>&1
  rc=$?
  set -e
  printf 'command: %s\nexit=%s\n' "${E2E_COMMAND[*]}" "$rc" >"$exit_file"
  if [[ "$rc" -eq 0 ]]; then
    passed=$((passed + 1))
    echo "ci-e2e: run $n exit=0"
  else
    final_rc="$rc"
    failed_run="$n"
    echo "ci-e2e: run $n exit=$rc (see $log); stopping at the first failing run" >&2
    break
  fi
done

if [[ "$failed_run" -eq 0 ]]; then
  echo "ci-e2e summary: $passed of $REPEAT runs green (project $PROJECT)"
  exit 0
fi
echo "ci-e2e summary: $passed of $REPEAT runs green; run $failed_run failed with exit=$final_rc (project $PROJECT)" >&2
exit "$final_rc"
