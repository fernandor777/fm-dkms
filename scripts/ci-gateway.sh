#!/usr/bin/env bash
# Trusted ingress gateway proof (MVP-032b). Modeled on scripts/ci-e2e.sh.
#
# Starts a uniquely named Compose project (dkms-gw-<ts>-<pid>) from compose.test.yaml with profile
# `gateway`: postgres, s3dev, migrations, the real API (api-gw, no network route from the edge), a
# TEST-ONLY auth stub, the nginx gateway (infra/gateway/nginx.conf) and a gateway with a dead auth
# upstream. `test-gateway` runs `pytest -m gateway tests/gateway` on the edge network only.
#
# Afterwards the HOST (not the runner, which has no Docker access) checks the api-gw log:
#   - no request carrying a GWMARK-DENIED marker reached the API, and
#   - at least one GWMARK-ALLOWED request did (proves the log capture can see requests).
# A trap saves ps.txt, compose.log, exit_code.txt and teardown_exit_code.txt, then removes ONLY this
# project (`down -v --remove-orphans`). Exit 3 when the suite passed but teardown failed.
#
# Usage: scripts/ci-gateway.sh        (or `make test-gateway`)
# Env:   DKMS_CI_LOG_ROOT (default ./.ci-logs)
# Logs:  <log root>/<project>/
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"
export PATH="$HOME/.local/bin:$PATH"

PROJECT="dkms-gw-$(date +%s)-$$"
export DKMS_TEST_RUN_ID="$PROJECT"
LOG_DIR="${DKMS_CI_LOG_ROOT:-$REPO_ROOT/.ci-logs}/$PROJECT"
COMPOSE=(docker compose -p "$PROJECT" -f compose.test.yaml --profile gateway)

cleanup() {
  local rc=$?
  set +e
  mkdir -p "$LOG_DIR"
  "${COMPOSE[@]}" ps -a >"$LOG_DIR/ps.txt" 2>&1
  "${COMPOSE[@]}" logs --no-color --timestamps >"$LOG_DIR/compose.log" 2>&1
  "${COMPOSE[@]}" logs --no-color --no-log-prefix api-gw >"$LOG_DIR/api-gw.log" 2>&1
  "${COMPOSE[@]}" logs --no-color --no-log-prefix gateway >"$LOG_DIR/gateway.log" 2>&1
  echo "$rc" >"$LOG_DIR/exit_code.txt"
  "${COMPOSE[@]}" down -v --remove-orphans --timeout 20 >"$LOG_DIR/down.log" 2>&1
  local down_rc=$?
  echo "$down_rc" >"$LOG_DIR/teardown_exit_code.txt"
  echo "ci-gateway: project $PROJECT logs saved to $LOG_DIR (teardown exit $down_rc, suite exit $rc)" >&2
  if [[ "$down_rc" -ne 0 ]]; then
    echo "ci-gateway: TEARDOWN FAILED (exit $down_rc): project $PROJECT may have leaked containers or networks." >&2
    echo "ci-gateway: manual cleanup: docker compose -p $PROJECT -f compose.test.yaml --profile gateway down -v --remove-orphans" >&2
    if [[ "$rc" -eq 0 ]]; then
      rc=3
    fi
  fi
  exit "$rc"
}
trap cleanup EXIT
trap 'exit 130' INT TERM

mkdir -p "$LOG_DIR"
echo "ci-gateway: project $PROJECT"
"${COMPOSE[@]}" build test s3dev storage-init migrate
"${COMPOSE[@]}" up -d --wait postgres s3dev
"${COMPOSE[@]}" run --rm --no-deps storage-init
"${COMPOSE[@]}" run --rm --no-deps migrate
# api-gw, auth-stub, gateway and gateway-deadauth come up healthy before the runner starts.
"${COMPOSE[@]}" up -d --wait --no-build api-gw auth-stub gateway gateway-deadauth

set +e
"${COMPOSE[@]}" run --rm --no-deps test-gateway >"$LOG_DIR/run.log" 2>&1
rc=$?
set -e
cat "$LOG_DIR/run.log"
printf 'command: pytest -m gateway -v tests/gateway\nexit=%s\n' "$rc" >"$LOG_DIR/run.exit"
if [[ "$rc" -ne 0 ]]; then
  echo "ci-gateway: gateway tests exit=$rc" >&2
  exit "$rc"
fi

# Host-side evidence from the API's own access log.
"${COMPOSE[@]}" logs --no-color --no-log-prefix api-gw >"$LOG_DIR/api-gw-after.log" 2>&1
denied="$(grep -c 'GWMARK-DENIED' "$LOG_DIR/api-gw-after.log" || true)"
allowed="$(grep -c 'GWMARK-ALLOWED' "$LOG_DIR/api-gw-after.log" || true)"
echo "ci-gateway: api-gw log: GWMARK-DENIED=$denied (must be 0), GWMARK-ALLOWED=$allowed (must be >0)"
if [[ "$denied" -ne 0 ]]; then
  echo "ci-gateway: FAIL: denied requests reached the API:" >&2
  grep 'GWMARK-DENIED' "$LOG_DIR/api-gw-after.log" | head -20 >&2
  exit 4
fi
if [[ "$allowed" -eq 0 ]]; then
  echo "ci-gateway: FAIL: no allowed request in the API log; the log check proves nothing" >&2
  exit 5
fi
echo "ci-gateway: all gateway checks passed (project $PROJECT)"
exit 0
