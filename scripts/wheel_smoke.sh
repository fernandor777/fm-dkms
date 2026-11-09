#!/usr/bin/env bash
# Wheel import smoke (MVP-032c). Builds the dkms wheel into a temp directory (never dist/, never
# the working tree), installs the locked runtime dependencies and that wheel into a fresh venv
# outside the repository, then imports the package from an empty directory with `python -I`.
#
# Checks: dkms and dkms.main import from the venv site-packages (not the repository), create_app
# builds with a minimal Settings, and the installed/app version equals pyproject.toml.
# uv.lock is verified unchanged before and after. Needs network or a warm uv cache for the
# build backend (hatchling) and the locked wheels; a failure there is reported, not faked.
#
# Usage: scripts/wheel_smoke.sh   (or `make wheel-smoke`). Exit non-zero on any problem.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"
export PATH="$HOME/.local/bin:$PATH"
export UV_PYTHON_DOWNLOADS=never

WORK="$(mktemp -d)"
cleanup() {
  local rc=$?
  rm -rf -- "$WORK"
  exit "$rc"
}
trap cleanup EXIT
trap 'exit 130' INT TERM

fail() {
  echo "wheel-smoke: FAIL: $*" >&2
  exit 1
}

WHEEL_DIR="$WORK/wheel"
VENV="$WORK/venv"
EMPTY_CWD="$WORK/cwd"
mkdir -p "$WHEEL_DIR" "$EMPTY_CWD"

lock_before="$(sha256sum uv.lock | cut -d' ' -f1)"

echo "wheel-smoke: building wheel into a temp directory"
uv build --wheel --out-dir "$WHEEL_DIR"

shopt -s nullglob
wheels=("$WHEEL_DIR"/dkms-*.whl)
shopt -u nullglob
[[ ${#wheels[@]} -eq 1 ]] || fail "expected exactly one dkms wheel, found ${#wheels[@]}"
WHEEL="${wheels[0]}"

echo "wheel-smoke: creating venv outside the repository ($(cat .python-version))"
uv venv --python "$(cat .python-version)" "$VENV" >/dev/null

echo "wheel-smoke: installing locked runtime dependencies (uv export --frozen)"
uv export --frozen --no-dev --no-emit-project --no-hashes \
  | uv pip install --python "$VENV/bin/python" -r -

echo "wheel-smoke: installing the wheel without dependencies"
uv pip install --python "$VENV/bin/python" --no-deps "$WHEEL"

lock_after_install="$(sha256sum uv.lock | cut -d' ' -f1)"
[[ "$lock_before" == "$lock_after_install" ]] || fail "uv.lock changed during install"

CHECK_CODE='
import importlib.metadata as md
import os
import sys
import sysconfig
import tomllib

pyproject = tomllib.loads(open(sys.argv[1], "rb").read().decode("utf-8"))
expected = pyproject["project"]["version"]
venv = os.path.realpath(sys.argv[2])
repo = os.path.realpath(sys.argv[3])

import dkms  # noqa: E402
import dkms.main  # noqa: E402
from dkms.config import Settings  # noqa: E402
from dkms.main import create_app  # noqa: E402

app = create_app(Settings())
dkms_file = os.path.realpath(dkms.__file__)
purelib = os.path.realpath(sysconfig.get_paths()["purelib"])
problems = []
if not dkms_file.startswith(purelib + os.sep):
    problems.append(f"dkms imported from {dkms_file}, not site-packages {purelib}")
if not dkms_file.startswith(venv + os.sep):
    problems.append(f"dkms not inside venv {venv}")
if dkms_file.startswith(repo + os.sep):
    problems.append("dkms imported from the repository")
main_file = os.path.realpath(dkms.main.__file__)
if not main_file.startswith(venv + os.sep):
    problems.append(f"dkms.main imported from {main_file}, not inside venv {venv}")
installed = md.version("dkms")
if installed != expected:
    problems.append(f"installed version {installed} != pyproject {expected}")
if app.version != expected:
    problems.append(f"app version {app.version} != pyproject {expected}")
print(f"dkms.__file__={dkms_file}")
print(f"installed_version={installed} pyproject_version={expected} app_version={app.version}")
print(f"app_routes={len(app.routes)}")
if problems:
    for p in problems:
        print("PROBLEM: " + p)
    sys.exit(1)
print("wheel import: ok")
'

echo "wheel-smoke: importing dkms with python -I from an empty directory"
(
  cd "$EMPTY_CWD"
  env -i PATH="$VENV/bin:/usr/bin:/bin" LANG=C.UTF-8 \
    DKMS_ENVIRONMENT=test \
    "$VENV/bin/python" -I -c "$CHECK_CODE" \
      "$REPO_ROOT/pyproject.toml" "$VENV" "$REPO_ROOT"
) || fail "import check failed"

lock_after="$(sha256sum uv.lock | cut -d' ' -f1)"
[[ "$lock_before" == "$lock_after" ]] || fail "uv.lock changed"
echo "wheel-smoke: PASS (uv.lock unchanged)"
