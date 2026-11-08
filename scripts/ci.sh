#!/usr/bin/env bash
# Disposable integration run (plan section 4.1, MVP-004a).
#
# Starts a uniquely named Compose project from compose.test.yaml, runs `pytest -m integration`
# in the `test` service, and returns that service's exit code. A trap saves logs first and then
# removes ONLY this project (`down -v --remove-orphans`, which includes its tmpfs-backed test
# state). The persistent dev project `dkms-dev` is never addressed by this script.
#
# Usage: scripts/ci.sh            (or `make test-integration`)
# Logs:  ${DKMS_CI_LOG_ROOT:-./.ci-logs}/<project>/ (saved on every run, before teardown)
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"
export PATH="$HOME/.local/bin:$PATH"

PROJECT="dkms-test-$(date +%s)-$$"
export DKMS_TEST_RUN_ID="$PROJECT"
LOG_DIR="${DKMS_CI_LOG_ROOT:-$REPO_ROOT/.ci-logs}/$PROJECT"
COMPOSE=(docker compose -p "$PROJECT" -f compose.test.yaml)

# PROJECT always starts with "dkms-test-", so it can never address the persistent dkms-dev stack.

cleanup() {
  local rc=$?
  set +e
  mkdir -p "$LOG_DIR"
  # Evidence first, then teardown of this project only.
  "${COMPOSE[@]}" ps -a >"$LOG_DIR/ps.txt" 2>&1
  "${COMPOSE[@]}" logs --no-color --timestamps >"$LOG_DIR/compose.log" 2>&1
  echo "$rc" >"$LOG_DIR/exit_code.txt"
  "${COMPOSE[@]}" down -v --remove-orphans --timeout 20 >"$LOG_DIR/down.log" 2>&1
  local down_rc=$?
  echo "$down_rc" >"$LOG_DIR/teardown_exit_code.txt"
  echo "ci: project $PROJECT logs saved to $LOG_DIR (teardown exit $down_rc, test exit $rc)" >&2
  if [[ "$down_rc" -ne 0 ]]; then
    echo "ci: TEARDOWN FAILED (exit $down_rc): project $PROJECT may have leaked containers, volumes or ports." >&2
    echo "ci: manual cleanup: docker compose -p $PROJECT -f compose.test.yaml down -v --remove-orphans" >&2
    # A failed teardown must not leave a green run; a failing test keeps its own exit code.
    if [[ "$rc" -eq 0 ]]; then
      rc=3
    fi
  fi
  exit "$rc"
}
trap cleanup EXIT
trap 'exit 130' INT TERM

echo "ci: project $PROJECT"
"${COMPOSE[@]}" build test s3dev storage-init migrate
# Long-running services first. `--wait` cannot wait on the one-shot storage-init (it reports
# an exited container as an error), so the bucket init runs as its own step and must exit 0.
"${COMPOSE[@]}" up -d --wait postgres s3dev
"${COMPOSE[@]}" run --rm --no-deps storage-init
# Migrations to head (migrator role) before the tests; the test service then uses dkms_runtime.
"${COMPOSE[@]}" run --rm --no-deps migrate
# --no-deps: dependencies are already up. Only the test container is attached, so its exit
# code is returned; the other services are stopped by the teardown trap.
"${COMPOSE[@]}" up --no-deps --no-build --exit-code-from test --abort-on-container-exit test
