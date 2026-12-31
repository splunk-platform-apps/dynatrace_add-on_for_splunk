"""Authenticate pinned distro patch archives without using a personal GPG home."""

import argparse
import hashlib
import json
from pathlib import Path
import re
import subprocess
from urllib.parse import urlsplit
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[1]
HOSTS = frozenset(
    ("launchpad.net", "launchpadlibrarian.net", "api.launchpad.net", "keyserver.ubuntu.com")
)


def checked_bytes(value, expected):
    if hashlib.sha256(value).hexdigest() != expected:
        raise ValueError("Source digest mismatch")
    return value


def verify_status(status, fingerprint):
    rows = tuple(line.split()[1:] for line in status.splitlines() if line.startswith("[GNUPG:] "))
    bad = {
        "BADSIG",
        "ERRSIG",
        "EXPSIG",
        "EXPKEYSIG",
        "REVKEYSIG",
        "NO_PUBKEY",
        "KEYEXPIRED",
        "SIGEXPIRED",
    }
    if any(row[0] in bad for row in rows if row):
        raise ValueError("Rejected signature status")
    valid = tuple(row for row in rows if row and row[0] == "VALIDSIG")
    if len(valid) != 1 or len(valid[0]) < 10:
        raise ValueError("Expected exactly one complete valid signature")
    row = valid[0]
    # VALIDSIG fields include signer, date, epoch, expiry, version, reserved,
    # public-key/hash algorithm and signature class; optional last primary key.
    if fingerprint not in (row[1], row[10] if len(row) > 10 else row[1]):
        raise ValueError("Unexpected signature fingerprint")
    if row[8] not in ("8", "9", "10", "11"):
        raise ValueError("Weak signature hash")
    return {
        "signing_fingerprint": row[1],
        "primary_fingerprint": row[10] if len(row) > 10 else row[1],
        "created": row[2],
        "hash_algorithm": row[8],
    }


def signed_patch_checksum(text, filename):
    # Only parse the authenticated cleartext, never signature armor or a
    # look-alike checksum in another section.
    lines = text.splitlines()
    if lines.count("Checksums-Sha256:") != 1:
        raise ValueError("Expected one SHA-256 section")
    rows = []
    for line in lines[lines.index("Checksums-Sha256:") + 1 :]:
        if not line.startswith(" "):
            break
        match = re.fullmatch(r" ([0-9a-f]{64}) ([0-9]+) ([^/\\\s]+)", line)
        if not match:
            raise ValueError("Malformed signed checksum")
        rows.append(match.groups())
    selected = tuple(row for row in rows if row[2] == filename)
    if len(selected) != 1:
        raise ValueError("Expected one signed patch checksum")
    return selected[0][0], int(selected[0][1])


def verify_publication(publication, spec, signer):
    expected = {
        "source_package_name": spec["name"],
        "source_package_version": spec["version"],
        "package_signer_link": signer,
        "archive_link": "https://api.launchpad.net/1.0/ubuntu/+archive/primary",
    }
    if any(publication.get(key) != value for key, value in expected.items()):
        raise ValueError("Source publication identity mismatch")
    if publication.get("status") not in ("Published", "Superseded"):
        raise ValueError("Source publication is not a retained archive release")


def public_bytes(url):
    parsed = urlsplit(url)
    if (
        parsed.scheme != "https"
        or parsed.hostname not in HOSTS
        or parsed.username
        or parsed.password
    ):
        raise ValueError("Unexpected public source URL")
    with urlopen(url, timeout=40) as response:
        final = urlsplit(response.url)
        if final.scheme != "https" or final.hostname not in HOSTS:
            raise ValueError("Unexpected public source redirect")
        value = response.read(2_000_001)
    if len(value) > 2_000_000:
        raise ValueError("Public evidence exceeds limit")
    return value


def command(args):
    result = subprocess.run(args, capture_output=True, text=True, timeout=30)
    if result.returncode:
        raise RuntimeError("Public signature command failed: " + result.stderr)
    return result


def verify(review_dir, output, gpg, gpgv):
    manifest = json.loads((ROOT / "dependencies/backports/source-signatures.json").read_text())
    if not output.is_relative_to(ROOT / ".build"):
        raise ValueError("Use a fresh child of this worktree's .build")
    output.mkdir(mode=0o700)
    key_home = output / "public-key-home"
    key_home.mkdir(mode=0o700)
    registered = public_bytes(manifest["signer"] + "/gpg_keys")
    keys = json.loads(registered)["entries"]
    if not any(key["fingerprint"] == manifest["fingerprint"] for key in keys):
        raise ValueError("Signing fingerprint is not registered to the archive uploader")
    (output / "registered-keys.json").write_bytes(registered)
    key = output / "public-key.asc"
    key.write_bytes(checked_bytes(public_bytes(manifest["key_url"]), manifest["key_sha256"]))
    keyring = output / "public-key.gpg"
    command(
        [
            gpg,
            "--no-options",
            "--homedir",
            str(key_home),
            "--batch",
            "--no-tty",
            "--output",
            str(keyring),
            "--dearmor",
            str(key),
        ]
    )
    results = []
    for spec in manifest["sources"]:
        publication = public_bytes(spec["publication"])
        verify_publication(json.loads(publication), spec, manifest["signer"])
        (output / (spec["name"] + "-publication.json")).write_bytes(publication)
        dsc = output / (spec["name"] + ".dsc")
        dsc.write_bytes(checked_bytes(public_bytes(spec["dsc_url"]), spec["dsc_sha256"]))
        cleartext = output / (spec["name"] + "-authenticated.txt")
        result = command(
            [
                gpgv,
                "--homedir",
                str(key_home),
                "--keyring",
                str(keyring),
                "--status-fd",
                "1",
                "--output",
                str(cleartext),
                str(dsc),
            ]
        )
        (output / (spec["name"] + "-gpgv.log")).write_text(result.stdout + result.stderr)
        status = verify_status(result.stdout, manifest["fingerprint"])
        expected = (spec["patch_sha256"], spec["patch_bytes"])
        if signed_patch_checksum(cleartext.read_text(), spec["patch_filename"]) != expected:
            raise ValueError("Signed patch identity differs from reviewed recipe")
        matches = tuple((review_dir / "sources").glob("*/" + spec["patch_filename"]))
        if len(matches) != 1:
            raise ValueError("Missing or ambiguous retained patch archive")
        archive = checked_bytes(matches[0].read_bytes(), spec["patch_sha256"])
        if len(archive) != spec["patch_bytes"]:
            raise ValueError("Retained patch size mismatch")
        results.append(
            dict(
                status,
                source=spec["name"],
                version=spec["version"],
                patch_sha256=spec["patch_sha256"],
            )
        )
    summary = {
        "result": "verified",
        "trust_anchor": manifest["trust_anchor"],
        "scope": "Canonical patch archives only; not release/license approval",
        "sources": results,
    }
    (output / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("review_dir", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--gpg", default="gpg")
    parser.add_argument("--gpgv", default="gpgv")
    args = parser.parse_args()
    print(
        json.dumps(
            verify(
                args.review_dir.resolve(strict=True), args.output.resolve(), args.gpg, args.gpgv
            ),
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
