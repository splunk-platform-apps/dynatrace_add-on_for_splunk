# Dynatrace Add-on for Splunk 2.2.0

## Changes since 2.1.10

- New Dynatrace Grail Metrics input for environments on the latest Dynatrace
  platform. It writes the Classic Timeseries metric set as `dynatrace:metrics` events
  and translated Metrics v2 selectors as `dynatrace:metrics_v2` events. See the Grail
  metrics section of the documentation for the metric mapping and its gaps.

# Dynatrace Add-on for Splunk 2.1.10

## Changes since 2.1.9

- Use UTC for collection windows. Send Metrics v2 event times to Splunk in
  seconds while keeping the JSON timestamp in milliseconds.
- Remove redundant query parameters and report the packaged version in requests.
- Stop processing failed Problems v1 responses. Limit collector logging of
  response bodies and event data.
- Use the upstream Splunk SDK 2.1.1 code and version. Retain the license and
  the three app-maintained builds of Requests, urllib3 and splunktaucclib.

The app ID remains `Splunk_TA_Dynatrace`. This patch keeps the Classic inputs,
their settings and sourcetypes, and Python 3.9 and 3.13 support. No account,
checkpoint or input migration is required for upgrades from 2.1.9.

## Changes introduced in 2.1.9

- Optional bounded parallel Entity Details reads, worker-owned persistent
  connections and per-run descriptor caching reduce serial request overhead.
- Experimental opt-in ID batching with an explicit type allowlist, bounded
  response sizes, shared throttling/retries and visible incomplete-work reporting.
- Compact INFO run/type summaries and warnings for failures, large events,
  interval budget pressure and stalled progress. An external read-only checker
  can detect overdue runs without a completion summary.
- Detailed performance measurements are disabled by default. Per-input
  `dynatrace_entity_diagnostics = true` enables aggregate diagnostics without
  global DEBUG. Inactive lab profiling tools are not shipped.
- Complete Entity Details JSON is preserved with `TRUNCATE = 0`; a large event
  alone no longer incorrectly marks a completed legacy run partial.
- Python 3.9/3.13 entry-point declarations and hash-locked, app-maintained
  security-patched dependencies, with source/patch provenance and an SBOM.

## Upgrade behavior

Existing accounts, input stanzas, selectors and schedules are preserved. The
default remains `legacy_serial`; existing explicit performance-mode settings
also remain effective. This is not an automatic mode migration. No saved alert
or new input is automatically enabled. Other collection endpoints do not use
the new retrieval engine. Deploy the Entity Details parsing stanza on the actual
parsing tier and check higher-priority overrides. This does not repair previously
truncated records and can increase indexing volume.

For beta users, normal summaries no longer include detailed performance fields.
Use the separate `*_type_diagnostics` and `*_run_diagnostics` events only when
the per-input diagnostic option is explicitly enabled. Health warnings remain
enabled independently. The six-key QA performance profile is unchanged.

## Deployment considerations

Read [the upgrade and operating guide](README.entity-details.md) before activating
performance modes. Bulk counts alone do not certify full properties/relationships
or window equivalence; validate payloads and full indexed JSON in your environment.
Rate limits apply per input, not across a tenant. More complete/frequent collection
can increase ingestion volume and license usage. Retain the previous archive and
configuration for rollback. The earlier 2.1.9 qualification covered Splunk Enterprise 10.0.11
with Python 3.9 and 10.2.8 with Python 3.13. OpenSSL >=1.1.1 is required; this
dependency build does not support Splunk 9.x. These tests do not guarantee
events-per-hour capacity or qualification of other platform versions.

See [logging controls](README.entity-details-logging.md) and
[run-health monitoring](README.entity-details-run-health.md). Global DEBUG can
expose sensitive data in other inputs and is not needed for these diagnostics.
