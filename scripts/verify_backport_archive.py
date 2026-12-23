"""Safely extract a candidate and compare its complete contents with app and wheels."""

import argparse
import json
import os
from pathlib import Path
import tarfile
import tempfile
import zipfile

try:
    from .build_backports import ROOT, digest, unpack, verified_bytes
except ImportError:
    from build_backports import ROOT, digest, unpack, verified_bytes


def validate_file_sets(archived: frozenset[str], generated: frozenset[str]) -> None:
    if not archived or archived != generated:
        raise ValueError(
            "Archive/generated file sets differ: missing="
            + repr(sorted(generated - archived))
            + " extra="
            + repr(sorted(archived - generated))
        )


def verify(root: Path, archive: Path | None = None, generated: Path | None = None) -> dict:
    if not root.is_relative_to(ROOT / ".build"):
        raise ValueError("Expected a dependency build under this worktree's .build")
    if archive is None:
        candidates = tuple((root / "release-HOLD").glob("Splunk_TA_Dynatrace-*.tar.gz"))
        if len(candidates) != 1:
            raise ValueError("Provide one explicit candidate archive")
        archive = candidates[0]
    generated = generated or root / "app-output/Splunk_TA_Dynatrace"
    manifest = json.loads((root / "review-manifest.json").read_text())
    destination = Path(tempfile.mkdtemp(prefix="verified-", dir=root))
    app = unpack(archive, destination)
    if app.name != "Splunk_TA_Dynatrace":
        raise ValueError("Unexpected app root")
    with tarfile.open(archive) as stream:
        files = tuple(member for member in stream.getmembers() if member.isfile())
        generated_files = tuple(path for path in generated.rglob("*") if path.is_file())
        if any(path.is_symlink() for path in generated.rglob("*")):
            raise ValueError("Generated app contains a symlink")
        validate_file_sets(
            frozenset(str(Path(member.name).relative_to(app.name)) for member in files),
            # SLIM consumes this build-control file; it must not ship in the app.
            frozenset(
                str(path.relative_to(generated))
                for path in generated_files
                if path.relative_to(generated) != Path(".slimignore")
            ),
        )
        for member in files:
            relative = Path(member.name).relative_to(app.name)
            if (
                member.mode & 0o022
                or "local" in relative.parts
                or member.name.endswith((".pyc", ".so", ".dylib"))
            ):
                raise ValueError("Forbidden mode/path: " + member.name)
            if (generated / relative).read_bytes() != (app / relative).read_bytes():
                raise ValueError("Archive differs from generated file: " + member.name)
    for name in (
        "dynatrace_api_v2",
        "dynatrace_entity",
        "dynatrace_problem",
        "dynatrace_timeseries_single_metric",
        "dynatrace_timeseries_metrics",
        "dynatrace_timeseries_metrics_v2",
    ):
        if not os.access(app / "bin" / (name + ".py"), os.X_OK):
            raise ValueError("Non-executable modular input: " + name)
    if json.loads((app / "dependency-provenance.json").read_text()) != manifest:
        raise ValueError("Packaged provenance differs from the dependency build")
    verified = 0
    for row in manifest["runtime_wheels"]:
        wheel = root / "wheelhouse" / row["filename"]
        verified_bytes(wheel.read_bytes(), row["sha256"])
        with zipfile.ZipFile(wheel) as stream:
            for name in stream.namelist():
                if name.endswith("/") or name.endswith(".dist-info/RECORD"):
                    continue  # pip regenerates RECORD during target installation.
                if (app / "lib" / name).read_bytes() != stream.read(name):
                    raise ValueError("Packaged runtime differs from wheel: " + name)
                verified += 1
    result = {
        "archive": str(archive),
        "archive_sha256": digest(archive.read_bytes()),
        "archive_bytes": archive.stat().st_size,
        "archive_files_identical_to_generated": len(files),
        "wheel_files_identical_to_extracted": verified,
        "app": str(app),
    }
    (root / "artifact-verification.json").write_text(json.dumps(result, indent=2) + "\n")
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("build_dir", type=Path)
    parser.add_argument("--archive", type=Path)
    parser.add_argument("--generated", type=Path)
    args = parser.parse_args()
    print(
        json.dumps(
            verify(
                args.build_dir.resolve(strict=True),
                args.archive.resolve(strict=True) if args.archive else None,
                args.generated.resolve(strict=True) if args.generated else None,
            )
        )
    )


if __name__ == "__main__":
    main()
