# Changelog

## [Unreleased]

## [2.2.0] - 2026-12-26

### Added

- Dynatrace Grail Metrics input (`dynatrace_grail_metrics`) for SaaS environments
  without the Timeseries v1 and Metrics v2 APIs. It collects the Grail equivalents of
  the Classic Timeseries metric set as `dynatrace:metrics` events with the same fields,
  and translates Metrics API v2 selectors to DQL as `dynatrace:metrics_v2` events.
  Apdex has no Grail equivalent and is not collected.

## [2.1.10] - 2026-12-22

### Fixed

- Metrics API v2 now sends event time to Splunk in seconds, preserving
  millisecond precision. The JSON `timestamp` field remains in milliseconds.

- Use UTC for collection windows on hosts in any time zone and report the packaged
  version in API requests. Keep response bodies and event payloads out of collector logs.
  The legacy Problems input now stops on HTTP errors before parsing the response.

- Requests no longer repeat identifiers such as `entityId` and `metricKey`
  in the query string when the URL path already contains them.

### Changed

- Build the upstream Splunk SDK 2.1.1 without changing its Python code or version. Retain the Apache license in the package.
- Update the app-maintained splunktaucclib build from 7.0.0 to 8.2.0, the minimum
  that current UCC accepts. The dependency patches and solnlib 7.0.0 are unchanged.
- Move to the splunk-platform-apps repository layout. The patched dependency wheels
  are committed under `dependencies/wheels`, so the standard UCC build installs them.
- Add the Documentation and Report an issue links to the app navigation.

- CI checks tags against the changelog and builds candidates without publishing them.
- Simplified development setup and separated offline testing from Splunk runtime checks.
- Removed legacy CircleCI, Docker and test scaffolding. No input settings changed.

## [2.1.9] - 2026-11-12

### Added

- Optional parallel Entity Details collection, experimental ID batching,
  run-health reporting and per-input diagnostics.

### Changed

- Preserve complete Entity Details JSON and report incomplete runs.
- Declare Python 3.9 and 3.13 for input and REST entry points. Ship hash-locked
  dependencies with security backports. This build does not support Splunk 9.x.

See the [2.1.9 release notes](package/RELEASE_NOTES.md) and the
[qualification record](docs/release-2.1.9.md) for upgrade guidance.
