"""Pure safeguards for the local-only release acceptance runner."""
import unittest
from pathlib import Path
from unittest.mock import Mock

from scripts.validate_release_service import acceptance_passes, disabled, effective_interfaces, fixture_allowed, indexed_raws, input_fields, INPUT_CASES, installed_bytes, record_fingerprints, runtime_override_plan


class ReleaseServiceTests(unittest.TestCase):
    def test_search_time_bounds_are_explicit_without_ignoring_messages(self):
        client = Mock()
        client.request.return_value = ()
        self.assertEqual((), indexed_raws(client, 'synthetic'))
        fields = client.request.call_args.args[2]
        self.assertEqual(('0', '+10y'), (fields['earliest_time'], fields['latest_time']))
        self.assertNotIn('earliest=', fields['search'])
        client.request.return_value = ({'messages': [{'type': 'INFO', 'text': 'unexpected'}]},)
        with self.assertRaisesRegex(Exception, 'search_messages_require_review'):
            indexed_raws(client, 'synthetic')

    def test_only_exact_isolated_fixture(self):
        fingerprint = 'a' * 64
        args = ('dynatrace-release-10011-test', True, ('lo',), fingerprint, fingerprint)
        self.assertTrue(fixture_allowed(*args))
        for position, value in ((0, 'customer-host'), (1, False), (2, ('lo', 'eth0')),
                                (3, 'b' * 64), (4, 'invalid')):
            changed = list(args)
            changed[position] = value
            self.assertFalse(fixture_allowed(*changed))

    def test_all_crud_inputs_start_disabled(self):
        self.assertEqual(len(INPUT_CASES), 6)
        for case in INPUT_CASES:
            values = input_fields('Synthetic', case)
            self.assertTrue(disabled(values['disabled']))
            self.assertEqual(values['dynatrace_account'], 'Synthetic')

    def test_byte_and_occurrence_parity(self):
        self.assertEqual(record_fingerprints(('a', 'b')), record_fingerprints(('b', 'a')))
        self.assertNotEqual(record_fingerprints(('a', 'a')), record_fingerprints(('a',)))
        self.assertNotEqual(record_fingerprints(('abc',)), record_fingerprints(('ab',)))
        self.assertEqual(next(iter(record_fingerprints(('é',))))[0], 2)

    def test_disabled_readback(self):
        for value in (True, 1, '1', 'true', 'True'):
            self.assertTrue(disabled(value))
        for disabled_value in (False, 0, '0', 'false', None):
            self.assertFalse(disabled(disabled_value))

    def test_kernel_tunnels_must_be_down(self):
        self.assertEqual(effective_interfaces((('lo', 9), ('gre0', 0x80))), ('lo',))
        self.assertEqual(effective_interfaces((('lo', 9), ('gre0', 0x81))), ('lo', 'gre0'))
        self.assertEqual(effective_interfaces((('lo', 9), ('eth0', 0))), ('lo', 'eth0'))

    def test_only_exact_installer_checksum_allowed(self):
        original = b'[install]\nstate = enabled\n'
        installed = original + b'install_source_checksum = abc\n'
        self.assertEqual(installed_bytes(Path('default/app.conf'), installed, 'abc'), original)
        self.assertEqual(installed_bytes(Path('default/app.conf'), installed, 'bad'), installed)
        self.assertEqual(installed_bytes(Path('other.conf'), installed, 'abc'), installed)

    def test_diagnostic_continuation_cannot_turn_failures_into_pass(self):
        good = {'completion_status_passed': True, 'exact_raw_parity': True}
        self.assertTrue(acceptance_passes([good] * 6))
        self.assertFalse(acceptance_passes([]))
        self.assertFalse(acceptance_passes([good] * 3))
        for key in good:
            self.assertFalse(acceptance_passes([good] * 5 + [dict(good, **{key: False})]))

    def test_runtime_plan_is_exact_and_fixture_local(self):
        plan = runtime_override_plan('3.13')
        self.assertIsInstance(plan, tuple)
        self.assertEqual(15, len(set(plan)))
        self.assertEqual(tuple(case[0] for case in INPUT_CASES),
                         tuple(section for conf, section, _ in plan if conf == 'inputs'))
        handlers = tuple(section for conf, section, _ in plan if conf == 'restmap')
        self.assertEqual(9, len(handlers))
        self.assertTrue(all(section.startswith('admin_external:') for section in handlers))
        self.assertTrue(all(value == '3.13' for _, _, value in plan))
        self.assertTrue(all(conf in ('inputs', 'restmap') for conf, _, _ in plan))

    def test_runtime_plan_rejects_fallback_and_unreviewed_versions(self):
        for version in ('3.9,3.13', 'latest', '3.9', '3.14', '', None):
            with self.subTest(version=version), self.assertRaises(ValueError):
                runtime_override_plan(version)


if __name__ == '__main__':
    unittest.main()
