#!/usr/bin/env python3
"""Record observed image identities and runtime versions into infra/images.lock.json.

Stdlib only. Run after `make build` and with the persistent dev stack up (`make infra-up`),
because the PostgreSQL and pgvector versions are read from the running container with psql.
Pinned references are read from the Dockerfile and compose.yaml, so the file cannot drift
from what was built. Exits non-zero on any failed observation; nothing is written then.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "infra" / "images.lock.json"
DEV_PROJECT = "dkms-dev"
BUILT_TARGETS = ("base", "api", "test", "s3dev")


class ObservationError(RuntimeError):
    pass


def run(args: list[str]) -> str:
    proc = subprocess.run(args, capture_output=True, text=True, check=False, cwd=REPO)
    if proc.returncode != 0:
        raise ObservationError(
            f"command failed ({proc.returncode}): {' '.join(args)}\n{proc.stderr.strip()}"
        )
    return proc.stdout


def pinned_ref(text: str, pattern: str, label: str) -> str:
    match = re.search(pattern, text)
    if match is None:
        raise ObservationError(f"cannot find {label} pin in source file")
    return match.group(1)


def inspect(ref: str) -> dict[str, Any]:
    data = json.loads(run(["docker", "image", "inspect", ref, "--format", "{{json .}}"]))
    return {
        "image_id": data["Id"],
        "repo_digests": data.get("RepoDigests") or [],
        "platform": f"{data.get('Os')}/{data.get('Architecture')}",
        "created": data.get("Created"),
        "size_bytes": data.get("Size"),
        "env": data.get("Config", {}).get("Env") or [],
    }


def in_container(image: str, args: list[str]) -> str:
    return run(
        ["docker", "run", "--rm", "--network", "none", "--entrypoint", args[0], image, *args[1:]]
    ).strip()


def package_version(image: str, package: str) -> str:
    code = "import importlib.metadata as m, sys; print(m.version(sys.argv[1]))"
    return in_container(image, ["python", "-c", code, package])


def psql(sql: str) -> str:
    compose = ["docker", "compose", "-p", DEV_PROJECT, "-f", str(REPO / "compose.yaml")]
    status = run([*compose, "ps", "--status", "running", "--services"])
    if "postgres" not in status.split():
        raise ObservationError(
            "postgres service of the dev stack is not running; run `make infra-up` first"
        )
    return run(
        [*compose, "exec", "-T", "postgres", "psql", "-U", "dkms", "-d", "dkms", "-tAX", "-c", sql]
    ).strip()


def os_release(image: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in in_container(image, ["cat", "/etc/os-release"]).splitlines():
        if "=" in line:
            key, _, raw = line.partition("=")
            values[key] = raw.strip('"')
    return {
        k: values[k] for k in ("PRETTY_NAME", "ID", "VERSION_ID", "VERSION_CODENAME") if k in values
    }


def main() -> int:
    dockerfile = (REPO / "Dockerfile").read_text(encoding="utf-8")
    compose_dev = (REPO / "compose.yaml").read_text(encoding="utf-8")
    python_ref = pinned_ref(dockerfile, r"ARG PYTHON_IMAGE=(\S+)", "python base")
    pg_ref = pinned_ref(compose_dev, r"image: (pgvector/\S+)", "postgres")
    uv_version = pinned_ref(dockerfile, r"ARG UV_VERSION=(\S+)", "uv")

    try:
        python_inspect = inspect(python_ref)
        pg_inspect = inspect(pg_ref)
        built = {}
        for target in BUILT_TARGETS:
            ref = f"dkms/{target}:dev"
            built[target] = {"tag": ref, **inspect(ref)}
            built[target].pop("env")

        api_ref = "dkms/api:dev"
        observed_python = in_container(
            api_ref, ["python", "-c", "import platform; print(platform.python_version())"]
        )
        base_uv = in_container("dkms/base:dev", ["uv", "--version"])
        pg_env = {e.split("=", 1)[0]: e.split("=", 1)[1] for e in pg_inspect["env"] if "=" in e}
        pg_env_version = pg_env.get("PG_VERSION", "unknown")
        server_version = psql("SHOW server_version")
        server_version_num = psql("SHOW server_version_num")
        installed_vector = psql("SELECT extversion FROM pg_extension WHERE extname = 'vector'")
        default_vector = psql(
            "SELECT default_version FROM pg_available_extensions WHERE name = 'vector'"
        )
        pg_settings = {"server_version": server_version, "server_version_num": server_version_num}
        if not server_version.startswith("16."):
            raise ObservationError(
                f"expected PostgreSQL 16 from the pinned image, observed {server_version!r}"
            )
        packages = {
            "dkms/api:dev": {
                p: package_version("dkms/api:dev", p)
                for p in (
                    "fastapi",
                    "pydantic",
                    "uvicorn",
                    "boto3",
                    "psycopg",
                    "pgvector",
                    "SQLAlchemy",
                )
            },
            "dkms/test:dev": {
                p: package_version("dkms/test:dev", p) for p in ("pytest", "ruff", "mypy")
            },
            "dkms/s3dev:dev": {p: package_version("dkms/s3dev:dev", p) for p in ("moto",)},
        }
        os_info = os_release("dkms/base:dev")
    except ObservationError as exc:
        print(f"lock_images: {exc}", file=sys.stderr)
        return 1

    lock = {
        "schema": 1,
        "inspected_at": dt.datetime.now(dt.UTC).date().isoformat(),
        "uv_lock_sha256": hashlib.sha256((REPO / "uv.lock").read_bytes()).hexdigest(),
        "uv_version": uv_version,
        "images": {
            "python_base": {
                "reference": python_ref,
                "index_digest_pinned": python_ref.split("@", 1)[1],
                "repo_digests": python_inspect["repo_digests"],
                "platform": python_inspect["platform"],
            },
            "postgres": {
                "reference": pg_ref,
                "index_digest_pinned": pg_ref.split("@", 1)[1],
                "repo_digests": pg_inspect["repo_digests"],
                "platform": pg_inspect["platform"],
                "image_env_PG_VERSION": pg_env_version,
            },
            "built": built,
        },
        "observed": {
            "python_version_in_api_image": observed_python,
            "uv_in_base_image": base_uv,
            "postgres_server_version": pg_settings["server_version"],
            "postgres_server_version_num": pg_settings["server_version_num"],
            "pgvector_installed_extversion": installed_vector or None,
            "pgvector_default_version": default_vector,
            "os_release_base_image": os_info,
            "python_packages": packages,
        },
        "policy": {
            "postgres_patch_baseline": "16.15 (current PostgreSQL 16 minor on 2026-11-05)",
            "s3dev_durable": False,
        },
    }
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(lock, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(f"lock_images: wrote {OUT.relative_to(REPO)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
