# Dynatrace 2.1.9 release qualification

Version 2.1.9, build 1792761721. The installable archive is
`Splunk_TA_Dynatrace-2.1.9.tar.gz`, 2,159,685 bytes, SHA-256:

```text
7131b529677d6981ed32cb4e843a70600ad9711838bfcaa729fcd58d8611783d
```

## Source publication

This is a clean publication snapshot on top of the existing public `main`
commit `5c0e493d0cfc4699c94f1bc2d351f887ee7593a8`. It does not import internal
investigation ancestry, customer-derived fixtures, lab captures or handoff logs.

Runtime modules, collection configuration, dependency lock/manifest and build
scripts are retained from the qualified build source
`6c99156434151ee346f45c4938a3b9e458fc2b39`. That internal source commit is provenance,
not a public GitHub reference. Public benchmark defaults are invented examples;
their historical variable names do not make them customer measurements.

Source publication also corrects stale documentation links, release-note wording
and the template manifest version. The build's explicit `--ta-version 2.1.9`
already produced version 2.1.9 in the qualified archive. These source-publication
edits do not replace or rebuild the archive. Release-page notes supersede the
older bundled release-note wording about truncation and platform compatibility.

## Verified qualification

- Exact archive: 137 focused tests on each tested Splunk Python 3.9 and 3.13
  runtime, including transport security, bounded retries/queues, deadlines,
  run-health reporting and count/content reconciliation.
- Linux Splunk 10.0.11/Python 3.9 and 10.2.8/Python 3.13: REST, complete large-event
  indexing, normal restart and active disable/restart cases passed. Fixtures ran
  under emulation, so these are functional tests, not production performance data.
- Local AppInspect 4.4.0 on November 10, 2026: 142 success, 98 N/A, 14 warnings,
  zero failures/errors/future failures/skipped.
- Hosted Splunkbase AppInspect on November 12, 2026: 144 success, 96 N/A,
  13 warnings, zero failures/errors/future failures/skipped. Enterprise and Cloud
  approved; Victoria and Classic installation approved for release 125420.

The warning counts differ between local and hosted checks; neither scan is a
claim that no vulnerabilities exist. Custom dependency versions require the
source/patch evidence and targeted regression tests described in
[dependency security review](../dependencies/backports/SECURITY-REVIEW.md).

On November 12, the clean publication worktree reran all 137 exact-archive tests
successfully on each of Splunk Python 3.9 and 3.13, plus 36 build/signature/service
tooling tests. Twelve collector/support runtime files match the archive byte for
byte. Collection configuration, dependency locks and build scripts also match
the qualified build source. Four public-example/version metadata tests pass.
The archive checksum is unchanged.

## Compatibility and deployment boundaries

The exact tested platforms are Linux Splunk Enterprise 10.0.11/Python 3.9 and
10.2.8/Python 3.13. Requires OpenSSL >=1.1.1. This dependency build does not support
Splunk 9.x. Splunkbase automatically inherited 10.1 and 10.3 from the selected
10.0 and 10.2 lines; inheritance does not establish further runtime testing.

At staging, 2.1.9 is Hidden on Splunkbase and 2.1.8 remains the public default.
Hosted approval is not customer acceptance, production deployment or publication.

Existing input settings persist. An unspecified collection mode stays
`legacy_serial`; `parallel_single` is opt-in and `bulk_ids` is experimental with
an explicit type allowlist. Validate full properties, relationships, time windows
and schedule headroom before enabling bulk. Do not infer full payload parity from
higher counts alone.

Back up configuration, stop the exact input and verify its process exits before
upgrading. Avoid overlapping old/new collectors. Apply the Entity Details parsing
stanza on the actual parsing tier, checking precedence. `TRUNCATE = 0` preserves
new large JSON events, not previously truncated records, and can increase volume.
See the [operating guide](../package/README.entity-details.md),
[logging guide](../package/README.entity-details-logging.md) and
[run-health guide](../package/README.entity-details-run-health.md).

## Re-running focused tests

Extract the verified archive to an isolated directory. Run with a compatible
Python runtime and its required Splunk environment variables:

```sh
python3.9 scripts/validate_backport_runtime.py /path/to/Splunk_TA_Dynatrace
python3.13 scripts/validate_backport_runtime.py /path/to/Splunk_TA_Dynatrace
python3.9 scripts/validate_backport_runtime.py /path/to/Splunk_TA_Dynatrace --smoke
```

The validator verifies imported module origins from the extracted archive and
the dependency inventory. Full tests bind loopback fixtures only; `--smoke`
prohibits sockets and checks six input schemas and nine REST handler imports.
Historical replay tests need public `v2.1.6` and `v2.1.8` tags available locally.

Legacy GitHub workflows use obsolete packaging dependencies and are not a
qualified producer of this release. Do not substitute their output for the
checksummed archive. The staging workflow creates a draft release against the
clean branch, without pushing a version tag or merging `main`.
