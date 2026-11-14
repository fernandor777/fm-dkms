"""S11-016f: log and audit hygiene of the process E2E run (stdlib only, no DKMS imports).

Two users of this module:

- ``tests/e2e/test_log_hygiene_s11_016f.py`` runs in the test container. It scans the API and
  worker log files, the audit, job and upload rows, and checks the positive controls.
- ``scripts/ci-e2e.sh`` runs ``python3 tests/e2e/log_hygiene.py scan ...`` on the host after the
  Compose logs are saved. The PostgreSQL server log and the Compose logs exist only there.

CLI (exit 0: no forbidden value found and every required control present; 1: a forbidden value
was found; 2: a required control is missing, a file is missing or no file was given):

    python3 tests/e2e/log_hygiene.py scan [--require NAME=FILE ...] FILE [FILE ...]

Only the NAMES of forbidden values are printed, never the values.

Why these values. A forbidden value is lower-case ASCII, shorter than 32 characters and not
hexadecimal. The DKMS log filter (``dkms.telemetry.logging``) masks mixed-case runs of 40 or more
characters and hexadecimal runs of 32 or more, so a value of that shape would be masked in the
DKMS JSON streams and a leak would never show. Such values are used as controls and as probes
instead: a planted lower-case value must survive the filter and be found. The one mixed-case
token (``long_token``) is scanned too, because PostgreSQL and nginx do not pass through the filter,
so a raw copy would reach them unmasked. Every value is searched lower-cased and in its
upper-case, URL-encoded (``%20``) and ``+`` forms, case-insensitively.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from urllib.parse import quote, quote_plus

__all__ = [
    "CONTROLS",
    "CONTROL_PATH",
    "FORBIDDEN",
    "PG_CONTROL",
    "leaked_names",
    "occurrences",
    "variants",
]

# Values the E2E fixture writes and that must never reach a log, an audit row or a job row.
FORBIDDEN: Mapping[str, str] = {
    "title": "expediente zqkv 7731",
    "filename": "zqkv-filename-7731.txt",
    "description": "zqkv-description-7731 resumen",
    "metadata": "zqkv-department-7731",
    "reference": "zqkv-reference-7731",
    "chunk": "zqkv-chunk-7731 texto normativo",
    "query": "zqkv-query-7731",
    "long_token": "Zq7Kv2Pm9Rt4Wx8Ld3Nb6Hc1Yf5Gj0Sa7Ue2Io9Ta",
}

# Controls: each must be found in its stream, so that an absent forbidden value means something.
# CONTROL_PATH is the path of a 404 probe; the API and the gateway access logs carry the path.
CONTROL_PATH: str = "zqkv-control-path-7731"
# PG_CONTROL is a literal inside a failing SQL statement; the PostgreSQL log carries the statement.
PG_CONTROL: str = "zqkv-pg-control-7731"
CONTROLS: Mapping[str, str] = {"path": CONTROL_PATH, "pg": PG_CONTROL}


def variants(value: str) -> frozenset[str]:
    """Every searched form of a value, all lower-cased (the haystack is lower-cased too)."""
    forms = {
        value,
        value.upper(),
        quote(value, safe=""),
        quote_plus(value),
        quote(value.upper(), safe=""),
    }
    return frozenset(form.lower() for form in forms)


def leaked_names(text: str) -> list[str]:
    """The names of the forbidden values that occur in ``text`` in any searched form."""
    haystack = text.lower()
    return sorted(
        name
        for name, value in FORBIDDEN.items()
        if any(form in haystack for form in variants(value))
    )


def occurrences(text: str, value: str) -> int:
    """How often the plain lower-cased value occurs in ``text`` (used for controls)."""
    return text.lower().count(value.lower())


def _scan(paths: Sequence[Path], requires: Sequence[tuple[str, Path]]) -> int:
    """Scan every path; each (control, file) pair must contain its control value."""
    if not paths:
        print("log-hygiene: FAIL: no file to scan", file=sys.stderr)
        return 2
    status = 0
    texts: dict[Path, str] = {}
    for path in paths:
        if not path.is_file():
            print(f"log-hygiene: FAIL: {path} is not a file", file=sys.stderr)
            return 2
        text = path.read_text(encoding="utf-8", errors="replace")
        texts[path.resolve()] = text
        leaks = leaked_names(text)
        print(
            f"log-hygiene: {path.name}: {len(text)} characters, forbidden names found: "
            f"{', '.join(leaks) if leaks else 'none'}"
        )
        if leaks:
            status = 1
    for control, required in requires:
        text = texts.get(required.resolve())
        if text is None:
            print(f"log-hygiene: FAIL: {required} was not scanned", file=sys.stderr)
            return 2
        hits = occurrences(text, CONTROLS[control])
        print(f"log-hygiene: control '{control}' in {required.name}: {hits} occurrence(s)")
        if hits == 0:
            print(
                f"log-hygiene: FAIL: control '{control}' is absent from {required.name}, "
                "so the scan of that stream proves nothing",
                file=sys.stderr,
            )
            return 2
    return status


def _parse_require(value: str) -> tuple[str, Path]:
    name, sep, file_name = value.partition("=")
    if not sep or name not in CONTROLS or not file_name:
        raise argparse.ArgumentTypeError(f"expected NAME=FILE with NAME in {sorted(CONTROLS)}")
    return name, Path(file_name)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="S11-016f log hygiene scan")
    sub = parser.add_subparsers(dest="command", required=True)
    scan = sub.add_parser("scan", help="scan files for forbidden values")
    scan.add_argument(
        "--require",
        action="append",
        default=[],
        type=_parse_require,
        metavar="NAME=FILE",
        help="the control NAME must occur in FILE (a stream capture check)",
    )
    scan.add_argument("files", nargs="*", type=Path)
    args = parser.parse_args(argv)
    return _scan(args.files, args.require)


if __name__ == "__main__":
    raise SystemExit(main())
