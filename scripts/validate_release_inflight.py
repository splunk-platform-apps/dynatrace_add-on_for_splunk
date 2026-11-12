"""Bounded in-flight lifecycle checks in the existing isolated release fixture.

Only synthetic loopback APIs and generated input/account identities are used.
No product source, archive, customer environment or existing installation changes.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import re
import secrets
import socket
import sys
import tempfile
import threading
import time
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts import validate_release_service as service

MODES = ('legacy_serial', 'parallel_single', 'bulk_ids')


def is_detail_request(path, query):
    return path.startswith('/api/v2/entities/') or (
        path == '/api/v2/entities' and query.get('entitySelector', '').startswith('entityId('))


def indexed_subset(actual, expected):
    return not (service.record_fingerprints(actual) - service.record_fingerprints(expected))


def health_rows(lines):
    rows = tuple(dict(re.findall(r'(?:^|\s)([A-Za-z_][A-Za-z0-9_]*)=([^\s]+)', line))
                 for line in lines)
    return tuple(row for row in rows if row.get('event') in (
        'dynatrace_entity_details_run_start', 'dynatrace_entity_details_run_summary'))


def process_stamp(pid):
    try:
        stat = (Path('/proc') / str(pid) / 'stat').read_text()
    except (FileNotFoundError, ProcessLookupError):
        return None
    fields = stat.rsplit(')', 1)[1].split()
    return None if fields[0] == 'Z' else (pid, int(fields[19]))


def log_lines(offset):
    if not service.LOG.exists() or service.LOG.stat().st_size < offset:
        raise service.CheckFailed('fixture_log_missing_or_rotated')
    with service.LOG.open() as handle:
        handle.seek(offset)
        value = handle.read(2 * 1024 * 1024 + 1)
    if len(value) > 2 * 1024 * 1024:
        raise service.CheckFailed('fixture_log_limit')
    return tuple(value.splitlines())


class DetailGate:
    """Test-only side effects; each case owns one bounded response gate."""

    def __init__(self):
        self.entered = threading.Event()
        self.released = threading.Event()
        self.expired = threading.Event()
        self.lock = threading.Lock()
        self.first_discovery: str | None = None
        self.old_process: tuple[int, int] | None = None
        self.replacement_observations: list[bool] = []
        self.released.set()

    def arm(self):
        self.entered.clear()
        self.expired.clear()
        self.released.clear()
        with self.lock:
            self.first_discovery = None
            self.old_process = None
            self.replacement_observations.clear()

    def discovery(self, path, query):
        if path != '/api/v2/entities' or not query.get('entitySelector', '').startswith('type('):
            return
        marker = query.get('from')
        with self.lock:
            if self.first_discovery is None:
                self.first_discovery = marker
            elif marker != self.first_discovery:
                if self.old_process is None:
                    raise service.CheckFailed('replacement_without_old_process_identity')
                self.replacement_observations.append(
                    process_stamp(self.old_process[0]) == self.old_process)

    def wait(self):
        self.entered.set()
        if not self.released.wait(25):
            self.expired.set()


def quiescent(server, offset):
    pids = tuple(int(row['pid']) for row in health_rows(log_lines(offset))
                 if row['event'].endswith('_run_start'))
    return not server.active and all(process_stamp(pid) is None for pid in pids)


def exercise_case(client, path, index, expected, server, gate, action, inspect_lines):
    offset = service.LOG.stat().st_size if service.LOG.exists() else 0
    gate.arm()
    try:
        client.request('POST', path, {'disabled': '0'})
        if not gate.entered.wait(20):
            raise service.CheckFailed('no_inflight_detail_request')
        starts = tuple(row for row in health_rows(log_lines(offset))
                       if row['event'].endswith('_run_start'))
        if len(starts) != 1:
            raise service.CheckFailed('unexpected_start_count')
        start = starts[0]
        pid = int(start['pid'])
        stamp = process_stamp(pid)
        if (stamp is None or pid == os.getpid() or b'/bin/dynatrace_api_v2.py' not in
                (Path('/proc') / str(pid) / 'cmdline').read_bytes()):
            raise service.CheckFailed('input_process_identity_not_proven')
        with gate.lock:
            gate.old_process = stamp
        if service.indexed_raws(client, index):
            raise service.CheckFailed('unexpected_indexed_detail_before_gate_release')
        began = time.monotonic()
        alive_after_disable = None
        alive_during_restart_hold = None
        if action == 'disable':
            client.request('POST', path, {'disabled': '1'})
            time.sleep(2)
            alive_after_disable = process_stamp(pid) == stamp
            gate.released.set()
            service.wait_until(lambda: process_stamp(pid) != stamp, 30, 'input_drain_timeout')
        else:
            # Keep the input enabled until restart to exercise a genuinely
            # active process, not a process that Disable already terminated.
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(service.restart, client)
                try:
                    time.sleep(5)
                    alive_during_restart_hold = process_stamp(pid) == stamp
                finally:
                    gate.released.set()
                service.wait_until(lambda: process_stamp(pid) != stamp, 30,
                                   'old_input_survived_response_release')
                future.result(timeout=140)
            # A post-restart run may already have begun. Treat it separately
            # from the interrupted run and drain it before explicit re-enable.
            client.request('POST', path, {'disabled': '1'})
        if not service.disabled(client.content(path)['disabled']):
            raise service.CheckFailed('disable_readback_failed')
        service.wait_until(lambda: quiescent(server, offset), 35, 'fixture_not_quiescent')
        elapsed = round(time.monotonic() - began, 3)
        if gate.expired.is_set():
            raise service.CheckFailed('response_gate_expired')
        lines = log_lines(offset)
        rows = health_rows(lines)
        summaries = tuple(row for row in rows if row['event'].endswith('_run_summary'))
        old_summaries = tuple(row for row in summaries
                              if row['correlation_id'] == start['correlation_id'])
        if len(old_summaries) > 1:
            raise service.CheckFailed('duplicate_old_completion')
        with gate.lock:
            replacements = tuple(gate.replacement_observations)
        if any(replacements):
            raise service.CheckFailed('replacement_started_before_old_process_exit')
        # Wait for every acknowledged write to become searchable; zero-write
        # interruptions still receive an explicit short settling window.
        written = sum(int(row.get('events_written', '0')) for row in summaries)
        time.sleep(3)
        prior = service.indexed_raws(client, index)
        end = time.monotonic() + 30
        while len(prior) < written and time.monotonic() < end:
            time.sleep(1)
            prior = service.indexed_raws(client, index)
        starts_count = sum(row['event'].endswith('_run_start') for row in rows)
        complete_count = sum(row.get('status') == 'complete' for row in summaries)
        if len(prior) < written or not indexed_subset(prior, expected * starts_count):
            raise service.CheckFailed('interruption_indexed_bytes_or_multiplicity')
        if not indexed_subset(expected * complete_count, prior):
            raise service.CheckFailed('completion_without_all_indexed_records')
        if complete_count == starts_count and service.record_fingerprints(prior) != (
                service.record_fingerprints(expected * complete_count)):
            raise service.CheckFailed('completed_run_multiplicity_mismatch')
        old_lines = tuple(line for line in lines
                          if 'correlation_id=' + start['correlation_id'] in line)
        replay_at = float(start['run_started_epoch']) + float(start['schedule_seconds']) + 121
        health, code = inspect_lines(old_lines, replay_at)
        expected_code = 0 if old_summaries else 1
        if code != expected_code or health['runs_observed'] != 1:
            raise service.CheckFailed('unfinished_run_replay_mismatch')
        calls = len(server.calls)
        time.sleep(3)
        if len(server.calls) != calls or not quiescent(server, offset):
            raise service.CheckFailed('requests_or_process_after_drain')
        resumed = service.collect_once(client, path, index, prior + expected, server)
        if not resumed['completion_status_passed'] or not resumed['exact_raw_parity']:
            raise service.CheckFailed('resume_acceptance_failed')
        return dict(action=action, passed=True, old_process_stopped=True,
                    active_two_seconds_after_disable=alive_after_disable,
                    active_five_seconds_into_restart=alive_during_restart_hold,
                    replacement_discovery_checks=len(replacements), replacement_overlap=False,
                    drain_or_restart_seconds=elapsed, prior_indexed_count=len(prior),
                    old_summary_status=old_summaries[0]['status'] if old_summaries else 'absent',
                    old_run_health_replay_code=code, health_check_clock='simulated_after_schedule_plus_grace',
                    post_action_run_starts=len(tuple(row for row in rows
                                                     if row['event'].endswith('_run_start'))) - 1,
                    resume=resumed)
    finally:
        gate.released.set()
        client.request('POST', path, {'disabled': '1'})


def exercise(client, server, cert, gate, expected, action, inspect_lines):
    suffix = secrets.token_hex(4)
    account = 'ReleaseInflight' + suffix
    account_path = service.INPUT + 'account/' + account
    created: list[str] = []
    account_created = False
    results = []
    try:
        for scheme, _, _ in service.INPUT_CASES:
            entries = client.request('GET', service.INPUT + scheme, {'count': '0'})['entry']
            if any(not service.disabled(entry['content']['disabled']) for entry in entries):
                raise service.CheckFailed('fixture_has_unowned_enabled_input')
        service.ensure_absent(client, account_path)
        client.request('POST', service.INPUT + 'account',
                       {'name': account, 'username': server.url, 'password': 'synthetic-release-only'})
        account_created = True
        for name, fields in (
                ('logging', {'loglevel': 'INFO'}), ('proxy', {'proxy_enabled': '0'}),
                ('certificates', {'user_certificate': cert.read_text()})):
            client.request('POST', service.INPUT + 'settings/' + name, fields)
        for mode in MODES:
            index = 'dynatrace_inflight_' + action + '_' + mode + '_' + suffix
            client.request('POST', '/services/data/indexes', {'name': index})
            values = dict(service.input_fields(account, service.INPUT_CASES[4]),
                          name='ReleaseInflight' + mode.replace('_', '') + suffix, index=index,
                          dynatrace_entity_mode=mode, dynatrace_entity_workers='2',
                          dynatrace_entity_batch_size='2', dynatrace_entity_page_size='2',
                          dynatrace_entity_requests_per_second='10',
                          dynatrace_entity_bulk_types='HOST', dynatrace_entity_diagnostics='false')
            service.create_disabled_input(client, service.INPUT + 'dynatrace_api_v2', values, created)
            result = dict(mode=mode, **exercise_case(client, created[-1], index, expected,
                                                    server, gate, action, inspect_lines))
            results.append(result)
            service.emit('inflight_case', **result)
        return tuple(results)
    finally:
        gate.released.set()
        errors = []
        for path in reversed(created):
            try:
                client.request('POST', path, {'disabled': '1'})
                client.request('DELETE', path)
                service.ensure_absent(client, path)
            except Exception:
                errors.append('input_cleanup_failed')
        if account_created:
            try:
                client.request('DELETE', account_path)
                service.ensure_absent(client, account_path)
            except Exception:
                errors.append('account_cleanup_failed')
        service.emit('cleanup', passed=not errors, errors=errors)
        if errors:
            raise service.CheckFailed('cleanup_failed')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--archive-sha256', required=True)
    parser.add_argument('--action', choices=('disable', 'restart'), required=True)
    args = parser.parse_args()
    try:
        interfaces = service.effective_interfaces(tuple(
            (path.name, int((path / 'flags').read_text().strip(), 16))
            for path in Path('/sys/class/net').iterdir() if (path / 'flags').is_file()))
        if not service.fixture_allowed(socket.gethostname(), Path('/.dockerenv').exists(), interfaces,
                                       service.digest(service.ARCHIVE.read_bytes()), args.archive_sha256):
            raise service.CheckFailed('isolated_fixture_guard_failed')
        if Path('/proc/net/route').read_text().strip().count('\n'):
            raise service.CheckFailed('fixture_has_external_routes')
        sys.dont_write_bytecode = True
        sys.path[:0] = [str(service.APP / 'lib'), str(service.APP / 'bin'), str(service.REPO)]
        from dynatrace_entity_run_health import inspect_lines
        from tests.entity_details_http_fixture import LocalServer, Reply
        from tests.entity_details_synthetic import body_for, entity
        from tests.backport_proxy_fixture import certificate
        client, gate = service.Client(), DetailGate()
        info = client.content('/services/server/info')
        service.emit('preflight', archive_sha256=args.archive_sha256,
                     archive_files=service.verify_installed_archive(),
                     splunk_version=info['version'], action=args.action)
        expected = tuple(json.dumps(entity('HOST', number, 256), sort_keys=True) for number in range(3))

        def respond(seen):
            if seen.number >= 200 or seen.authorization != 'Api-Token synthetic-release-only':
                return Reply(status=503, body=b'{}')
            parsed = urlsplit(seen.path)
            query = {key: values[0] for key, values in parse_qs(parsed.query).items()}
            gate.discovery(parsed.path, query)
            if is_detail_request(parsed.path, query):
                gate.wait()
            return Reply(body=json.dumps(body_for(parsed.path, query, {'HOST': 3}, size=256)).encode())

        with tempfile.TemporaryDirectory(prefix='release-inflight-') as directory:
            pair = certificate(Path(directory), 'release-inflight')
            with LocalServer(respond, pair.cert, pair.key) as server:
                results = exercise(client, server, pair.cert, gate, expected, args.action, inspect_lines)
                service.emit('acceptance', passed=len(results) == 3, cases=results,
                             synthetic_requests=len(server.calls),
                             archive_files_after=service.verify_installed_archive())
        return 0
    except Exception as exc:
        service.emit('acceptance', passed=False,
                     error=str(exc) if isinstance(exc, service.CheckFailed) else type(exc).__name__)
        return 1


if __name__ == '__main__':
    sys.exit(main())
