"""Retain actual and upstream-base advisory reports. Never suppress or fix findings.

Success means reports were collected, not that the review package is approved.
pip-audit --no-deps is used ONLY for auditing a complete, already resolved
inventory; it is never used for building or installing dependencies.
"""

import argparse
import json
from pathlib import Path
import subprocess


def base_versions(manifest):
    bases = {
        row["name"].lower().replace("_", "-"): row["upstream_version"]
        for row in manifest["sources"]
    }
    return tuple(
        (row["name"], bases.get(row["name"].lower().replace("_", "-"), row["version"]))
        for row in manifest["runtime_wheels"]
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("review_dir", type=Path)
    parser.add_argument("--pip-audit", type=Path, required=True)
    args = parser.parse_args()
    root = args.review_dir.resolve(strict=True)
    auditor = str(args.pip_audit.resolve(strict=True))
    manifest = json.loads((root / "review-manifest.json").read_text())
    output = root / "audit"
    output.mkdir()  # Never overwrite evidence.
    version = subprocess.run(
        [auditor, "--version"], capture_output=True, text=True, check=True, timeout=20
    ).stdout.strip()
    summary = {"status": "HOLD", "auditor": version, "reports": {}}
    for label, rows in (
        ("actual", tuple((row["name"], row["version"]) for row in manifest["runtime_wheels"])),
        ("upstream-base", base_versions(manifest)),
        ("build-tools", tuple((row["name"], row["version"]) for row in manifest["build_wheels"])),
    ):
        requirements = output / (label + "-requirements.txt")
        requirements.write_text("".join("{}=={}\n".format(*row) for row in rows))
        report = output / (label + ".json")
        result = subprocess.run(
            [
                auditor,
                "-r",
                str(requirements),
                "--no-deps",
                "--disable-pip",
                "--progress-spinner",
                "off",
                "--aliases",
                "on",
                "--desc",
                "on",
                "-f",
                "json",
                "-o",
                str(report),
            ],
            capture_output=True,
            text=True,
            timeout=120,
        )
        (output / (label + ".log")).write_text(result.stdout + result.stderr)
        if result.returncode not in (0, 1):
            raise RuntimeError("Audit failed: see " + str(output))
        data = json.loads(report.read_text())
        dependencies = data["dependencies"]
        if len(dependencies) != len(rows):
            raise RuntimeError("Incomplete inventory coverage")
        summary["reports"][label] = {
            "exit_code": result.returncode,
            "dependencies": len(dependencies),
            "skipped": [row for row in dependencies if "skip_reason" in row],
            "findings": [
                {
                    "name": row["name"],
                    "version": row["version"],
                    "id": finding["id"],
                    "aliases": finding.get("aliases", []),
                }
                for row in dependencies
                for finding in row.get("vulns", [])
            ],
        }
    (output / "summary.json").write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n")
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
