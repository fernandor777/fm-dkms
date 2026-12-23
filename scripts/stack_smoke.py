#!/usr/bin/env python3
"""Full-stack semantic search smoke test against compose.yaml (stdlib only).

Starts its own throwaway Compose project (unique name, own host ports) with the `ml` profile and
semantic search on, seeds one tenant profile, uploads a document, waits for the real worker to index
it and runs `semantic` and `hybrid` searches through the shipped API image. The project and its
volumes are removed afterwards; no other project is touched.

Needs Docker, the pinned model files (`make models-fetch`) and uv. It builds images, so it is slow.
Run it with `make test-stack-ml`.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from collections.abc import Callable
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
TENANT = "smoke-tenant"
PG_PASSWORD = "smoke-only"
DOCUMENT = (
    "Requisitos para cercas y vallados.\n\n"
    "La altura maxima de una cerca en suelo urbano es de dos metros. "
    "Se necesita licencia municipal antes de iniciar la obra.\n"
)
QUERY = "cuanto puede medir de alto un vallado"
# Unrelated text that must rank below the document, so that meaningless vectors are caught.
DISTRACTORS = (
    "El horario de la biblioteca municipal es de lunes a viernes por la manana.",
    "La recogida de residuos organicos se realiza los martes y los jueves.",
    "El torneo de ajedrez escolar se celebrara en el polideportivo.",
)


def free_port() -> str:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return str(sock.getsockname()[1])


def request(
    url: str, *, data: bytes | None = None, headers: dict[str, str] | None = None
) -> tuple[int, dict]:
    req = urllib.request.Request(url, data=data, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=60) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read() or b"{}")


def wait_for(what: str, probe: Callable[[], bool], timeout: float) -> None:
    deadline = time.monotonic() + timeout
    while True:
        try:
            if probe():
                print(f"[PASS] {what}", flush=True)
                return
        except (OSError, ValueError):
            pass
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out: {what}")
        time.sleep(3)


def main() -> int:
    project = f"dkms-smoke-{uuid.uuid4().hex[:8]}"
    env = dict(os.environ)
    env.update(
        COMPOSE_PARALLEL_LIMIT="1",
        COMPOSE_BAKE="false",
        DEV_SEMANTIC_ENABLED="true",
        DEV_PG_PASSWORD=PG_PASSWORD,
        # The dev volume has a fixed name in compose.yaml; this stack must never share it.
        DEV_PG_VOLUME=f"{project}-pgdata",
        DEV_API_HOST_PORT=free_port(),
        DEV_PG_HOST_PORT=free_port(),
        DEV_S3_HOST_PORT=free_port(),
    )
    compose = ["docker", "compose", "-p", project, "-f", str(REPO / "compose.yaml")]
    compose += ["--profile", "ml"]
    base = f"http://127.0.0.1:{env['DEV_API_HOST_PORT']}"
    identity = {"X-User-Id": "smoke-user", "X-Tenant-Id": TENANT}

    def run(args: list[str], **extra: str) -> None:
        subprocess.run(args, cwd=REPO, env={**env, **extra}, check=True)

    config = subprocess.run(
        [*compose, "config", "--format", "json"],
        cwd=REPO,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    volumes = [v.get("name", "") for v in json.loads(config.stdout)["volumes"].values()]
    if not all(name.startswith(project) for name in volumes):
        # `down -v` below would delete them.
        print(f"[FAIL] refusing to run: shared volumes {volumes}", file=sys.stderr)
        return 1

    try:
        run([*compose, "up", "-d", "--build", "--wait", "--wait-timeout", "900"])
        run(
            ["uv", "run", "--frozen", "python", "-m", "dkms.cli", "seed-profile"]
            + ["--tenant-id", TENANT],
            DKMS_MIGRATION_DATABASE_URL=(
                f"postgresql+psycopg://dkms:{PG_PASSWORD}@127.0.0.1:{env['DEV_PG_HOST_PORT']}/dkms"
            ),
        )

        def ready() -> bool:
            status, body = request(f"{base}/health/ready")
            return status == 200 and body["checks"]["models"] == "ok"

        wait_for("API is ready and reaches the embedder", ready, 600)

        def upload(title: str, content: str, key: str) -> str:
            boundary = uuid.uuid4().hex
            metadata = json.dumps({"title": title, "language": "es"})
            body = (
                f"--{boundary}\r\n"
                'Content-Disposition: form-data; name="file"; filename="doc.txt"\r\n'
                f"Content-Type: text/plain\r\n\r\n{content}\r\n"
                f"--{boundary}\r\n"
                'Content-Disposition: form-data; name="metadata"\r\n'
                f"Content-Type: application/json\r\n\r\n{metadata}\r\n"
                f"--{boundary}--\r\n"
            ).encode()
            status, accepted = request(
                f"{base}/v1/documents",
                data=body,
                headers={
                    **identity,
                    "Content-Type": f"multipart/form-data; boundary={boundary}",
                    "Idempotency-Key": key,
                },
            )
            assert status == 202, f"upload returned {status} {accepted.get('code')}"
            return str(accepted["document_id"])

        def indexed(document_id: str) -> bool:
            url = f"{base}/v1/documents/{document_id}/processing"
            state = request(url, headers=identity)[1]["versions"]["items"][0]["index_status"]
            assert state != "FAILED", f"indexing failed for {document_id}"
            return state == "READY"

        others = [
            upload(f"Aviso {number}", text, f"{project}-{number}")
            for number, text in enumerate(DISTRACTORS)
        ]
        wanted = upload("Cercas", DOCUMENT, project)
        for document_id in (*others, wanted):
            wait_for("worker indexed a document", lambda d=document_id: indexed(d), 900)

        for mode in ("semantic", "hybrid"):
            payload = json.dumps({"query": QUERY, "mode": mode, "limit": 5}).encode()
            status, result = request(
                f"{base}/v1/knowledge/search",
                data=payload,
                headers={**identity, "Content-Type": "application/json"},
            )
            assert status == 200, f"{mode} search returned {status} {result.get('code')}"
            first = result["results"][0]["document_id"] if result["results"] else None
            assert first == wanted, f"{mode} search did not rank the document first"
            print(f"[PASS] {mode} search ranked the document first", flush=True)
        print("stack smoke: passed")
        return 0
    except (AssertionError, subprocess.CalledProcessError) as exc:
        print(f"[FAIL] {exc}", file=sys.stderr)
        subprocess.run([*compose, "logs", "--tail", "30"], cwd=REPO, env=env, check=False)
        return 1
    finally:
        subprocess.run([*compose, "down", "-v", "--remove-orphans"], cwd=REPO, env=env, check=False)


if __name__ == "__main__":
    raise SystemExit(main())
