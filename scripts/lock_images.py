#!/usr/bin/env python3
"""Record observed image identities and runtime versions into infra/images.lock.json.

Stdlib only. Run after `make build` and `make build-ml` and with the persistent dev stack up
(`make infra-up`),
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
BUILT_TARGETS = ("base", "api", "test", "s3dev", "worker", "embedder", "test-ml")
# Tesseract traineddata files that the worker image must provide (plan 3.3, MVP-004b).
OCR_LANGS = ("eng", "spa", "osd")
OCR_PACKAGES = (
    "tesseract-ocr",
    "libtesseract5",
    "tesseract-ocr-eng",
    "tesseract-ocr-spa",
    "tesseract-ocr-osd",
    "libmagic1",
    "libglib2.0-0",
)
# Runs inside the worker container (read-only root, tmpfs /tmp, no network). Writes two PNGs
# with Pillow, then OCRs them with the tesseract CLI. Stdout is the OCR text.
OCR_PROBE = (
    "from PIL import Image, ImageDraw, ImageFont\n"
    "f = ImageFont.load_default(size=48)\n"
    "for p, t in [('/tmp/en.png', 'Building permit application'),"
    " ('/tmp/es.png', 'Solicitud de permiso de construcción, ñ á é')]:\n"
    "    im = Image.new('RGB', (1400, 120), 'white')\n"
    "    ImageDraw.Draw(im).text((20, 20), t, fill='black', font=f)\n"
    "    im.save(p)\n"
)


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


def in_container_ro(image: str, args: list[str]) -> str:
    """Run like the worker runs: read-only root, bounded tmpfs /tmp, no network."""
    return run(
        [
            "docker",
            "run",
            "--rm",
            "--network",
            "none",
            "--read-only",
            "--tmpfs",
            "/tmp:size=512m",
            "--entrypoint",
            args[0],
            image,
            *args[1:],
        ]
    ).strip()


def debian_snapshot(dockerfile: str) -> str:
    return pinned_ref(dockerfile, r"ARG DEBIAN_SNAPSHOT=(\S+)", "debian snapshot")


def observe_worker(image: str, snapshot: str) -> dict[str, Any]:
    """Observe the worker image: OCR packages, traineddata hashes, CPU torch, offline imports."""
    tess_version = in_container_ro(image, ["sh", "-c", "tesseract --version 2>&1 | head -1"])
    langs_raw = in_container_ro(image, ["sh", "-c", "tesseract --list-langs 2>&1"])
    # tesseract prints a header line, then one `tessdata/<lang>` entry per language.
    langs = [Path(line.strip()).name for line in langs_raw.splitlines()[1:] if line.strip()]
    missing = [lang for lang in OCR_LANGS if lang not in langs]
    if missing:
        raise ObservationError(f"worker image lacks tesseract languages: {missing}")
    hash_out = in_container_ro(
        image,
        [
            "sha256sum",
            *(f"/usr/share/tesseract-ocr/5/tessdata/{lang}.traineddata" for lang in OCR_LANGS),
        ],
    )
    traineddata = {}
    for line in hash_out.splitlines():
        digest, _, path = line.partition("  ")
        traineddata[Path(path).stem] = {"sha256": digest, "path": path}
    if set(traineddata) != set(OCR_LANGS):
        raise ObservationError(f"traineddata hash set incomplete: {sorted(traineddata)}")
    dpkg = in_container_ro(
        image,
        ["dpkg-query", "-W", "-f=${Package}=${Version}\n", *OCR_PACKAGES],
    ).splitlines()
    torch_line = in_container_ro(
        image,
        ["python", "-c", "import torch; print(torch.__version__, torch.cuda.is_available())"],
    )
    if torch_line != f"{torch_line.split()[0]} False" or "+cpu" not in torch_line:
        raise ObservationError(f"expected CPU-only torch without CUDA, observed {torch_line!r}")
    imports = in_container_ro(
        image,
        ["python", "-c", "import docling, sentence_transformers, torch; print('imports ok')"],
    )
    if imports != "imports ok":
        raise ObservationError(f"offline import smoke failed: {imports!r}")
    ocr_en = in_container_ro(
        image,
        ["sh", "-c", 'python -c "$0" && tesseract /tmp/en.png - -l eng 2>/dev/null', OCR_PROBE],
    )
    ocr_es = in_container_ro(
        image,
        [
            "sh",
            "-c",
            'python -c "$0" && tesseract /tmp/es.png - -l eng+spa 2>/dev/null',
            OCR_PROBE,
        ],
    )
    if "permit" not in ocr_en.lower():
        raise ObservationError(f"English OCR smoke did not recognise the text: {ocr_en!r}")
    if "solicitud" not in ocr_es.lower() or "permiso" not in ocr_es.lower():
        raise ObservationError(f"Spanish OCR smoke did not recognise the text: {ocr_es!r}")
    uid = in_container_ro(image, ["id", "-u"])
    if uid != "10001":
        raise ObservationError(f"worker must run as uid 10001, observed {uid}")
    return {
        "debian_snapshot": snapshot,
        "tesseract_version": tess_version,
        "tesseract_langs": langs,
        "traineddata": traineddata,
        "dpkg_packages": dpkg,
        "torch": torch_line,
        "imports": imports,
        "ocr_smoke": {"eng_on_png": ocr_en, "eng_spa_on_png": ocr_es},
        "runtime_uid": uid,
    }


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
        worker_observed = observe_worker("dkms/worker:dev", debian_snapshot(dockerfile))
        packages["dkms/worker:dev"] = {
            p: package_version("dkms/worker:dev", p)
            for p in ("docling", "sentence-transformers", "transformers", "torch")
        }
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
            "worker_image": worker_observed,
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
