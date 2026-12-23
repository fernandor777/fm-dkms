#!/usr/bin/env python3
"""MVP-032c container smoke: inspect already-built images and the Compose files (stdlib only).

Does not build anything. Requires dkms/api:dev and dkms/s3dev:dev; dkms/worker:dev and dkms/embedder:dev
are checked
when it exists and reported as not checked otherwise. Exit codes: 0 all checks passed, 1 at
least one check failed, 2 a required image or tool is missing (nothing was checked).

Per image (config from `docker image inspect`, runtime from a hardened `docker run`):
  - Config.User is non-root and `id -u` inside the container is not 0;
  - the root filesystem is read-only; /tmp is writable only with --tmpfs;
  - image environment has no non-empty variable whose name contains PASSWORD, SECRET, TOKEN,
    KEY or DSN (except the explicit allowlist below); DKMS_DEBUG is not enabled;
  - api defines a HEALTHCHECK;
  - Python version equals .python-version;
  - installed distributions (importlib.metadata, inside the container) equal the set from
    `uv export --frozen --no-dev --no-emit-project --no-hashes` for that image (plus --group
    s3dev, or --extra ml for worker), evaluated for the image architecture, plus dkms itself
    for images that install the project. pip/setuptools/wheel are tolerated only when present.

Static (no container run):
  - Dockerfile ARG PYTHON_IMAGE and UV_VERSION equal infra/images.lock.json;
  - uv.lock sha256 equals infra/images.lock.json uv_lock_sha256 (scripts/lock_images.py writes
    it from the current uv.lock, so a mismatch means the lock file must be re-inspected);
  - Compose config (`docker compose config --format json`): every service except the excluded
    ones has read_only true, cap_drop containing ALL and security_opt no-new-privileges:true.

Negative-control options (testing only): --compose-dev, --compose-test replace the Compose
files; --requirements-file replaces the uv export output for every image.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
DEV_COMPOSE = REPO / "compose.yaml"
TEST_COMPOSE = REPO / "compose.test.yaml"
DEV_PROFILES = ["ml"]
TEST_PROFILES = ["gateway", "ml", "ml-integration", "ml-eval", "s3-provider"]

# Compose services that are not required to be read-only, cap-dropped, no-new-privileges.
EXCLUDED_SERVICES = {
    "postgres": "needs its own capabilities (entrypoint chown and privilege drop of the data "
    "directory); excluded by MVP-032c",
}

# Environment variables whose names match a secret-like part but are not secrets.
ENV_ALLOWLIST = {
    "GPG_KEY": "python release signing key fingerprint from the official python image (public)",
}
SECRET_NAME_PARTS = ("PASSWORD", "SECRET", "TOKEN", "KEY", "DSN")
TRUTHY = {"1", "true", "yes", "on"}

# Bootstrap packages tolerated only when present (never required).
BOOTSTRAP = ("pip", "setuptools", "wheel")

RUNTIME_FLAGS = [
    "--network",
    "none",
    "--read-only",
    "--cap-drop",
    "ALL",
    "--security-opt",
    "no-new-privileges",
]
ARCH_MARKER = {"amd64": "x86_64", "arm64": "aarch64"}
BASE_MARKER_ENV = {
    "sys_platform": "linux",
    "platform_system": "Linux",
    "os_name": "posix",
    "implementation_name": "cpython",
    "platform_python_implementation": "CPython",
    "python_version": "3.12",
    "python_full_version": "3.12.14",
}

INVENTORY_CODE = (
    "import importlib.metadata as m, json, platform\n"
    "dists = []\n"
    "for d in m.distributions():\n"
    "    dists.append([d.metadata['Name'] or '', d.version])\n"
    "print(json.dumps({'python': platform.python_version(), 'dists': dists}))\n"
)


@dataclass(frozen=True)
class ImageSpec:
    ref: str
    name: str
    required: bool
    group: str | None
    extra: str | None
    installs_project: bool
    healthcheck: bool


IMAGES = [
    ImageSpec("dkms/api:dev", "api", True, None, None, True, True),
    ImageSpec("dkms/s3dev:dev", "s3dev", True, "s3dev", None, False, False),
    ImageSpec("dkms/worker:dev", "worker", False, None, "ml", True, False),
    ImageSpec("dkms/embedder:dev", "embedder", False, None, "ml", True, True),
]


class ToolError(RuntimeError):
    """A tool needed for the checks is unavailable or returned unusable output (exit 2)."""


class Report:
    def __init__(self) -> None:
        self.failures: list[str] = []

    def check(self, name: str, ok: bool, detail: str = "") -> None:
        status = "PASS" if ok else "FAIL"
        suffix = f": {detail}" if detail else ""
        print(f"[{status}] {name}{suffix}")
        if not ok:
            self.failures.append(name)


def run(args: list[str], *, cwd: Path = REPO) -> subprocess.CompletedProcess[str]:
    return subprocess.run(args, cwd=cwd, capture_output=True, text=True, check=False)


def normalize(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def docker_inspect(ref: str) -> dict | None:
    proc = run(["docker", "image", "inspect", ref, "--format", "{{json .}}"])
    if proc.returncode != 0:
        return None
    data = json.loads(proc.stdout)
    return data


def docker_run(
    ref: str, argv: list[str], *, tmpfs: bool = False
) -> subprocess.CompletedProcess[str]:
    args = ["docker", "run", "--rm", *RUNTIME_FLAGS]
    if tmpfs:
        args += ["--tmpfs", "/tmp:size=64m"]
    args += ["--entrypoint", argv[0], ref, *argv[1:]]
    return run(args)


def eval_marker(marker: str, env: dict[str, str]) -> bool:
    """Evaluate the marker subset used by uv export: clauses of == / != joined by and / or."""
    if "(" in marker or ")" in marker:
        raise ToolError(f"unsupported marker (parentheses): {marker!r}")
    clause_re = re.compile(r"""^\s*([A-Za-z_][A-Za-z0-9_]*)\s*(==|!=)\s*(['"])(.*?)\3\s*$""")
    for conjunction in re.split(r"\s+or\s+", marker.strip()):
        holds = True
        for clause in re.split(r"\s+and\s+", conjunction.strip()):
            match = clause_re.match(clause)
            if match is None or match.group(1) not in env:
                raise ToolError(f"unsupported marker clause: {clause!r}")
            same = env[match.group(1)] == match.group(4)
            if (match.group(2) == "==") != same:
                holds = False
                break
        if holds:
            return True
    return False


REQ_LINE = re.compile(
    r"^(?P<name>[A-Za-z0-9][A-Za-z0-9._-]*)(?:\[[^\]]*\])?==(?P<version>[^\s;]+)"
    r"\s*(?:;\s*(?P<marker>.+?))?\s*$"
)


def parse_requirements(text: str, marker_env: dict[str, str]) -> dict[str, str]:
    expected: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        # uv export annotations are indented; comments start with '#'.
        if not line or line.startswith("#") or raw.startswith((" ", "\t")):
            continue
        match = REQ_LINE.match(line)
        if match is None:
            raise ToolError(f"unparsed requirement line: {line!r}")
        marker = match.group("marker")
        if marker and not eval_marker(marker, marker_env):
            continue
        name = normalize(match.group("name"))
        if name in expected:
            raise ToolError(f"duplicate requirement after markers: {name}")
        expected[name] = match.group("version")
    return expected


def uv_binary() -> str:
    found = shutil.which("uv")
    if found:
        return found
    fallback = Path.home() / ".local" / "bin" / "uv"
    if fallback.exists():
        return str(fallback)
    raise ToolError("uv not found on PATH (expected ~/.local/bin/uv)")


def uv_export(spec: ImageSpec) -> str:
    args = [uv_binary(), "export", "--frozen", "--no-dev", "--no-emit-project", "--no-hashes"]
    if spec.group:
        args += ["--group", spec.group]
    if spec.extra:
        args += ["--extra", spec.extra]
    proc = run(args)
    if proc.returncode != 0:
        raise ToolError(f"uv export failed for {spec.name}: {proc.stderr.strip()}")
    return proc.stdout


def project_metadata() -> tuple[str, str]:
    data = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))
    return data["project"]["name"], data["project"]["version"]


def check_image(
    report: Report,
    spec: ImageSpec,
    info: dict,
    expected_python: str,
    requirements_override: str | None,
) -> None:
    ref = spec.ref
    config = info.get("Config") or {}
    print(f"-- {ref}")

    user = config.get("User") or ""
    report.check(
        f"{spec.name}: configured user is non-root",
        bool(user) and user.split(":")[0] not in ("0", "root"),
        f"User={user!r}",
    )

    env_pairs = config.get("Env") or []
    secret_like: list[str] = []
    allowed: list[str] = []
    debug_on = False
    for pair in env_pairs:
        name, _, value = pair.partition("=")
        if name == "DKMS_DEBUG" and value.strip().lower() in TRUTHY:
            debug_on = True
        if not value or not any(part in name.upper() for part in SECRET_NAME_PARTS):
            continue
        if name in ENV_ALLOWLIST:
            allowed.append(f"{name} ({ENV_ALLOWLIST[name]})")
        else:
            secret_like.append(name)
    report.check(
        f"{spec.name}: no non-empty secret-like env variable",
        not secret_like,
        f"offending={secret_like}" if secret_like else f"allowlisted={allowed or 'none'}",
    )
    report.check(f"{spec.name}: DKMS_DEBUG not enabled", not debug_on)

    if spec.healthcheck:
        test = (config.get("Healthcheck") or {}).get("Test") or []
        report.check(f"{spec.name}: HEALTHCHECK defined", bool(test), f"Test={test!r}")

    uid = docker_run(ref, ["id", "-u"])
    report.check(
        f"{spec.name}: uid inside container is not 0",
        uid.returncode == 0 and uid.stdout.strip() not in ("", "0"),
        f"id -u={uid.stdout.strip()!r} rc={uid.returncode}",
    )

    root_write = docker_run(ref, ["sh", "-c", "touch /app/x"])
    report.check(
        f"{spec.name}: root filesystem read-only (touch /app/x)",
        root_write.returncode != 0 and "Read-only file system" in root_write.stderr,
        f"rc={root_write.returncode} {root_write.stderr.strip()[:120]}",
    )
    tmp_no_tmpfs = docker_run(ref, ["sh", "-c", "touch /tmp/x"])
    report.check(
        f"{spec.name}: /tmp not writable without --tmpfs",
        tmp_no_tmpfs.returncode != 0 and "Read-only file system" in tmp_no_tmpfs.stderr,
        f"rc={tmp_no_tmpfs.returncode}",
    )
    tmp_tmpfs = docker_run(ref, ["sh", "-c", "touch /tmp/x && test -f /tmp/x"], tmpfs=True)
    report.check(
        f"{spec.name}: /tmp writable with --tmpfs",
        tmp_tmpfs.returncode == 0,
        f"rc={tmp_tmpfs.returncode}",
    )

    inventory_run = docker_run(ref, ["python", "-I", "-c", INVENTORY_CODE])
    if inventory_run.returncode != 0:
        report.check(
            f"{spec.name}: inventory inside container", False, inventory_run.stderr.strip()
        )
        return
    inventory = json.loads(inventory_run.stdout)
    report.check(
        f"{spec.name}: Python version equals .python-version",
        inventory["python"] == expected_python,
        f"observed={inventory['python']} expected={expected_python}",
    )

    arch = info.get("Architecture", "")
    if arch not in ARCH_MARKER:
        raise ToolError(f"unsupported image architecture for marker evaluation: {arch!r}")
    marker_env = {**BASE_MARKER_ENV, "platform_machine": ARCH_MARKER[arch]}
    if requirements_override is None:
        requirements_text = uv_export(spec)
    else:
        requirements_text = requirements_override
    expected = parse_requirements(requirements_text, marker_env)
    if spec.installs_project:
        project_name, project_version = project_metadata()
        expected[normalize(project_name)] = project_version

    installed: dict[str, list[str]] = {}
    for name, version in inventory["dists"]:
        installed.setdefault(normalize(name), []).append(version)
    duplicates = sorted(n for n, versions in installed.items() if len(versions) > 1)
    tolerated = sorted(f"{n}=={installed[n][0]}" for n in BOOTSTRAP if n in installed)
    unexpected_extra = sorted(
        f"{n}=={installed[n][0]}" for n in installed if n not in expected and n not in BOOTSTRAP
    )
    missing = sorted(f"{n}=={v}" for n, v in expected.items() if n not in installed)
    mismatch = sorted(
        f"{n}: expected {v}, installed {installed[n][0]}"
        for n, v in expected.items()
        if n in installed and installed[n][0] != v
    )
    ok = not (duplicates or unexpected_extra or missing or mismatch)
    detail = (
        f"expected={len(expected)} installed={sum(len(v) for v in installed.values())} "
        f"bootstrap_tolerated={tolerated or 'none'}"
    )
    report.check(f"{spec.name}: installed distributions equal frozen lock set", ok, detail)
    for label, items in (
        ("extra (not in lock)", unexpected_extra),
        ("missing (in lock, not installed)", missing),
        ("version mismatch", mismatch),
        ("duplicate distributions", duplicates),
    ):
        if items:
            print(f"       {label}: {items}")


def check_lock_files(report: Report) -> None:
    dockerfile = (REPO / "Dockerfile").read_text(encoding="utf-8")
    lock = json.loads((REPO / "infra" / "images.lock.json").read_text(encoding="utf-8"))
    dockerfile_python = re.search(r"ARG PYTHON_IMAGE=(\S+)", dockerfile)
    dockerfile_uv = re.search(r"ARG UV_VERSION=(\S+)", dockerfile)
    lock_python = lock["images"]["python_base"]["reference"]
    report.check(
        "Dockerfile PYTHON_IMAGE equals infra/images.lock.json python_base.reference",
        dockerfile_python is not None and dockerfile_python.group(1) == lock_python,
        f"Dockerfile={dockerfile_python.group(1) if dockerfile_python else None} "
        f"lock={lock_python}",
    )
    report.check(
        "Dockerfile UV_VERSION equals infra/images.lock.json uv_version",
        dockerfile_uv is not None and dockerfile_uv.group(1) == lock["uv_version"],
        f"Dockerfile={dockerfile_uv.group(1) if dockerfile_uv else None} lock={lock['uv_version']}",
    )
    uv_sha = hashlib.sha256((REPO / "uv.lock").read_bytes()).hexdigest()
    report.check(
        "uv.lock sha256 equals infra/images.lock.json uv_lock_sha256",
        uv_sha == lock["uv_lock_sha256"],
        f"uv.lock={uv_sha[:16]}... lock={lock['uv_lock_sha256'][:16]}...",
    )


def compose_services(path: Path, profiles: list[str]) -> dict[str, dict]:
    args = ["docker", "compose", "-f", str(path)]
    for profile in profiles:
        args += ["--profile", profile]
    args += ["config", "--format", "json"]
    proc = run(args)
    if proc.returncode != 0:
        raise ToolError(f"docker compose config failed for {path}: {proc.stderr.strip()}")
    data = json.loads(proc.stdout)
    return data.get("services") or {}


def check_compose(report: Report, label: str, path: Path, profiles: list[str]) -> None:
    services = compose_services(path, profiles)
    print(f"-- compose {label}: {path.name} profiles={profiles}")
    print(f"   {'service':<22}{'read_only':<11}{'cap_drop_ALL':<14}{'no_new_privs':<14}result")
    for name in sorted(services):
        svc = services[name]
        read_only = svc.get("read_only") is True
        cap_drop = [str(c).upper() for c in (svc.get("cap_drop") or [])]
        cap_ok = "ALL" in cap_drop
        sec = [str(s).lower().replace("=", ":") for s in (svc.get("security_opt") or [])]
        sec_ok = "no-new-privileges:true" in sec
        if name in EXCLUDED_SERVICES:
            print(f"   {name:<22}{'-':<11}{'-':<14}{'-':<14}excluded: {EXCLUDED_SERVICES[name]}")
            continue
        ok = read_only and cap_ok and sec_ok
        print(
            f"   {name:<22}{str(read_only):<11}{str(cap_ok):<14}{str(sec_ok):<14}"
            f"{'ok' if ok else 'FAIL'}"
        )
        report.check(f"compose {label}: {name} hardened", ok)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--compose-dev", type=Path, default=DEV_COMPOSE)
    parser.add_argument("--compose-test", type=Path, default=TEST_COMPOSE)
    parser.add_argument(
        "--requirements-file",
        type=Path,
        default=None,
        help="NEGATIVE CONTROL ONLY: use this requirements text instead of uv export",
    )
    opts = parser.parse_args()

    try:
        if run(["docker", "info", "--format", "{{.ServerVersion}}"]).returncode != 0:
            raise ToolError("docker daemon not reachable")
        uv_binary()
        python_pin = (REPO / ".python-version").read_text(encoding="utf-8").strip()
        requirements_override = None
        if opts.requirements_file is not None:
            print(
                "NEGATIVE CONTROL: requirements read from "
                f"{opts.requirements_file} instead of uv export"
            )
            requirements_override = opts.requirements_file.read_text(encoding="utf-8")

        infos: list[tuple[ImageSpec, dict]] = []
        missing: list[str] = []
        for spec in IMAGES:
            info = docker_inspect(spec.ref)
            if info is None:
                if spec.required:
                    missing.append(spec.ref)
                else:
                    print(f"{spec.name}: not present, not checked")
                continue
            infos.append((spec, info))
        if missing:
            for ref in missing:
                print(
                    f"error: image {ref} not found; run `make build` (api, s3dev)", file=sys.stderr
                )
            return 2

        lock_sha_before = hashlib.sha256((REPO / "uv.lock").read_bytes()).hexdigest()
        report = Report()
        check_lock_files(report)
        for spec, info in infos:
            check_image(report, spec, info, python_pin, requirements_override)
        check_compose(report, "dev", opts.compose_dev, DEV_PROFILES)
        check_compose(report, "test", opts.compose_test, TEST_PROFILES)
        lock_sha_after = hashlib.sha256((REPO / "uv.lock").read_bytes()).hexdigest()
        report.check(
            "uv.lock unchanged by this check",
            lock_sha_before == lock_sha_after,
        )
    except ToolError as exc:
        print(f"container-smoke: error: {exc}", file=sys.stderr)
        return 2

    if report.failures:
        print(f"container-smoke: FAIL ({len(report.failures)} check(s) failed)")
        for name in report.failures:
            print(f"  - {name}")
        return 1
    print("container-smoke: PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
