"""Start one explicitly approved, network-isolated local Splunk release fixture."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import subprocess

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--image", required=True)
    parser.add_argument("--name", required=True)
    parser.add_argument("--accept-current-general-terms", action="store_true",
                        help="Use only after explicit user acceptance for this local fixture")
    args = parser.parse_args()
    if not args.accept_current_general_terms:
        parser.error("Explicit user approval of the current Splunk General Terms is required")
    archive, output = args.archive.resolve(strict=True), args.output.resolve()
    if not re.fullmatch(r"splunk/splunk@sha256:[0-9a-f]{64}", args.image):
        raise ValueError("An exact official Splunk image digest is required")
    if not re.fullmatch(r"dynatrace-release-[a-z0-9-]+", args.name):
        raise ValueError("A dedicated fixture container name is required")
    if not output.is_relative_to(ROOT / ".build"):
        raise ValueError("Evidence must use a fresh .build child")
    output.mkdir(mode=0o700)
    # Synthetic credential stays in Docker's isolated environment, not argv,
    # source control, logs or the host credential store. No port is published.
    environment = dict(os.environ, SPLUNK_PASSWORD="Fixture-" + secrets.token_urlsafe(30))
    command = [
        "docker", "run", "-d", "--platform", "linux/amd64", "--name", args.name,
        "--hostname", args.name, "--label", "com.codex.purpose=dynatrace-release-qualification",
        "--network", "none", "--memory", "4g", "--cpus", "2", "--pids-limit", "1024",
        "--env", "SPLUNK_START_ARGS=--accept-license", "--env", "SPLUNK_PASSWORD",
        "--env", "SPLUNK_GENERAL_TERMS=--accept-sgt-current-at-splunk-com",
        "--env", "SPLUNK_APPS_URL=/review-app.tar.gz",
        "--mount", "type=bind,source={},target=/review-app.tar.gz,readonly".format(archive),
        "--mount", "type=bind,source={},target=/review-repo,readonly".format(ROOT),
        args.image,
    ]
    result = subprocess.run(command, env=environment, capture_output=True, text=True, timeout=45)
    if result.returncode:
        raise RuntimeError(result.stderr.replace(environment["SPLUNK_PASSWORD"], "[redacted]"))
    summary = {"container": args.name, "container_id": result.stdout.strip(),
               "image": args.image, "archive": str(archive),
               "archive_sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
               "network": "none", "published_ports": [], "memory_bytes": 4294967296,
               "cpus": 2, "status": "started_not_yet_qualified"}
    (output / "fixture.json").write_text(json.dumps(summary, indent=2) + "\n")
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
