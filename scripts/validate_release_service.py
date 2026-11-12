"""Bounded REST/indexing acceptance, only inside a network-isolated release fixture.

Uses the container's synthetic SPLUNK_PASSWORD without printing it. The mounted
archive is checked before and after testing. No real tenant or host Splunk is used.
"""
from __future__ import annotations

import argparse
import base64
from collections import Counter
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import secrets
import socket
import ssl
import subprocess
import sys
import tarfile
import tempfile
import time
from urllib.parse import parse_qs, urlencode, urlsplit

APP = Path('/opt/splunk/etc/apps/Splunk_TA_Dynatrace')
REPO = Path('/review-repo')
ARCHIVE = Path('/review-app.tar.gz')
PREFIX = '/servicesNS/nobody/Splunk_TA_Dynatrace/'
INPUT = PREFIX + 'Splunk_TA_Dynatrace_'
LOG = Path('/opt/splunk/var/log/splunk/splunk_ta_dynatrace_dynatrace_api_v2.log')
MAX_BODY = 16 * 1024 * 1024
PAYLOAD_SIZE = 940000
KERNEL_TUNNELS = frozenset(('erspan0', 'ip6tnl0', 'ip_vti0', 'sit0', 'ip6_vti0',
                            'ip6gre0', 'gre0', 'tunl0', 'gretap0'))
INPUT_CASES = (
    ('dynatrace_entity', '300', (('entity_endpoints', 'infrastructure/hosts'),)),
    ('dynatrace_problem', 'hour', ()),
    ('dynatrace_timeseries_single_metric', '5mins',
     (('dynatrace_metric', 'fixture'), ('aggregation_type', 'AVG'))),
    ('dynatrace_timeseries_metrics', '5mins', ()),
    ('dynatrace_api_v2', '15', (('dynatrace_apiv2_endpoint', 'ENTITIES,ENTITY'),
                              ('dynatrace_entity_selectors_v2_textarea', 'HOST'))),
    ('dynatrace_timeseries_metrics_v2', '5',
     (('dynatrace_metric_selectors_v2_textarea', 'fixture'),)),
)


def fixture_allowed(hostname, docker, interfaces, actual_hash, expected_hash):
    return bool(re.fullmatch(r'dynatrace-release-[a-z0-9-]+', hostname)
                and docker and frozenset(interfaces) == frozenset(('lo',))
                and re.fullmatch(r'[0-9a-f]{64}', expected_hash)
                and actual_hash == expected_hash)


def effective_interfaces(flags):
    """Ignore only the kernel's known, administratively DOWN tunnel devices."""
    return tuple(name for name, flag in flags
                 if name not in KERNEL_TUNNELS or flag & 1)


def digest(value):
    return hashlib.sha256(value).hexdigest()


def record_fingerprints(raws):
    """Exact UTF-8 byte equality and multiplicity, not merely unique entity IDs."""
    return Counter((len(raw.encode('utf-8')), digest(raw.encode('utf-8'))) for raw in raws)


def installed_bytes(relative, data, archive_sha1):
    """Splunk adds only its exact install checksum to default/app.conf."""
    if relative == Path('default/app.conf'):
        line = ('install_source_checksum = ' + archive_sha1 + '\n').encode()
        if data.count(line) == 1:
            return data.replace(line, b'', 1)
    return data


def disabled(value):
    return str(value).lower() in ('1', 'true')


def acceptance_passes(results):
    return len(results) == 6 and all(
        row['completion_status_passed'] and row['exact_raw_parity'] for row in results)


def runtime_override_plan(version):
    """Fixture-local declarations only; never rewrite the immutable app archive."""
    if version != '3.13':
        raise ValueError('Unsupported fixture runtime')
    schemes = tuple(case[0] for case in INPUT_CASES)
    handlers = ('Splunk_TA_Dynatrace_account', 'Splunk_TA_Dynatrace_settings') + tuple(
        'Splunk_TA_Dynatrace_' + scheme for scheme in schemes) + ('DynatraceEntities',)
    return tuple(('inputs', scheme, version) for scheme in schemes) + tuple(
        ('restmap', 'admin_external:' + handler, version) for handler in handlers)


def emit(phase, **values):
    print(json.dumps(dict(phase=phase, **values), sort_keys=True), flush=True)


class CheckFailed(Exception):
    """Only explicit, payload-free diagnostic codes cross the output boundary."""


class Client:
    def __init__(self):
        self.authorization = 'Basic ' + base64.b64encode(
            ('admin:' + os.environ['SPLUNK_PASSWORD']).encode()).decode()
        self.context = ssl.create_default_context(cafile='/opt/splunk/etc/auth/cacert.pem')
        # The isolated fixture's generated Splunkd certificate is not named
        # 127.0.0.1. Validate its local CA, with hostname checking disabled ONLY
        # for this hard-coded loopback control plane after the fixture guard.
        self.context.check_hostname = False

    def request(self, method, path, fields=None, allowed=(200, 201), stream=False):
        if not path.startswith('/services') or '?' in path or '#' in path:
            raise CheckFailed('invalid_control_path')
        data = urlencode(dict(fields or {}, output_mode='json'))
        target = path + ('?' + data if method == 'GET' else '')
        connection = http.client.HTTPSConnection('127.0.0.1', 8089, timeout=20,
                                                  context=self.context)
        try:
            connection.request(method, target, body=data if method != 'GET' else None,
                               headers={'Authorization': self.authorization,
                                        'Content-Type': 'application/x-www-form-urlencoded'})
            response = connection.getresponse()
            body = response.read(MAX_BODY + 1)
            if len(body) > MAX_BODY:
                raise CheckFailed('control_response_limit')
            if response.status not in allowed:
                raise CheckFailed('rest_{}_{}_{}'.format(method, path, response.status))
            if response.status == 404:
                return None
            return tuple(json.loads(line) for line in body.splitlines()) if stream else json.loads(body)
        finally:
            connection.close()

    def content(self, path):
        return self.request('GET', path)['entry'][0]['content']


def ensure_absent(client, path):
    # Splunk's persistent admin wrapper reports a missing object's underlying
    # 404 as HTTP 500. Prove absence by listing, never by accepting arbitrary 500s.
    collection, name = path.rsplit('/', 1)
    entries = client.request('GET', collection, {'count': '0'})['entry']
    if any(entry['name'] == name for entry in entries):
        raise CheckFailed('unexpected_existing_fixture')


def verify_installed_archive():
    checked = 0
    archive_sha1 = hashlib.sha1(ARCHIVE.read_bytes()).hexdigest()
    with tarfile.open(ARCHIVE, 'r:gz') as archive:
        for member in archive:
            if not member.isfile():
                continue
            path = Path(member.name)
            if path.parts[0] != APP.name or '..' in path.parts or path.is_absolute():
                raise CheckFailed('unsafe_archive_member')
            relative = Path(*path.parts[1:])
            installed = APP / relative
            source = archive.extractfile(member)
            if not source or digest(source.read()) != digest(installed_bytes(
                    relative, installed.read_bytes(), archive_sha1)):
                raise CheckFailed('installed_archive_content_mismatch')
            checked += 1
    if checked < 100:
        raise CheckFailed('unexpected_archive_file_count')
    return checked


def wait_until(predicate, timeout, code):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        value = predicate()
        if value:
            return value
        time.sleep(1)
    raise CheckFailed(code)


def summary_since(offset):
    if not LOG.exists():
        return None
    with LOG.open() as handle:
        handle.seek(offset)
        lines = handle.read(2 * 1024 * 1024).splitlines()
    rows = [dict(re.findall(r'(?:^|\s)([A-Za-z_][A-Za-z0-9_]*)=([^\s]+)', line))
            for line in lines if 'event=dynatrace_entity_details_run_summary ' in line]
    if len(rows) > 1:
        raise CheckFailed('unexpected_multiple_run_summaries')
    return rows[0] if rows else None


def input_fields(account, case):
    _, interval, extras = case
    return dict(interval='900', index='main', disabled='1', dynatrace_account=account,
                dynatrace_collection_interval=interval, **dict(extras))


def create_disabled_input(client, collection, values, created):
    # The native modular-input create API does not accept `disabled`; edit uses
    # enable/disable actions. In this disposable fixture only, inherit disabled=1
    # from the input scheme so creation cannot race an unwanted scheduled poll.
    scheme = collection.removeprefix(INPUT)
    defaults = PREFIX + 'configs/conf-inputs/' + scheme
    client.request('POST', defaults, {'disabled': '1'})
    if not disabled(client.content(defaults)['disabled']):
        raise CheckFailed('disabled_scheme_readback_failed')
    path = collection + '/' + values['name']
    ensure_absent(client, path)
    client.request('POST', collection, {k: v for k, v in values.items() if k != 'disabled'})
    created.append(path)
    if not disabled(client.content(path)['disabled']):
        client.request('POST', path, {'disabled': '1'})
        raise CheckFailed('created_input_not_disabled')


def crud_inputs(client, account, suffix, created):
    for number, case in enumerate(INPUT_CASES):
        name = 'ReleaseCrud' + str(number) + suffix
        collection = INPUT + case[0]
        path = collection + '/' + name
        create_disabled_input(client, collection, dict(input_fields(account, case), name=name), created)
        if not disabled(client.content(path)['disabled']):
            raise CheckFailed('crud_input_not_disabled')
        client.request('POST', path, {'interval': '300'})
        if str(client.content(path)['interval']) != '300':
            raise CheckFailed('crud_update_not_persisted')
        client.request('DELETE', path)
        ensure_absent(client, path)
        created.remove(path)
        emit('input_crud', scheme=case[0], passed=True)


def indexed_raws(client, index):
    search = 'search index={} sourcetype="dynatrace:entity_details" | fields _raw'.format(index)
    rows = client.request('POST', '/services/search/jobs/export',
                          {'search': search, 'earliest_time': '0', 'latest_time': '+10y',
                           'count': '20'}, stream=True)
    if any(row.get('messages') for row in rows):
        raise CheckFailed('search_messages_require_review')
    return tuple(row['result']['_raw'] for row in rows if 'result' in row)


def collect_once(client, path, index, expected, server):
    offset = LOG.stat().st_size if LOG.exists() else 0
    before = len(server.calls)
    client.request('POST', path, {'disabled': '0'})
    try:
        summary = wait_until(lambda: summary_since(offset), 100, 'run_summary_timeout')
    finally:
        client.request('POST', path, {'disabled': '1'})
    if not disabled(client.content(path)['disabled']):
        raise CheckFailed('disable_readback_failed')
    if (summary.get('events_written') != '3' or summary.get('listed_entities') != '3'
            or any(int(summary.get(key, '0')) for key in (
                'detail_failures', 'processing_failures', 'terminal_failures', 'unwritten_occurrences'))):
        raise CheckFailed('collection_incomplete')
    raws = wait_until(lambda: indexed_raws(client, index), 45, 'indexed_events_timeout')
    # Search visibility can lag the final write. Await the expected occurrence
    # count, but never accept a smaller sample or deduplicate an extra run.
    end = time.monotonic() + 30
    while len(raws) < len(expected) and time.monotonic() < end:
        time.sleep(2)
        raws = indexed_raws(client, index)
    exact = record_fingerprints(raws) == record_fingerprints(expected)
    if not exact:
        emit('indexing_mismatch', expected_count=len(expected), indexed_count=len(raws),
             expected_lengths=sorted(len(r.encode()) for r in expected),
             indexed_lengths=sorted(len(r.encode()) for r in raws),
             exact_prefix_multiset=record_fingerprints(raws) == record_fingerprints(
                 tuple(r[:10000] for r in expected)))
    calls = len(server.calls)
    time.sleep(3)
    if calls != len(server.calls) or server.active:
        raise CheckFailed('requests_after_disable')
    return dict(indexed_count=len(raws), exact_raw_parity=exact,
                max_event_bytes=max((len(r.encode()) for r in raws), default=0),
                requests=calls - before, run_status=summary['status'],
                completion_status_passed=summary['status'] == 'complete',
                disable_readback=True, quiet_after_disable_seconds=3)


def restart(client):
    # No credentials in argv or process output. This runs ONLY after the Docker,
    # hostname, network and archive guards, against the fixture's own service.
    result = subprocess.run(['/opt/splunk/bin/splunk', 'restart'],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=90)
    if result.returncode:
        raise CheckFailed('fixture_restart_failed')
    def ready():
        try:
            return bool(client.request('GET', '/services/server/info')['entry'])
        except (OSError, http.client.HTTPException):
            return False
    wait_until(ready, 45, 'fixture_restart_timeout')


def select_service_python(client, version):
    # Called only after the Docker, network and archive guards. Requiring a
    # single version avoids an ambiguous fallback during this service test.
    plan = runtime_override_plan(version)
    if not Path('/opt/splunk/bin/python' + version).is_file():
        raise CheckFailed('fixture_runtime_unavailable')
    for conf, section, value in plan:
        client.request('POST', PREFIX + 'configs/conf-' + conf + '/' + section,
                       {'python.required': value})
    restart(client)
    for conf, section, value in plan:
        actual = client.content(PREFIX + 'configs/conf-' + conf + '/' + section)
        if actual.get('python.required') != value:
            raise CheckFailed('fixture_runtime_readback_failed')
    emit('service_runtime_selection', python_required=version,
         input_schemes=6, rest_handlers=9, post_restart_readback=True,
         scope='disposable_fixture_local_overrides_only')


def exercise(client, suffix, server, cert, expected):
    account = 'ReleaseAccount' + suffix
    account_path = INPUT + 'account/' + account
    created: list[str] = []
    account_created = False
    results = []
    runs = []
    try:
        for scheme, _, _ in INPUT_CASES:
            entries = client.request('GET', INPUT + scheme, {'count': '0'})['entry']
            if any(not disabled(entry['content']['disabled']) for entry in entries):
                raise CheckFailed('fixture_has_unowned_enabled_input')
        ensure_absent(client, account_path)
        client.request('POST', INPUT + 'account', {'name': account, 'username': server.url,
                                                  'password': 'synthetic-release-only'})
        account_created = True
        if client.content(account_path)['username'] != server.url:
            raise CheckFailed('account_readback_failed')
        client.request('POST', account_path, {'username': server.url + '/'})
        if client.content(account_path)['username'] != server.url + '/':
            raise CheckFailed('account_update_failed')
        client.request('POST', account_path, {'username': server.url})
        settings = INPUT + 'settings/'
        client.request('POST', settings + 'logging', {'loglevel': 'INFO'})
        client.request('POST', settings + 'proxy', {'proxy_enabled': '0'})
        client.request('POST', settings + 'certificates', {'user_certificate': cert.read_text()})
        if (client.content(settings + 'logging')['loglevel'] != 'INFO'
                or disabled(client.content(settings + 'proxy')['proxy_enabled'])
                or client.content(settings + 'certificates')['user_certificate'].strip() != cert.read_text().strip()):
            raise CheckFailed('settings_readback_failed')
        types = client.request('GET', PREFIX + 'Splunk_TA_Dynatrace/DynatraceEntities',
                               {'dynatrace_account': account})
        if [e['name'] for e in types['entry']] != ['HOST']:
            raise CheckFailed('entity_type_handler_failed')
        emit('account_settings_entity_types', passed=True)
        crud_inputs(client, account, suffix, created)
        for mode in ('legacy_serial', 'parallel_single', 'bulk_ids'):
            index = 'dynatrace_release_' + mode + '_' + suffix
            client.request('POST', '/services/data/indexes', {'name': index})
            name = 'ReleaseCollect' + mode.replace('_', '') + suffix
            path = INPUT + 'dynatrace_api_v2/' + name
            values = dict(input_fields(account, INPUT_CASES[4]), name=name, index=index,
                          dynatrace_entity_mode=mode, dynatrace_entity_workers='2',
                          dynatrace_entity_batch_size='2', dynatrace_entity_page_size='2',
                          dynatrace_entity_requests_per_second='10',
                          dynatrace_entity_bulk_types='HOST', dynatrace_entity_diagnostics='false')
            create_disabled_input(client, INPUT + 'dynatrace_api_v2', values, created)
            runs.append((mode, path, index))
            result = dict(mode=mode, **collect_once(client, path, index, expected, server))
            results.append(result)
            emit('indexing', **result)
        before = len(server.calls)
        restart(client)
        if any(not disabled(client.content(path)['disabled']) for path in created):
            raise CheckFailed('disabled_state_lost_on_restart')
        if before != len(server.calls):
            raise CheckFailed('disabled_input_ran_on_restart')
        for mode, path, index in runs:
            result = dict(mode=mode, after_restart=True,
                          **collect_once(client, path, index, expected + expected, server))
            results.append(result)
            emit('restart_reenable', **result)
        return results
    finally:
        errors = []
        for path in reversed(created):
            try:
                client.request('POST', path, {'disabled': '1'})
                client.request('DELETE', path)
                ensure_absent(client, path)
            except Exception:
                errors.append('input_cleanup_failed')
        if account_created:
            try:
                client.request('DELETE', account_path)
                ensure_absent(client, account_path)
            except Exception:
                errors.append('account_cleanup_failed')
        emit('cleanup', passed=not errors, errors=errors,
             retained='synthetic_indexes_and_fixture_certificate_in_disposable_container')
        if errors:
            raise CheckFailed('cleanup_failed')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--archive-sha256', required=True)
    parser.add_argument('--service-python', choices=('3.13',),
                        help='Select this interpreter for fixture handlers/inputs, then restart')
    args = parser.parse_args()
    try:
        interfaces = effective_interfaces(tuple(
            (path.name, int((path / 'flags').read_text().strip(), 16))
            for path in Path('/sys/class/net').iterdir() if (path / 'flags').is_file()))
        if not fixture_allowed(socket.gethostname(), Path('/.dockerenv').exists(),
                               interfaces, digest(ARCHIVE.read_bytes()),
                               args.archive_sha256):
            raise CheckFailed('isolated_fixture_guard_failed')
        if Path('/proc/net/route').read_text().strip().count('\n'):
            raise CheckFailed('fixture_has_external_routes')
        sys.dont_write_bytecode = True
        sys.path[:0] = [str(APP / 'lib'), str(APP / 'bin'), str(REPO)]
        from tests.entity_details_http_fixture import LocalServer, Reply
        from tests.entity_details_synthetic import body_for, entity
        from tests.backport_proxy_fixture import certificate
        files = verify_installed_archive()
        client = Client()
        info = client.content('/services/server/info')
        emit('preflight', archive_sha256=args.archive_sha256, archive_files=files,
             splunk_version=info['version'], runner_python=sys.version.split()[0])
        if args.service_python:
            select_service_python(client, args.service_python)
        expected = tuple(json.dumps(entity('HOST', number, PAYLOAD_SIZE), sort_keys=True)
                         for number in range(3))
        def respond(seen):
            if seen.number >= 200 or seen.authorization != 'Api-Token synthetic-release-only':
                return Reply(status=503, body=b'{}')
            parsed = urlsplit(seen.path)
            data = ({'types': [{'type': 'HOST'}], 'nextPageKey': None}
                    if parsed.path == '/api/v2/entityTypes' else body_for(
                        parsed.path, {k: v[0] for k, v in parse_qs(parsed.query).items()},
                        {'HOST': 3}, size=PAYLOAD_SIZE, bulk_page_size=1))
            return Reply(body=json.dumps(data).encode(), headers=(('Content-Type', 'application/json'),))
        with tempfile.TemporaryDirectory(prefix='release-service-') as directory:
            pair = certificate(Path(directory), 'release-service')
            with LocalServer(respond, pair.cert, pair.key) as server:
                results = exercise(client, secrets.token_hex(4), server, pair.cert, expected)
                passed = acceptance_passes(results)
                emit('acceptance', passed=passed, modes=results, synthetic_requests=len(server.calls),
                     configured_service_python=args.service_python,
                     archive_files_after=verify_installed_archive())
        return 0 if passed else 1
    except Exception as exc:
        emit('acceptance', passed=False,
             error=str(exc) if isinstance(exc, CheckFailed) else type(exc).__name__)
        return 1


if __name__ == '__main__':
    sys.exit(main())
