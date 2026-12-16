"""Build the app-maintained, hash-locked dependencies. Never install or publish."""
from __future__ import annotations

import argparse
import base64
import csv
from dataclasses import dataclass
from email.parser import BytesParser
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import sys
import tarfile
from urllib.parse import quote, urlsplit
from urllib.request import urlopen
import zipfile

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = ROOT / "dependencies/backports/manifest.json"
LIMIT = 30_000_000


@dataclass(frozen=True)
class Artifact:
    url: str
    sha256: str


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def verified_bytes(data: bytes, expected: str) -> bytes:
    if not re.fullmatch(r"[0-9a-f]{64}", expected) or digest(data) != expected:
        raise ValueError("SHA-256 mismatch")
    return data


def safe_name(name: str) -> PurePosixPath:
    path = PurePosixPath(name)
    if (not name or path.is_absolute() or ".." in path.parts or "\\" in name
            or ":" in name or "\x00" in name or path == PurePosixPath(".")):
        raise ValueError(f"Unsafe archive path: {name!r}")
    return path


def validate_members(members: tuple[tarfile.TarInfo, ...]) -> None:
    names = tuple(str(safe_name(item.name)).casefold() for item in members)
    if len(set(names)) != len(names) or len(members) > 20000:
        raise ValueError("Duplicate or excessive archive members")
    if any(not (item.isfile() or item.isdir()) or item.size < 0 for item in members):
        raise ValueError("Links and special files are not allowed")
    if sum(item.size for item in members) > 150_000_000:
        raise ValueError("Expanded archive exceeds limit")


def replace_exact(text: str, old: str, new: str) -> str:
    if not old or text.count(old) != 1:
        raise ValueError("Packaging edit no longer matches exactly once")
    return text.replace(old, new, 1)


def normalized(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def requirements(items: tuple[dict, ...]) -> str:
    if len({normalized(item["name"]) for item in items}) != len(items):
        raise ValueError("Duplicate distribution")
    return "".join(f'{item["name"]}=={item["version"]} --hash=sha256:{item["sha256"]}\n'
                   for item in sorted(items, key=lambda item: normalized(item["name"])))


def runtime_lock_entries(text: str) -> tuple[tuple[str, str, str], ...]:
    entries = []
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        match = re.fullmatch(r"([A-Za-z0-9_.-]+)==([A-Za-z0-9_.!+-]+) --hash=sha256:([0-9a-f]{64})", line.strip())
        if match is None:
            raise ValueError("Each runtime dependency must have one exact version and SHA-256")
        name, version, checksum = match.groups()
        entries.append((normalized(name), version, checksum))
    if not entries or len({row[0] for row in entries}) != len(entries):
        raise ValueError("Empty or duplicate runtime dependencies")
    return tuple(sorted(entries))


def validate_runtime_lock(manifest: dict, text: str) -> None:
    entries = runtime_lock_entries(text)
    expected = tuple(sorted((normalized(row["name"]), row["version"])
                            for row in manifest["sources"] + manifest["runtime_wheels"]))
    if tuple((name, version) for name, version, _ in entries) != expected:
        raise ValueError("Source requirements differ from the dependency manifest")
    hashes = {name: checksum for name, _, checksum in entries}
    if any(hashes[normalized(row["name"])] != row["sha256"] for row in manifest["runtime_wheels"]):
        raise ValueError("Public runtime wheel hash differs from the dependency manifest")


def validate_rebuilt_lock(committed: str, rebuilt: str) -> None:
    if runtime_lock_entries(committed) != runtime_lock_entries(rebuilt):
        raise ValueError("Rebuilt runtime wheels do not match the committed lock")


def permitted_url(url: str) -> bool:
    parsed = urlsplit(url)
    return (parsed.scheme == "https" and not parsed.username and not parsed.password
            and parsed.hostname in ("files.pythonhosted.org", "launchpad.net", "raw.githubusercontent.com")
            and parsed.port in (None, 443))


def fetch(artifact: Artifact) -> bytes:
    if not permitted_url(artifact.url):
        raise ValueError("Source must be an approved public HTTPS host")
    with urlopen(artifact.url, timeout=45) as response:
        final = urlsplit(response.url)
        if final.scheme != "https" or not (final.hostname in (
                "files.pythonhosted.org", "launchpad.net", "launchpadlibrarian.net", "raw.githubusercontent.com") or
                (final.hostname or "").endswith(".launchpadlibrarian.net")):
            raise ValueError("Unexpected download redirect")
        payload = response.read(LIMIT + 1)
    if len(payload) > LIMIT:
        raise ValueError("Download exceeds limit")
    return verified_bytes(payload, artifact.sha256)


def write_json(path: Path, value: object) -> None:
    with path.open("x", encoding="utf-8") as stream:
        json.dump(value, stream, indent=2, sort_keys=True)
        stream.write("\n")


def download(item: dict, directory: Path) -> Path:
    filename = item.get("filename") or Path(urlsplit(item["url"]).path).name
    if len(safe_name(filename).parts) != 1:
        raise ValueError("Expected a plain download filename")
    path = directory / filename
    with path.open("xb") as stream:
        stream.write(fetch(Artifact(item["url"], item["sha256"])))
    return path


def unpack(source: Path, destination: Path) -> Path:
    with tarfile.open(source) as archive:
        members = tuple(archive.getmembers())
        validate_members(members)
        roots = {safe_name(item.name).parts[0] for item in members}
        if len(roots) != 1:
            raise ValueError("Expected a single source root")
        archive.extractall(destination, members=members, filter="data")
    return destination / next(iter(roots))


def run(command: list[str], *, cwd: Path, env: dict[str, str] | None = None) -> str:
    result = subprocess.run(command, cwd=cwd, env=env, text=True,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=300)
    if result.returncode:
        raise RuntimeError(f"Command failed ({command[0]}):\n{result.stdout}")
    return result.stdout


def member_bytes(archive: tarfile.TarFile, member: tarfile.TarInfo) -> bytes:
    if not member.isfile() or member.size > 2_000_000:
        raise ValueError("Expected a bounded regular patch or copyright file")
    stream = archive.extractfile(member)
    if stream is None:
        raise ValueError("Archive member has no readable contents")
    with stream:
        return stream.read()


def prepare_source(spec: dict, output: Path) -> Path:
    directory = output / "sources" / spec["name"]
    directory.mkdir()
    source_archive = download(spec, directory)
    source = unpack(source_archive, directory)
    for supplement in spec.get("supplements", []):
        download(supplement, source)
    if spec.get("patch_archive"):
        archive_path = download(spec["patch_archive"], directory)
        evidence = directory / "patches"
        evidence.mkdir()
        with tarfile.open(archive_path) as archive:
            validate_members(tuple(archive.getmembers()))
            for item in spec["patches"]:
                member = archive.getmember(item["member"])
                if not member.isfile() or member.size > 2_000_000:
                    raise ValueError("Unexpected patch member")
                payload = verified_bytes(member_bytes(archive, member), item["sha256"])
                path = evidence / safe_name(member.name).name
                path.write_bytes(payload)
                result = run(["patch", "--batch", "--fuzz=0", "-p1", "-i", str(path)], cwd=source)
                if "offset" in result.lower() or "fuzz" in result.lower():
                    raise ValueError("Patch context differs from reviewed source")
                (evidence / (path.name + ".result.txt")).write_text(result)
            copyright_member = archive.getmember("debian/copyright")
            (evidence / "debian-copyright.txt").write_bytes(member_bytes(archive, copyright_member))
    for edit in spec["edits"]:
        target = source / safe_name(edit["path"])
        target.write_text(replace_exact(target.read_text(), edit["old"], edit["new"]))
    write_json(directory / "provenance.json", spec)
    return source


def inspect_wheel(path: Path, name: str, version: str) -> dict:
    with zipfile.ZipFile(path) as wheel:
        names = wheel.namelist()
        for member in names:
            safe_name(member)
        if len(set(n.casefold() for n in names)) != len(names):
            raise ValueError("Duplicate wheel members")
        if any(n.lower().endswith((".so", ".dll", ".pyd", ".dylib")) for n in names):
            raise ValueError("Native libraries are forbidden in this portable build")
        metadata_names = [n for n in names if n.endswith(".dist-info/METADATA")]
        if len(metadata_names) != 1:
            raise ValueError("Expected one wheel METADATA")
        prefix = metadata_names[0].rsplit("/", 1)[0]
        metadata = BytesParser().parsebytes(wheel.read(metadata_names[0]))
        if normalized(metadata["Name"]) != normalized(name) or metadata["Version"] != version:
            raise ValueError(f"Unexpected wheel identity {metadata['Name']}=={metadata['Version']}; expected {name}=={version}")
        tags = BytesParser().parsebytes(wheel.read(prefix + "/WHEEL"))
        if tags["Root-Is-Purelib"] != "true" or any(
                not tag.endswith("-none-any") for tag in tags.get_all("Tag", [])):
            raise ValueError("Wheel is not portable pure Python")
        record_name = prefix + "/RECORD"
        rows = tuple(csv.reader(io.StringIO(wheel.read(record_name).decode())))
        if len({row[0] for row in rows}) != len(rows):
            raise ValueError("Duplicate wheel RECORD entries")
        if {row[0] for row in rows} != {n for n in names if not n.endswith("/")}:
            raise ValueError("Wheel RECORD is incomplete")
        for member, checksum, size in rows:
            if member == record_name and not checksum and not size:
                continue
            value = wheel.read(member)
            expected = "sha256=" + base64.urlsafe_b64encode(hashlib.sha256(value).digest()).decode().rstrip("=")
            if checksum != expected or size != str(len(value)):
                raise ValueError("Wheel RECORD integrity failure")
        licenses = sorted(n for n in names if re.match(
            r"(?i)(license|licence|notice|copying)", PurePosixPath(n).name))
        if not licenses:
            raise ValueError(f"No retained license/notice for {name}")
    return {"name": name, "version": version, "filename": path.name,
            "sha256": digest(path.read_bytes()), "requires_python": metadata.get("Requires-Python"),
            "requires_dist": metadata.get_all("Requires-Dist", []), "license_files": licenses}


def sbom(items: tuple[dict, ...]) -> dict:
    return {"bomFormat": "CycloneDX", "specVersion": "1.5", "version": 1,
            "metadata": {"properties": [{"name": "dynatrace:status", "value": "APP_MAINTAINED"}]},
            "components": [{"type": "library", "name": item["name"], "version": item["version"],
                            "purl": f'pkg:pypi/{normalized(item["name"])}@{quote(item["version"], safe="")}',
                            "hashes": [{"alg": "SHA-256", "content": item["sha256"]}]}
                           for item in items]}


def stage_package(output: Path, lock: str, inventory: dict) -> None:
    package = output / "overlay/package"
    package.mkdir(parents=True)
    # UCC reformats its input config in place. Only give it a disposable copy.
    shutil.copy2(ROOT / "globalConfig.json", output / "overlay/globalConfig.json")
    tracked = run(["git", "ls-files", "-z", "--", "package"], cwd=ROOT).split("\x00")
    for filename in filter(None, tracked):
        relative = safe_name(filename)
        if relative.parts[0] != "package" or any(
                part in ("local", "secrets.env", ".env", "passwords.conf") for part in relative.parts):
            raise ValueError("Unexpected tracked package path")
        source = ROOT / filename
        if source.is_symlink() or not source.is_file():
            raise ValueError("Only tracked regular package files may be staged")
        target = output / "overlay" / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
    for filename in ("LICENSE", "LICENSES/LicenseRef-Splunk-1-2020.txt"):
        run(["git", "ls-files", "--error-unmatch", filename], cwd=ROOT)
        source = ROOT / filename
        if source.is_symlink() or not source.is_file():
            raise ValueError("Expected tracked app license file")
        target = package / filename
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
    (package / "lib/requirements.txt").write_text(lock)
    shutil.copy2(ROOT / "dependencies/backports/README.md", package / "README.dependencies.md")
    shutil.copy2(ROOT / "dependencies/backports/SECURITY-REVIEW.md", package / "SECURITY-REVIEW.md")
    write_json(package / "dependency-provenance.json", inventory)
    write_json(package / "dependency-sbom.cdx.json", sbom(tuple(inventory["runtime_wheels"])))


def build(output: Path, manifest_path: Path = MANIFEST) -> None:
    if sys.version_info < (3, 12):
        raise ValueError("Build tooling requires Python >=3.12 for safe extraction; runtime remains 3.9")
    if not output.is_relative_to(ROOT / ".build") or output == ROOT / ".build":
        raise ValueError("Use a fresh child directory of this worktree's .build")
    manifest_bytes = manifest_path.read_bytes()
    manifest = json.loads(manifest_bytes)
    if manifest["schema_version"] != 1 or manifest["status"] != "APP_MAINTAINED":
        raise ValueError("Unrecognized dependency manifest")
    committed_lock = (ROOT / "package/lib/requirements.txt").read_text()
    validate_runtime_lock(manifest, committed_lock)
    output.mkdir()  # Never overwrite earlier evidence or releases.
    for name in ("tool-wheels", "wheelhouse", "sources", "logs"):
        (output / name).mkdir()
    for item in manifest["build_wheels"]:
        download(item, output / "tool-wheels")
    tools_lock = output / "build-requirements.txt"
    tools_lock.write_text(requirements(tuple(manifest["build_wheels"])))
    uv = os.environ.get("UV", "uv")
    run([uv, "venv", "--python", sys.executable, str(output / "toolchain")], cwd=ROOT)
    python = str(output / "toolchain/bin/python")
    install = run([uv, "pip", "install", "--python", python, "--no-index", "--find-links", str(output / "tool-wheels"),
                   "--require-hashes", "-r", str(tools_lock)], cwd=ROOT)
    (output / "logs/build-tools.txt").write_text(install)
    env = dict(os.environ, SOURCE_DATE_EPOCH=str(manifest["source_date_epoch"]),
               PYTHONHASHSEED="0", PYTHONDONTWRITEBYTECODE="1", PIP_NO_INDEX="1")
    inventory = []
    for spec in manifest["sources"]:
        source = prepare_source(spec, output)
        before = frozenset((output / "wheelhouse").glob("*.whl"))
        log = run([python, "-m", "build", "--wheel", "--no-isolation", "--outdir",
                   str(output / "wheelhouse"), str(source)], cwd=ROOT, env=env)
        (output / "logs" / (spec["name"] + ".txt")).write_text(log)
        added = frozenset((output / "wheelhouse").glob("*.whl")) - before
        if len(added) != 1:
            raise ValueError("Expected exactly one built wheel")
        inventory.append(inspect_wheel(next(iter(added)), spec["name"], spec["version"]))
    for item in manifest["runtime_wheels"]:
        path = download(item, output / "wheelhouse")
        inventory.append(inspect_wheel(path, item["name"], item["version"]))
    lock = requirements(tuple(inventory))
    validate_rebuilt_lock(committed_lock, lock)
    (output / "runtime-requirements.txt").write_text(lock)
    result = dict(manifest, input_manifest_sha256=digest(manifest_bytes),
                  source_commit=run(["git", "rev-parse", "HEAD"], cwd=ROOT).strip(),
                  recipe_sha256=digest(Path(__file__).read_bytes()),
                  source_tree_changes=run(["git", "status", "--porcelain", "--",
                      "dependencies/backports", "scripts", "Makefile", "package",
                      "globalConfig.json", "LICENSE", "LICENSES"], cwd=ROOT).splitlines(),
                  runtime_wheels=sorted(inventory, key=lambda item: normalized(item["name"])),
                  qualification="Build provenance only; exact-archive security and platform qualification required")
    write_json(output / "sbom.cdx.json", sbom(tuple(inventory)))
    stage_package(output, lock, result)
    write_json(output / "review-manifest.json", result)  # Completion marker written last.
    print(json.dumps({"output": str(output), "runtime_distributions": len(inventory), "status": "APP_MAINTAINED"}))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--output", type=Path)
    action.add_argument("--check", action="store_true", help="Validate committed runtime pins without downloading")
    args = parser.parse_args()
    if args.check:
        validate_runtime_lock(json.loads(MANIFEST.read_text()), (ROOT / "package/lib/requirements.txt").read_text())
        print("Runtime lock matches the dependency manifest")
    else:
        build(args.output.resolve())


if __name__ == "__main__":
    main()
