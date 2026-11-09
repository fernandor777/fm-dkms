#!/usr/bin/env python3
"""MVP-032e report generator for scripts/supply_chain.sh (stdlib only).

Reads the raw outputs written by scripts/supply_chain.sh (Syft SBOMs, Grype JSON, image inspect
data, tool versions) and writes the committed summaries:

  advisories.md        Grype match counts by severity and Critical/High findings per image
  licenses.md          license summary per image, derived from the CycloneDX SBOM
  image-manifest.json  reference, id, digests, sizes, base image, hashes, tool versions per image

Nothing here calls Docker or the network. Findings are reported as counts and listed records; this
module does not judge them.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from collections import Counter
from pathlib import Path
from typing import Any

SEVERITY_ORDER = ["Critical", "High", "Medium", "Low", "Negligible", "Unknown"]
COPYLEFT_FAMILIES = ["AGPL", "LGPL", "GPL", "MPL", "EUPL", "SSPL", "CC-BY-SA"]
UNKNOWN_LICENSE_VALUES = {"", "NOASSERTION", "UNKNOWN", "NONE", "(MISSING)"}
MISSING_LICENSE = "(missing)"
DKMS_TARGET_PREFIX = "dkms-"

ADVISORY_HEADER = """# Advisory scan (MVP-032e)

> **Point-in-time result.** These counts and records were produced at the time of the scan
> recorded below, from the Grype vulnerability database with the build date shown. They depend on
> that database and on the SBOM, and they will change as advisories are added or revised. This is
> **not a security assurance**: a missing finding does not mean the image is free of
> vulnerabilities, and a listed finding has not been triaged or judged exploitable here.
>
> Scope: OS packages and Python packages recorded in the image SBOM only. Source code is not
> analysed, nothing is scanned at runtime, and no signatures or provenance attestations are checked.

Generated (UTC): `{generated_at}`
"""

LICENSE_HEADER = """# License summary (MVP-032e)

> Derived from the CycloneDX SBOM of each image as reported by Syft. Values are the SPDX identifier
> or the raw license string Syft recorded. Missing and unknown values are listed for follow-up.
> Families marked as strong copyleft are flagged **for driver review only**. This is not legal
> advice and does not establish license compliance.

Generated (UTC): `{generated_at}`
"""


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def md_cell(value: object) -> str:
    text = "" if value is None else str(value)
    return text.replace("|", "\\|").replace("\n", " ")


def md_table(headers: list[str], rows: list[list[object]]) -> str:
    lines = ["| " + " | ".join(headers) + " |", "| " + " | ".join("---" for _ in headers) + " |"]
    lines.extend("| " + " | ".join(md_cell(cell) for cell in row) + " |" for row in rows)
    return "\n".join(lines)


def read_targets(path: Path) -> list[tuple[str, str]]:
    targets: list[tuple[str, str]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        name, ref = line.split("|", 1)
        targets.append((name, ref))
    return targets


def committed_sbom(out_dir: Path, name: str) -> Path:
    plain = out_dir / "sbom" / f"{name}.cdx.json"
    gz = out_dir / "sbom" / f"{name}.cdx.json.gz"
    if plain.exists() and gz.exists():
        raise SystemExit(f"error: both {plain} and {gz} exist")
    if plain.exists():
        return plain
    if gz.exists():
        return gz
    raise SystemExit(f"error: no committed SBOM for {name} in {out_dir / 'sbom'}")


def load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def severity_of(vuln: dict[str, Any]) -> str:
    raw = str(vuln.get("severity") or "Unknown")
    for known in SEVERITY_ORDER:
        if raw.lower() == known.lower():
            return known
    return raw


def parse_grype(path: Path) -> dict[str, Any]:
    data = load_json(path)
    descriptor = data.get("descriptor", {})
    records: list[dict[str, str]] = []
    for match in data.get("matches", []):
        vuln = match.get("vulnerability", {})
        artifact = match.get("artifact", {})
        fix = vuln.get("fix") or {}
        versions = [str(v) for v in fix.get("versions") or []]
        state = str(fix.get("state") or "unknown")
        records.append(
            {
                "severity": severity_of(vuln),
                "package": str(artifact.get("name", "")),
                "version": str(artifact.get("version", "")),
                "type": str(artifact.get("type", "")),
                "id": str(vuln.get("id", "")),
                "fix_versions": ", ".join(versions) if versions else "none",
                "fix_state": state,
                "fix_available": "yes" if state == "fixed" and versions else "no",
            }
        )
    counts: Counter[str] = Counter(record["severity"] for record in records)
    return {
        "records": records,
        "counts": counts,
        "grype_version": str(descriptor.get("version", "")),
    }


def sort_key(record: dict[str, str]) -> tuple[int, str, str, str]:
    rank = SEVERITY_ORDER.index(record["severity"]) if record["severity"] in SEVERITY_ORDER else 99
    return (rank, record["package"], record["version"], record["id"])


def severity_table_row(counts: Counter[str]) -> list[object]:
    return [counts.get(level, 0) for level in SEVERITY_ORDER]


def other_severities(counts: Counter[str]) -> dict[str, int]:
    return {k: v for k, v in sorted(counts.items()) if k not in SEVERITY_ORDER}


def build_advisories(
    targets: list[tuple[str, str]],
    scans: dict[str, dict[str, Any]],
    tool_lines: list[str],
    generated_at: str,
) -> str:
    parts = [ADVISORY_HEADER.format(generated_at=generated_at), "## Tools and database", ""]
    parts.extend(tool_lines)
    parts.append("")

    summary_rows: list[list[object]] = []
    for name, ref in targets:
        scan = scans[name]
        counts: Counter[str] = scan["counts"]
        critical_high = [r for r in scan["records"] if r["severity"] in ("Critical", "High")]
        with_fix = sum(1 for r in critical_high if r["fix_available"] == "yes")
        summary_rows.append(
            [
                name,
                ref,
                *severity_table_row(counts),
                sum(counts.values()),
                len(critical_high),
                with_fix,
            ]
        )
    parts.append("## Summary (Grype match records per severity)")
    parts.append("")
    parts.append(
        md_table(
            ["Image", "Reference", *SEVERITY_ORDER, "Total", "Critical+High", "C+H with fix"],
            summary_rows,
        )
    )
    parts.append("")
    parts.append(
        "Counts are Grype match records. One vulnerability can match several packages or "
        "locations, so counts are not unique CVE totals."
    )
    parts.append("")

    for name, ref in targets:
        scan = scans[name]
        counts = scan["counts"]
        parts.append(f"## {name}")
        parts.append("")
        parts.append(f"- Reference: `{ref}`")
        extra = other_severities(counts)
        if extra:
            parts.append(f"- Other severity labels reported: {extra}")
        parts.append("")
        parts.append("### Critical and High findings")
        parts.append("")
        selected = sorted(
            (r for r in scan["records"] if r["severity"] in ("Critical", "High")), key=sort_key
        )
        seen: set[tuple[str, ...]] = set()
        rows: list[list[object]] = []
        for record in selected:
            key = (record["severity"], record["package"], record["version"], record["id"])
            if key in seen:
                continue
            seen.add(key)
            rows.append(
                [
                    record["severity"],
                    record["package"],
                    record["version"],
                    record["type"],
                    record["id"],
                    record["fix_versions"],
                    record["fix_available"],
                ]
            )
        if rows:
            parts.append(
                md_table(
                    [
                        "Severity",
                        "Package",
                        "Installed",
                        "Type",
                        "Vulnerability",
                        "Fix version",
                        "Fix available",
                    ],
                    rows,
                )
            )
        else:
            parts.append("No Critical or High match records reported by this scan.")
        parts.append("")
    return "\n".join(parts).rstrip() + "\n"


def license_entries(component: dict[str, Any]) -> list[str]:
    values: list[str] = []
    for item in component.get("licenses") or []:
        if "expression" in item:
            values.append(str(item["expression"]))
        elif "license" in item:
            lic = item["license"]
            values.append(str(lic.get("id") or lic.get("name") or "UNREPORTED"))
    return values


def copyleft_families(text: str) -> list[str]:
    upper = text.upper()
    return [f for f in COPYLEFT_FAMILIES if re.search(rf"(?<![A-Z]){re.escape(f)}", upper)]


def summarize_licenses(sbom: dict[str, Any]) -> dict[str, Any]:
    components = sbom.get("components") or []
    counter: Counter[str] = Counter()
    missing: list[dict[str, str]] = []
    unknown: list[dict[str, str]] = []
    flagged: list[dict[str, str]] = []
    with_license = 0
    for component in components:
        base = {
            "name": str(component.get("name", "")),
            "version": str(component.get("version", "")),
            "type": str(component.get("type", "")),
        }
        values = license_entries(component)
        if not values:
            counter[MISSING_LICENSE] += 1
            missing.append({**base, "license": MISSING_LICENSE})
            continue
        with_license += 1
        for value in values:
            counter[value] += 1
            if value.strip().upper() in UNKNOWN_LICENSE_VALUES:
                unknown.append({**base, "license": value})
            for family in copyleft_families(value):
                flagged.append({**base, "license": value, "family": family})
    return {
        "components": len(components),
        "with_license": with_license,
        "counts": counter,
        "missing": missing,
        "unknown": unknown,
        "flagged": flagged,
    }


def build_licenses(
    targets: list[tuple[str, str]],
    licenses: dict[str, dict[str, Any]],
    generated_at: str,
) -> str:
    parts = [LICENSE_HEADER.format(generated_at=generated_at), "## Summary", ""]
    rows: list[list[object]] = []
    for name, _ref in targets:
        info = licenses[name]
        rows.append(
            [
                name,
                info["components"],
                info["with_license"],
                len(info["missing"]),
                len(info["unknown"]),
                len(info["flagged"]),
            ]
        )
    parts.append(
        md_table(
            [
                "Image",
                "Components",
                "With a license value",
                "Missing license",
                "Unknown/NOASSERTION values",
                "Copyleft-family flags",
            ],
            rows,
        )
    )
    parts.append("")
    for name, ref in targets:
        info = licenses[name]
        parts.append(f"## {name}")
        parts.append("")
        parts.append(f"- Reference: `{ref}`")
        parts.append("")
        parts.append("### License values (as reported)")
        parts.append("")
        counted = sorted(info["counts"].items(), key=lambda kv: (-kv[1], kv[0]))
        if counted:
            parts.append(md_table(["License", "Components"], [[k, v] for k, v in counted]))
        else:
            parts.append("No components in the SBOM.")
        parts.append("")
        parts.append("### Missing or unknown license values")
        parts.append("")
        review = info["missing"] + [u for u in info["unknown"]]
        if review:
            parts.append(
                "Compact list: `name version` per package type; a bracketed value is a known but "
                "unknown/NOASSERTION license."
            )
            parts.append("")
            by_type: dict[str, list[str]] = {}
            for r in review:
                label = f"{r['name']} {r['version']}".strip()
                if r["license"] != MISSING_LICENSE:
                    label += f" [{r['license']}]"
                by_type.setdefault(r["type"] or "unspecified", []).append(label)
            for ptype in sorted(by_type):
                items = by_type[ptype]
                parts.append(f"- **{ptype}** ({len(items)}): " + ", ".join(items))
        else:
            parts.append("None.")
        parts.append("")
        parts.append("### Strong-copyleft families flagged for driver review")
        parts.append("")
        if info["flagged"]:
            parts.append(
                md_table(
                    ["Name", "Version", "Type", "License value", "Family"],
                    [
                        [r["name"], r["version"], r["type"], r["license"], r["family"]]
                        for r in info["flagged"]
                    ],
                )
            )
        else:
            parts.append("None flagged.")
        parts.append("")
    return "\n".join(parts).rstrip() + "\n"


def dockerfile_python_image(repo: Path) -> str:
    text = (repo / "Dockerfile").read_text(encoding="utf-8")
    match = re.search(r"^ARG PYTHON_IMAGE=(\S+)\s*$", text, re.MULTILINE)
    if match is None:
        raise SystemExit("error: ARG PYTHON_IMAGE not found in Dockerfile")
    return match.group(1)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repo", type=Path, required=True)
    parser.add_argument("--raw", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--targets", type=Path, required=True)
    parser.add_argument("--generated-at", required=True)
    parser.add_argument("--git-commit", required=True)
    parser.add_argument("--git-dirty", choices=["true", "false"], required=True)
    parser.add_argument("--syft-image", required=True)
    parser.add_argument("--grype-image", required=True)
    args = parser.parse_args()

    repo: Path = args.repo
    raw: Path = args.raw
    out: Path = args.out
    generated_at: str = args.generated_at
    targets = read_targets(args.targets)

    syft_version = str(load_json(raw / "tools" / "syft-version.json")["version"])
    grype_version_info = load_json(raw / "tools" / "grype-version.json")
    grype_version = str(grype_version_info["version"])
    db_status = load_json(raw / "tools" / "grype-db-status.json")
    db_built = str(db_status.get("built", ""))
    db_schema = str(db_status.get("schemaVersion", ""))
    # One vulnerability DB is used for every scan in a run; the DB status is recorded per run.
    uv_lock_sha = sha256_file(repo / "uv.lock")
    python_image = dockerfile_python_image(repo)

    scans: dict[str, dict[str, Any]] = {}
    licenses: dict[str, dict[str, Any]] = {}
    manifest_images: dict[str, Any] = {}
    for name, ref in targets:
        scans[name] = parse_grype(raw / "grype" / f"{name}.json")
        licenses[name] = summarize_licenses(load_json(raw / "sbom" / f"{name}.cdx.json"))

        sbom_file = committed_sbom(out, name)
        inspect = load_json(raw / "meta" / f"{name}.inspect.json")[0]
        is_dkms = name.startswith(DKMS_TARGET_PREFIX)
        counts: Counter[str] = scans[name]["counts"]
        manifest_images[name] = {
            "reference": ref,
            "image_id": inspect["Id"],
            "repo_digests": sorted(inspect.get("RepoDigests") or []),
            "created": inspect["Created"],
            "size_bytes": inspect["Size"],
            "base_image": python_image if is_dkms else None,
            "base_image_source": "Dockerfile ARG PYTHON_IMAGE"
            if is_dkms
            else "external pinned image",
            "sbom_file": sbom_file.relative_to(out).as_posix(),
            "sbom_sha256": sha256_file(sbom_file),
            "sbom_bytes": sbom_file.stat().st_size,
            "sbom_components": len(
                load_json(raw / "sbom" / f"{name}.cdx.json").get("components") or []
            ),
            "grype_severity_counts": {k: counts[k] for k in sorted(counts)},
            "uv_lock_sha256": uv_lock_sha,
            "git_commit": args.git_commit,
            "git_worktree_dirty": args.git_dirty == "true",
            "tool_versions": {
                "syft": syft_version,
                "grype": grype_version,
                "grype_db_built": db_built,
                "grype_db_schema": db_schema,
            },
        }

    tool_lines = [
        f"- Syft `{syft_version}` (image `{args.syft_image}`)",
        f"- Grype `{grype_version}` (image `{args.grype_image}`)",
        f"- Grype vulnerability DB at scan time: built `{db_built}`, schema `{db_schema}`",
        "- Scan inputs: CycloneDX SBOMs produced by Syft from `docker save` tarballs; Grype ran on "
        "the SBOMs with `--network none` and the DB cache from the step above.",
    ]

    out.mkdir(parents=True, exist_ok=True)
    (out / "advisories.md").write_text(
        build_advisories(targets, scans, tool_lines, generated_at), encoding="utf-8"
    )
    (out / "licenses.md").write_text(
        build_licenses(targets, licenses, generated_at), encoding="utf-8"
    )

    manifest = {
        "schema": "dkms.supply-chain.image-manifest.v1",
        "generated_at": generated_at,
        "git_commit": args.git_commit,
        "git_worktree_dirty": args.git_dirty == "true",
        "uv_lock_sha256": uv_lock_sha,
        "tools": {
            "syft": {"image": args.syft_image, "version": syft_version},
            "grype": {
                "image": args.grype_image,
                "version": grype_version,
                "db_built": db_built,
                "db_schema": db_schema,
            },
        },
        "images": manifest_images,
    }
    (out / "image-manifest.json").write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    print(
        "report: wrote "
        f"{out / 'advisories.md'}, {out / 'licenses.md'}, {out / 'image-manifest.json'}"
    )


if __name__ == "__main__":
    main()
