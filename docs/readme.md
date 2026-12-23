# Dynatrace Add-on for Splunk

The add-on collects Dynatrace entities, problems, metrics, events and synthetic
data through scheduled Splunk modular inputs. The separate Dynatrace app
provides dashboards and saved searches.

## Features

- Six modular inputs cover Dynatrace API v1 entities, problems and metrics, and
  API v2 entity, event, problem, synthetic and metric endpoints.
- Entity Details can use the existing serial mode or opt-in bounded parallel
  collection. Experimental ID batching is available for explicitly allowed
  entity types.
- Entity Details reports incomplete runs and can emit per-input diagnostics
  when enabled. These modes do not change existing account or input settings.

## Getting Started

### Requirements

Prepare a Dynatrace tenant URL and an API token with read permissions for the
endpoints selected in each input. The Splunk collection tier needs HTTPS access
to the tenant. Prepare a Splunk index, such as `dynatrace`, for the events.

### Installation

1. Download the archive for the exact release and verify its published checksum.
2. Install it on the Splunk instance that runs the modular inputs, such as a
   heavy forwarder. In Splunk Web, select **Apps > Manage Apps > Install app
   from file**. Avoid running the same input on multiple collectors.
3. For Entity Details, deploy the parsing configuration on the tier that parses
   events and check for higher-priority overrides. Preserving complete events
   can increase indexing volume.

### Configuration

1. Select **Configuration > Account > Add**. Enter a unique account name, the
   tenant URL and API token. Repeat for each tenant. Configure proxy or
   certificate settings on the Proxy tab if your environment needs them.
2. Under **Inputs**, create the input for the endpoint or metric type. Select
   the account and index, then set the polling interval and other input options.
   The collection interval is the lookback window, not the polling schedule.
3. For Entity Details options, see the [Entity Details guide](../package/README.entity-details.md).

### Usage

The inputs and their primary event sourcetypes are:

| Input | Dynatrace API/data | Sourcetype |
| --- | --- | --- |
| `dynatrace_entity` | v1 entity endpoints | `dynatrace:entity` |
| `dynatrace_problem` | v1 problems | `dynatrace:problem` |
| `dynatrace_timeseries_single_metric` | v1 single metric | `dynatrace:single-metric` |
| `dynatrace_timeseries_metrics` | v1 metrics | `dynatrace:metrics` |
| `dynatrace_api_v2` | v2 entities, details, events, problems and synthetic endpoints | Depends on the selected endpoint; see below |
| `dynatrace_timeseries_metrics_v2` | v2 metrics | `dynatrace:metrics_v2` |

The v2 API input emits `dynatrace:entity`, `dynatrace:entity_details`,
`dynatrace:event`, `dynatrace:problem`, `dynatrace:problem_details`,
`dynatrace:synthetic_location`, `dynatrace:synthetic_monitor`,
`dynatrace:on_demand_execution`, `dynatrace:synthetic_monitor_details` or
`dynatrace:synthetic_monitor_entity_details`, according to the selected
endpoint. Search for collected Entity Details, replacing the index if needed:

```spl
index=dynatrace sourcetype="dynatrace:entity_details" | stats count by host
```

## Troubleshooting

If no events appear, check input status, tenant URL, token permissions, proxy
and certificate settings, and the search time range. For incomplete Entity
Details runs, review [run health](../package/README.entity-details-run-health.md)
and [logging controls](../package/README.entity-details-logging.md). Keep tokens
and raw credentials out of issue reports.

## Upgrade

Upgrades preserve existing accounts, input stanzas, selectors and schedules.
An unset Entity Details collection mode remains `legacy_serial`; configured
modes stay as configured. The new modes are not enabled automatically. Back up
configuration and stop existing inputs before upgrading. For activation,
rollback and parsing-tier guidance, see the [Entity Details guide](../package/README.entity-details.md).

## Tests

For development setup and local build instructions, see the
[development guide](development.md). Release qualification details are recorded
separately for each qualified archive; the [2.1.9 record](release-2.1.9.md)
applies only to that version.

## Versions Supported

Version 2.1.10 targets Splunk Enterprise 10.0 and later with OpenSSL 1.1.1 or
newer, using Python 3.9 or 3.13. Splunk 9.x is not supported by this dependency
build. See the release notes for the tested platform boundary; support on a
later platform does not imply qualification on every maintenance release.

## References

- [Release notes](../package/RELEASE_NOTES.md)
- [Changelog](../CHANGELOG.md)
- [Dynatrace API documentation](https://docs.dynatrace.com/docs/dynatrace-api)

## Contributing

See the [Splunk Platform Apps contribution guidelines](https://github.com/splunk-platform-apps/.github/blob/main/.github/CONTRIBUTING.md).
