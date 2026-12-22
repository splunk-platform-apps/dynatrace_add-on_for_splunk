"""Public source-snapshot metadata and invented benchmark defaults."""

import configparser
import json
import unittest
from pathlib import Path

from tests.benchmarks.entity_details_performance import (
    DEFAULT_DEPLOYMENT_FIXTURE,
    DEFAULT_FIXTURE,
    VERSION_SPECS,
    read_customer_input,
    read_deployment_profiles,
)


class PublicReleaseMetadataTests(unittest.TestCase):
    def test_input_is_explicitly_synthetic(self):
        values = read_customer_input(DEFAULT_FIXTURE)
        self.assertEqual(values.stanza, "dynatrace_api_v2://Synthetic_Entity_Details")
        self.assertEqual(len(values.selectors), 13)
        self.assertIn("BENCHMARK_PLACEHOLDER", DEFAULT_FIXTURE.read_text())

    def test_deployment_examples_are_invented_and_self_consistent(self):
        profiles = read_deployment_profiles(DEFAULT_DEPLOYMENT_FIXTURE)
        self.assertEqual(
            tuple(row.entities_per_run for row in profiles), (10000, 30000)
        )
        self.assertIn("Invented", DEFAULT_DEPLOYMENT_FIXTURE.read_text())

    def test_default_references_are_public_tags(self):
        self.assertEqual(tuple(row.ref for row in VERSION_SPECS), ("v2.1.6", "v2.1.8"))

    def test_source_version_metadata_agrees(self):
        root = Path(__file__).resolve().parents[1]
        manifest = json.loads((root / "package/app.manifest").read_text())
        config = json.loads((root / "globalConfig.json").read_text())
        app = configparser.ConfigParser(interpolation=None)
        app.read(root / "package/default/app.conf")
        version = "2.1.10"
        self.assertEqual(manifest["info"]["id"]["version"], version)
        self.assertEqual(config["meta"]["version"], version)
        self.assertEqual(app["launcher"]["version"], version)
        self.assertEqual(app["package"]["id"], "Splunk_TA_Dynatrace")
        releases = (root / "CHANGELOG.md").read_text().splitlines()
        latest = next(line for line in releases if line.startswith("## [2."))
        self.assertTrue(latest.startswith(f"## [{version}] - "))


if __name__ == "__main__":
    unittest.main()
