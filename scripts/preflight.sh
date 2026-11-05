#!/usr/bin/env bash
# DKMS MVP-001 host preflight (plan section 3.4).
# Read-only: installs nothing, changes no host configuration, and never prints
# environment values or credentials (proxy/index/DOCKER_HOST are set/unset only).
# Exit 0 when all REQUIRED checks pass, 1 otherwise.
set -u

PY_PIN="3.12.14"
UV_PIN="0.13.7"
COMPOSE_MIN_MAJOR=2
MIN_RAM_GIB=16
MIN_DISK_GIB=30

# uv is installed at ~/.local/bin; prepend it for this process only.
if [ -d "$HOME/.local/bin" ]; then PATH="$HOME/.local/bin:$PATH"; fi
export PATH

# Measure disk etc. for the repository, regardless of the caller's directory.
cd "$(dirname "$0")/.." || exit 2

REQUIRED_FAILS=0
WARNS=0
DOCKER_DAEMON_OK=0
PY_OK=no

report() { # status(PASS|WARN|FAIL) class(REQUIRED|OPTIONAL) name detail
  printf '[%-4s] %-8s %-14s %s\n' "$1" "$2" "$3" "$4"
  if [ "$1" = FAIL ] && [ "$2" = REQUIRED ]; then REQUIRED_FAILS=$((REQUIRED_FAILS + 1)); fi
  if [ "$1" = WARN ]; then WARNS=$((WARNS + 1)); fi
}
hint() { printf '         hint: %s\n' "$1"; }

run_to() { # run a command with a 15 second bound when timeout(1) exists
  if command -v timeout >/dev/null 2>&1; then timeout 15 "$@"; else "$@"; fi
}

echo "== Host report =="
echo "-- uname -m: $(uname -m)"
echo "-- os-release:"
grep -E '^(NAME|VERSION_ID|PRETTY_NAME)=' /etc/os-release 2>/dev/null | sed 's/^/   /'
echo "-- python3 (system): $(python3 --version 2>&1)"
echo "-- uv: $(uv --version 2>/dev/null || echo 'not found')"
echo "-- git: $(git --version 2>/dev/null || echo 'not found')"
echo "-- docker: $(docker --version 2>/dev/null || echo 'not found')"
echo "-- free -h:"
free -h 2>/dev/null | sed 's/^/   /'
echo "-- df -h .:"
df -h . 2>/dev/null | sed 's/^/   /'
echo
echo "== Checks =="

# 1. Architecture (REQUIRED)
ARCH=$(uname -m)
if [ "$ARCH" = x86_64 ]; then
  report PASS REQUIRED arch "$ARCH"
else
  report FAIL REQUIRED arch "$ARCH (project images and locks target x86_64)"
fi

# 2. OS release (OPTIONAL)
if [ -r /etc/os-release ]; then
  OS_NAME=$(. /etc/os-release >/dev/null 2>&1; printf '%s' "${PRETTY_NAME:-unknown}")
  report PASS OPTIONAL os "$OS_NAME"
else
  report WARN OPTIONAL os "/etc/os-release not readable"
fi

# 3. Python 3.12 (REQUIRED): prefer uv-managed/uv-found 3.12, then python3.12, then python3
PY=""
if command -v uv >/dev/null 2>&1; then PY=$(uv python find "$PY_PIN" 2>/dev/null || uv python find 3.12 2>/dev/null || true); fi
if [ -z "$PY" ] && command -v python3.12 >/dev/null 2>&1; then PY=$(command -v python3.12); fi
if [ -z "$PY" ] && command -v python3 >/dev/null 2>&1; then PY=$(command -v python3); fi
PY_VER=""
if [ -n "$PY" ]; then PY_VER=$("$PY" -I -c 'import sys; print("%d.%d.%d" % sys.version_info[:3])' 2>/dev/null || true); fi
if [ -n "$PY_VER" ] && "$PY" -I -c 'import sys; sys.exit(sys.version_info[:2] < (3, 12))' 2>/dev/null; then
  PY_OK=yes
  if [ "$PY_VER" = "$PY_PIN" ]; then
    report PASS REQUIRED python "$PY_VER at $PY (matches pin $PY_PIN)"
  else
    report WARN REQUIRED python "$PY_VER at $PY is >=3.12 but not the pin $PY_PIN"
    hint "create the project venv from uv-managed $PY_PIN (uv python install $PY_PIN, run manually)"
  fi
else
  if [ -n "$PY_VER" ]; then
    report FAIL REQUIRED python "found $PY_VER at $PY; need >=3.12"
  else
    report FAIL REQUIRED python "no Python 3.12 interpreter found"
  fi
  hint "install Python $PY_PIN with uv (uv python install $PY_PIN); this script does not install it"
fi

# 4. uv (REQUIRED)
if command -v uv >/dev/null 2>&1; then
  UV_VER=$(uv --version 2>/dev/null | awk '{print $2}')
  if [ "$UV_VER" = "$UV_PIN" ]; then
    report PASS REQUIRED uv "$UV_VER at $(command -v uv)"
  else
    report WARN REQUIRED uv "$UV_VER at $(command -v uv) (project pin $UV_PIN)"
  fi
else
  report FAIL REQUIRED uv "not found on PATH"
  hint "install uv $UV_PIN to ~/.local/bin (this script does not install it)"
fi

# 5. git (REQUIRED)
if command -v git >/dev/null 2>&1; then
  report PASS REQUIRED git "$(git --version 2>/dev/null)"
else
  report FAIL REQUIRED git "not found on PATH"
  hint "install git with the OS package manager (not done by this script)"
fi

# 6. Docker client and daemon (REQUIRED)
if command -v docker >/dev/null 2>&1; then
  report PASS REQUIRED docker-cli "$(docker --version 2>/dev/null)"
  DK_ERR=$(mktemp); DK_OUT=$(run_to docker version --format '{{.Server.Version}}' 2>"$DK_ERR"); DK_RC=$?
  DK_OUT=$(printf '%s' "$DK_OUT" | head -1); DK_OUT_ERR=$(cat "$DK_ERR"); rm -f "$DK_ERR"
  if [ "$DK_RC" -eq 0 ] && [ -n "$DK_OUT" ]; then
    DOCKER_DAEMON_OK=1
    report PASS REQUIRED docker-daemon "server $DK_OUT reachable"
  else
    if [ "$DK_RC" -eq 124 ]; then
      reason="daemon did not respond within 15s"
    elif printf '%s' "$DK_OUT_ERR" | grep -qi 'permission denied'; then
      reason="permission denied on the Docker socket"
    else
      reason="daemon not reachable"
    fi
    report FAIL REQUIRED docker-daemon "$reason"
    hint "start Docker Engine (e.g. 'sudo systemctl start docker') and check 'systemctl status docker'"
    hint "if permission denied: add your user to the docker group (sudo usermod -aG docker \"\$USER\", then log out and in); not done by this script"
    hint "DOCKER_HOST is $([ -n "${DOCKER_HOST:-}" ] && echo set || echo unset) (value not printed)"
  fi
else
  report FAIL REQUIRED docker-cli "docker CLI not found on PATH"
  hint "install Docker Engine plus the compose v2 plugin (not done by this script); until then only local unit tests are possible"
  report FAIL REQUIRED docker-daemon "skipped: docker CLI missing"
fi

# 7. Docker Compose v2 (REQUIRED)
if command -v docker >/dev/null 2>&1; then
  CV=$(docker compose version --short 2>/dev/null || true)
  CV=${CV#v}
  CMAJ=${CV%%.*}
  if [ -n "$CV" ] && [ "$CMAJ" -ge "$COMPOSE_MIN_MAJOR" ] 2>/dev/null; then
    report PASS REQUIRED compose "v$CV"
  else
    report FAIL REQUIRED compose "docker compose v$COMPOSE_MIN_MAJOR+ not available"
    hint "install the docker-compose-plugin (v2) package (not done by this script)"
  fi
else
  report FAIL REQUIRED compose "skipped: docker CLI missing"
fi

# 8. RAM (OPTIONAL)
MEM_KB=$(awk '/^MemTotal:/{print $2}' /proc/meminfo 2>/dev/null)
MEM_GIB=$(( (${MEM_KB:-0} + 1048575) / 1048576 ))  # MemTotal is below nominal; round up
if [ "$MEM_GIB" -ge "$MIN_RAM_GIB" ]; then
  report PASS OPTIONAL ram "${MEM_GIB} GiB total (>= ${MIN_RAM_GIB} GiB)"
else
  report WARN OPTIONAL ram "${MEM_GIB} GiB total (< ${MIN_RAM_GIB} GiB); full BGE-M3/OCR stack may be constrained"
fi

# 9. Disk free at repo (OPTIONAL)
AVAIL_KB=$(df -Pk . 2>/dev/null | awk 'NR==2{print $4}')
AVAIL_GIB=$(( ${AVAIL_KB:-0} / 1048576 ))
if [ "$AVAIL_GIB" -ge "$MIN_DISK_GIB" ]; then
  report PASS OPTIONAL disk "${AVAIL_GIB} GiB free at $(pwd) (>= ${MIN_DISK_GIB} GiB)"
else
  report WARN OPTIONAL disk "${AVAIL_GIB} GiB free (< ${MIN_DISK_GIB} GiB); images and models need more"
fi

# 10. cgroup memory limit (OPTIONAL)
CG=""
CGSRC=""
if [ -r /sys/fs/cgroup/memory.max ]; then
  CG=$(cat /sys/fs/cgroup/memory.max 2>/dev/null); CGSRC="cgroup v2 memory.max"
elif [ -r /sys/fs/cgroup/memory/memory.limit_in_bytes ]; then
  CG=$(cat /sys/fs/cgroup/memory/memory.limit_in_bytes 2>/dev/null); CGSRC="cgroup v1 memory.limit_in_bytes"
fi
case "$CG" in
  "")
    report WARN OPTIONAL cgroup-mem "no readable memory.max or memory.limit_in_bytes" ;;
  max)
    report PASS OPTIONAL cgroup-mem "$CGSRC: unlimited" ;;
  *[!0-9]*)
    report WARN OPTIONAL cgroup-mem "$CGSRC: unparseable value" ;;
  *)
    CG_GIB=$(( CG / 1073741824 ))
    if [ "$CG_GIB" -ge "$MIN_RAM_GIB" ]; then
      report PASS OPTIONAL cgroup-mem "$CGSRC: ${CG_GIB} GiB"
    else
      report WARN OPTIONAL cgroup-mem "$CGSRC: ${CG_GIB} GiB (< ${MIN_RAM_GIB} GiB)"
    fi ;;
esac

# 11. Tesseract and OCR languages on host (OPTIONAL)
if command -v tesseract >/dev/null 2>&1; then
  TV=$(tesseract --version 2>&1 | head -1)
  LANGS=$(tesseract --list-langs 2>&1 | tail -n +2)
  HAS_ENG=no; HAS_SPA=no
  printf '%s\n' "$LANGS" | grep -qx 'eng' && HAS_ENG=yes
  printf '%s\n' "$LANGS" | grep -qx 'spa' && HAS_SPA=yes
  if [ "$HAS_ENG" = yes ] && [ "$HAS_SPA" = yes ]; then
    report PASS OPTIONAL tesseract "$TV; eng and spa present"
  else
    report WARN OPTIONAL tesseract "$TV; eng=$HAS_ENG spa=$HAS_SPA"
    hint "host OCR is optional; the worker image installs pinned Tesseract eng+spa (plan 3.3)"
  fi
else
  report WARN OPTIONAL tesseract "not on host PATH"
  hint "OCR runs in the worker image, which installs Tesseract eng+spa (plan 3.3)"
fi

# 12. Proxy/index/Docker env presence (OPTIONAL; names only, values never printed)
ENVSTATE=""
for v in HTTP_PROXY HTTPS_PROXY NO_PROXY ALL_PROXY http_proxy https_proxy no_proxy all_proxy \
         PIP_INDEX_URL UV_INDEX_URL UV_DEFAULT_INDEX DOCKER_HOST; do
  if [ -n "${!v:-}" ]; then ENVSTATE="$ENVSTATE $v=set"; else ENVSTATE="$ENVSTATE $v=unset"; fi
done
report PASS OPTIONAL net-env "$ENVSTATE"

# 13. Registry / PyPI / Hugging Face reachability (OPTIONAL, 5 s each; any HTTP answer = reachable)
if command -v curl >/dev/null 2>&1; then
  for entry in "registry:https://registry-1.docker.io/v2/" "pypi:https://pypi.org/simple/" "huggingface:https://huggingface.co/"; do
    name=${entry%%:*}
    url=${entry#*:}
    code=$(curl -sS -o /dev/null -w '%{http_code}' --max-time 5 "$url" 2>/dev/null)
    rc=$?
    if [ "$rc" -eq 0 ] && [ "$code" != 000 ]; then
      report PASS OPTIONAL "reach-$name" "HTTP $code"
    else
      report WARN OPTIONAL "reach-$name" "unreachable (curl rc=$rc; 28=timeout, 6=DNS, 60=TLS); check proxy/network"
    fi
  done
else
  report WARN OPTIONAL reachability "curl not found; reachability not tested"
fi

echo
echo "== Summary =="
echo "required failures: $REQUIRED_FAILS; warnings: $WARNS"
echo "Python 3.12 adequate: $PY_OK (found: ${PY_VER:-none}; project pin $PY_PIN)"
echo "Image needed for OCR/native deps: yes. The worker image must install Tesseract eng+spa, libmagic and"
echo "  pinned OS packages (plan 3.3); host Tesseract is optional and does not replace the image."
if [ "$REQUIRED_FAILS" -gt 0 ]; then
  echo "RESULT: FAIL ($REQUIRED_FAILS required check(s) failed)"
  RC=1
else
  echo "RESULT: PASS (all required checks passed)"
  RC=0
fi
if [ "$DOCKER_DAEMON_OK" -eq 1 ]; then
  echo "MODE: container-capable (Docker daemon reachable); integration, image build and ML/OCR gates can run."
else
  echo "MODE: local unit-only mode (Docker unavailable). Unit tests only; integration, image build and ML/OCR release gates are BLOCKED, not passed."
fi
exit "$RC"
