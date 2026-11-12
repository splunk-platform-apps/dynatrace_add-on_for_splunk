"""Pure classification/parity tests for the local-only in-flight runner."""
import configparser
from pathlib import Path
import unittest
from unittest.mock import patch

from scripts.validate_release_inflight import DetailGate, health_rows, indexed_subset, is_detail_request


class InflightFixtureTests(unittest.TestCase):
    def test_replacement_discovery_records_live_old_process_as_overlap(self):
        gate = DetailGate()
        gate.arm()
        gate.discovery('/api/v2/entities', {'entitySelector': 'type("HOST")', 'from': '100'})
        gate.old_process = (42, 1000)
        with patch('scripts.validate_release_inflight.process_stamp', return_value=None):
            gate.discovery('/api/v2/entities', {'entitySelector': 'type("HOST")', 'from': '200'})
        with patch('scripts.validate_release_inflight.process_stamp', return_value=(42, 1000)):
            gate.discovery('/api/v2/entities', {'entitySelector': 'type("HOST")', 'from': '300'})
        self.assertEqual((False, True), tuple(gate.replacement_observations))
        gate.arm()
        self.assertEqual([], gate.replacement_observations)
        self.assertIsNone(gate.old_process)

    def test_only_single_and_first_bulk_detail_are_gated(self):
        self.assertTrue(is_detail_request('/api/v2/entities/HOST-1', {}))
        self.assertTrue(is_detail_request('/api/v2/entities', {'entitySelector': 'entityId("HOST-1")'}))
        for path, query in (
                ('/api/v2/entityTypes/HOST', {}),
                ('/api/v2/entities', {'entitySelector': 'type("HOST")'}),
                ('/api/v2/entities', {'nextPageKey': 'synthetic'})):
            self.assertFalse(is_detail_request(path, query))

    def test_partial_rows_keep_exact_bytes_and_multiplicity(self):
        for rows in ((), ('a',), ('b', 'a')):
            self.assertTrue(indexed_subset(rows, ('a', 'b')))
        for rows in (('a', 'a'), ('unexpected',), ('ab',)):
            self.assertFalse(indexed_subset(rows, ('a', 'b')))
        self.assertFalse(indexed_subset(('é',), ('e',)))

    def test_health_rows_do_not_mix_unrelated_events(self):
        lines = ('pid=4 event=dynatrace_entity_details_run_start correlation_id=first',
                 'pid=5 event=dynatrace_entity_details_run_summary correlation_id=second status=complete',
                 'pid=6 event=dynatrace_entity_details_type_summary status=complete', 'unrelated')
        rows = health_rows(lines)
        self.assertEqual(('first', 'second'), tuple(row['correlation_id'] for row in rows))
        self.assertEqual(('4', '5'), tuple(row['pid'] for row in rows))

    def test_source_guide_matches_the_approved_parsing_change(self):
        package = Path(__file__).resolve().parents[1] / 'package'
        props = configparser.ConfigParser()
        props.read(package / 'default/props.conf')
        guide = (package / 'README.entity-details.md').read_text()
        self.assertEqual('0', props['dynatrace:entity_details']['truncate'])
        self.assertIn('`TRUNCATE = 0` only for `dynatrace:entity_details`', guide)
        self.assertNotIn('does not change Splunk truncation/parsing rules', guide)
        self.assertIn('does not repair already-truncated events', guide)


if __name__ == '__main__':
    unittest.main()
