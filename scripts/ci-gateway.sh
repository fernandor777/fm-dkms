#!/usr/bin/env bash
# Trusted ingress gateway proof (MVP-032b). Modeled on scripts/ci-e2e.sh.
#
# Starts a uniquely named Compose project (dkms-gw-<ts>-<pid>) from compose.test.yaml with profile
# `gateway`: postgres, s3dev, migrations, the real API (api-gw, no network route from the edge), a
# TEST-ONLY auth stub, the nginx gateway (infra/gateway/nginx.conf) and a gateway with a dead auth
# upstream. `test-gateway` runs `pytest -m gateway tests/gateway` on the edge network only.
#
# Afterwards the HOST (not the runner, which has no Docker access) checks the api-gw log:
#   - no request carrying a gwmark-denied marker (lower case, see test_gateway.py) reached the API, and
#   - at least one gwmark-allowed request did (proves the log capture can see requests).
# S11-016c adds: no query string in the API access log (exit 6), no user or tenant field in the
# gateway access log (exit 7), no query argument in the dead-auth gateway error log (exit 8).
# S11-016f adds: no fixture value (tests/e2e/log_hygiene.py) in the gateway access and error logs
# or the API access log, and the path control present in the gateway and API access logs (exit 9).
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
  "${COMPOSE[@]}" logs --no-color --no-log-prefix gateway-deadauth >"$LOG_DIR/gateway-deadauth.log" 2>&1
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
denied="$(grep -c 'gwmark-denied' "$LOG_DIR/api-gw-after.log" || true)"
allowed="$(grep -c 'gwmark-allowed' "$LOG_DIR/api-gw-after.log" || true)"
echo "ci-gateway: api-gw log: gwmark-denied=$denied (must be 0), gwmark-allowed=$allowed (must be >0)"
if [[ "$denied" -ne 0 ]]; then
  echo "ci-gateway: FAIL: denied requests reached the API:" >&2
  grep 'gwmark-denied' "$LOG_DIR/api-gw-after.log" | head -20 >&2
  exit 4
fi
if [[ "$allowed" -eq 0 ]]; then
  echo "ci-gateway: FAIL: no allowed request in the API log; the log check proves nothing" >&2
  exit 5
fi

# S11-016c host-side log checks (F-05, F-06, F-18). Each check also needs its own positive capture,
# so a grep that can never match cannot pass.
"${COMPOSE[@]}" logs --no-color --no-log-prefix gateway >"$LOG_DIR/gateway-after.log" 2>&1
"${COMPOSE[@]}" logs --no-color --no-log-prefix gateway-deadauth >"$LOG_DIR/gateway-deadauth-after.log" 2>&1
# F-05: no request line of the API access log has a query string. JSON lines escape their quotes,
# so the pattern matches the request text itself (method, path, "?", then " HTTP/").
api_with_query="$(grep -cE '(GET|POST|PUT|PATCH|DELETE|HEAD) /[^ ]*\?[^ ]* HTTP/' \
  "$LOG_DIR/api-gw-after.log" || true)"
api_access_lines="$(grep -c '"logger": "uvicorn.access"' "$LOG_DIR/api-gw-after.log" || true)"
# F-06: the gateway access log has no user or tenant field; it still has request lines with rid.
gateway_identity="$(grep -cE ' (user|tenant)="' "$LOG_DIR/gateway-after.log" || true)"
gateway_lines="$(grep -c ' rid=' "$LOG_DIR/gateway-after.log" || true)"
# F-18: the dead-auth gateway error log does not carry the query argument of the probe.
gateway_query_leaks="$(grep -c 'gwmark-query' "$LOG_DIR/gateway-deadauth-after.log" || true)"
echo "ci-gateway: log checks: api query lines=$api_with_query (must be 0), api access lines=$api_access_lines (must be >0), gateway identity fields=$gateway_identity (must be 0), gateway lines=$gateway_lines (must be >0), dead-auth query leaks=$gateway_query_leaks (must be 0)"
if [[ "$api_with_query" -ne 0 || "$api_access_lines" -eq 0 ]]; then
  echo "ci-gateway: FAIL: API access log query check (F-05)" >&2
  exit 6
fi
if [[ "$gateway_identity" -ne 0 || "$gateway_lines" -eq 0 ]]; then
  echo "ci-gateway: FAIL: gateway access log identity check (F-06)" >&2
  exit 7
fi
if [[ "$gateway_query_leaks" -ne 0 ]]; then
  echo "ci-gateway: FAIL: dead-auth gateway error log carries a query argument (F-18)" >&2
  exit 8
fi
# S11-016f: fixture content in the gateway streams. The path control must be present in the API
# and gateway access logs (positive capture), and no forbidden value may be in any of the three.
set +e
python3 "$REPO_ROOT/tests/e2e/log_hygiene.py" scan \
  --require "path=$LOG_DIR/api-gw-after.log" --require "path=$LOG_DIR/gateway-after.log" \
  "$LOG_DIR/api-gw-after.log" "$LOG_DIR/gateway-after.log" "$LOG_DIR/gateway-deadauth-after.log" \
  >"$LOG_DIR/log_hygiene.txt" 2>&1
hygiene_rc=$?
set -e
cat "$LOG_DIR/log_hygiene.txt"
if [[ "$hygiene_rc" -ne 0 ]]; then
  echo "ci-gateway: FAIL: log hygiene (S11-016f) exit=$hygiene_rc (1: value found, 2: control or file missing)" >&2
  exit 9
fi
echo "ci-gateway: all gateway checks passed (project $PROJECT)"
exit 0
