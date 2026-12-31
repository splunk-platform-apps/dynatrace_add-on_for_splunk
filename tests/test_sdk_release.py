"""Verify the SDK source and license policy for the release candidate."""

import json
from pathlib import Path


def test_sdk_uses_unmodified_release_code_and_retains_license():
    root = Path(__file__).resolve().parents[1]
    manifest = json.loads((root / "dependencies/backports/manifest.json").read_text())
    sdk = next(item for item in manifest["sources"] if item["name"] == "splunk-sdk")
    assert sdk["version"] == sdk["upstream_version"]
    assert not sdk["edits"] and not sdk["patches"]
    assert [item["filename"] for item in sdk["supplements"]] == ["LICENSE"]
