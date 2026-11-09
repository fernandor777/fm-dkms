#!/usr/bin/env bash
# Opt-in MVP-031 retrieval and resource evaluation with the real BGE-M3 model and real Docling and
# Tesseract, against disposable PostgreSQL and S3 services. The Compose project is unique and
# internal-network-only; cleanup removes only this project. Exit code is the evaluation runner's.
#
# Reports land in .ci-logs/<project>/eval-reports (report.json, report.md, worker-memory.json),
# together with compose logs and the exit code. Override the root with DKMS_CI_LOG_ROOT.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"
export PATH="$HOME/.local/bin:$PATH"

PROJECT="dkms-eval-$(date +%s)-$$"
export DKMS_TEST_RUN_ID="$PROJECT"
LOG_DIR="${DKMS_CI_LOG_ROOT:-$REPO_ROOT/.ci-logs}/$PROJECT"
REPORT_DIR="$LOG_DIR/eval-reports"
export DKMS_EVAL_REPORT_DIR="$REPORT_DIR"
COMPOSE=(docker compose -p "$PROJECT" -f compose.test.yaml)
DB_URL="postgresql+psycopg://dkms:dkms-test-only@postgres:5432/dkms"

# Reads worker-real cgroup v2 memory counters as one JSON object. Missing files give null, so a
# host without memory.peak still records the run (the reason is in the JSON source field).
read_worker_memory() {
  "${COMPOSE[@]}" --profile ml-eval exec -T worker-real sh -c '
    p=null; c=null
    [ -r /sys/fs/cgroup/memory.peak ] && p=$(cat /sys/fs/cgroup/memory.peak)
    [ -r /sys/fs/cgroup/memory.current ] && c=$(cat /sys/fs/cgroup/memory.current)
    printf "{\"peak_bytes\": %s, \"current_bytes\": %s}\n" "$p" "$c"
  ' 2>/dev/null || echo '{"peak_bytes": null, "current_bytes": null, "error": "exec failed"}'
}

cleanup() {
  local rc=$?
  set +e
  mkdir -p "$LOG_DIR"
  "${COMPOSE[@]}" ps -a >"$LOG_DIR/ps.txt" 2>&1
  "${COMPOSE[@]}" logs --no-color --timestamps >"$LOG_DIR/compose.log" 2>&1
  echo "$rc" >"$LOG_DIR/exit_code.txt"
  "${COMPOSE[@]}" --profile ml-eval down -v --remove-orphans --timeout 20 >"$LOG_DIR/down.log" 2>&1
  local down_rc=$?
  echo "$down_rc" >"$LOG_DIR/teardown_exit_code.txt"
  echo "ml eval: project $PROJECT logs saved to $LOG_DIR (teardown exit $down_rc, runner exit $rc)" >&2
  if [[ "$down_rc" -ne 0 ]]; then
    echo "ml eval: TEARDOWN FAILED (exit $down_rc): project $PROJECT may have leaked containers, volumes or ports." >&2
    echo "ml eval: manual cleanup: docker compose -p $PROJECT -f compose.test.yaml --profile ml-eval down -v --remove-orphans" >&2
    # A failed teardown must not leave a green run; a failing runner keeps its own exit code.
    if [[ "$rc" -eq 0 ]]; then
      rc=3
    fi
  fi
  exit "$rc"
}
trap cleanup EXIT
trap 'exit 130' INT TERM

mkdir -p "$REPORT_DIR"
# The runner writes as uid 10001 through a bind mount; the directory is disposable and per project.
chmod 0777 "$REPORT_DIR"

echo "ml eval: project $PROJECT"
"${COMPOSE[@]}" build s3dev storage-init migrate eval-ml worker-real
"${COMPOSE[@]}" up -d --wait postgres s3dev
"${COMPOSE[@]}" run --rm --no-deps storage-init
"${COMPOSE[@]}" run --rm --no-deps migrate

# The runtime role cannot insert embedding profiles, so the migrator seeds the active BGE-M3
# profile for both evaluation tenants before the worker starts (dkms.cli seed-profile, idempotent).
for tenant in tenant-a tenant-b; do
  "${COMPOSE[@]}" run --rm --no-deps \
    -e DKMS_MIGRATION_DATABASE_URL="$DB_URL" \
    migrate python -m dkms.cli seed-profile --tenant-id "$tenant"
done

"${COMPOSE[@]}" --profile ml-eval up -d --wait worker-real

read_worker_memory >"$REPORT_DIR/worker-memory-baseline.json"
echo "ml eval: worker memory baseline recorded"

set +e
"${COMPOSE[@]}" --profile ml-eval run --rm --no-deps eval-ml
RUNNER_RC=$?
set -e
echo "ml eval: runner exit $RUNNER_RC"

# Worker memory is sampled after the run and attached to report.json by a finalize pass. The
# baseline is kept beside it; cgroup memory.peak is cumulative since the worker container started.
AFTER_JSON="$(read_worker_memory)"
BASELINE_JSON="$(cat "$REPORT_DIR/worker-memory-baseline.json")"
printf '{"source": "cgroup v2 memory.peak and memory.current of worker-real", "baseline": %s, "after": %s, "peak_bytes": %s, "current_bytes": %s}\n' \
  "$BASELINE_JSON" "$AFTER_JSON" \
  "$(printf '%s' "$AFTER_JSON" | sed -n 's/.*"peak_bytes": \([^,}]*\).*/\1/p')" \
  "$(printf '%s' "$AFTER_JSON" | sed -n 's/.*"current_bytes": \([^,}]*\).*/\1/p')" \
  >"$REPORT_DIR/worker-memory.json"

set +e
"${COMPOSE[@]}" --profile ml-eval run --rm --no-deps eval-ml \
  python -m eval.runner --out /reports --finalize-worker-memory
FINALIZE_RC=$?
set -e
if [ "$FINALIZE_RC" -ne 0 ]; then
  echo "ml eval: finalize step exit $FINALIZE_RC (report may be missing worker memory)" >&2
fi

echo "ml eval: reports in $REPORT_DIR"
exit "$RUNNER_RC"
