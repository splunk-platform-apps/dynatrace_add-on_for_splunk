# Dynatrace Add-on for Splunk

The add-on polls Dynatrace APIs on a schedule. Each input selects an account,
a destination index and the data to collect. The separate Dynatrace app
provides dashboards and saved searches.

## Getting started

### Requirements

Prepare a Dynatrace tenant URL, an API token with read access to the selected
endpoints, and a Splunk index such as `dynatrace`. The collection tier needs
HTTPS connectivity to the tenant.

### Installation

1. Verify the installable archive against the [release checksum](release-2.1.9.md).
2. Install the archive on the Splunk instance that runs the modular inputs,
   such as a heavy forwarder. In Splunk Web, select **Apps > Manage Apps >
   Install app from file**. Avoid running the same input on multiple collectors.
3. For Entity Details, deploy the parsing configuration on the tier that parses
   events. Check for higher-priority overrides. Preserving complete events can
   increase indexing volume.

For upgrades, back up the configuration and stop existing inputs first.
See the [upgrade and rollback guide](../package/README.entity-details.md).

### Configuration

1. Select **Configuration > Account > Add**. Enter a unique name, the tenant
   URL and the API token. Repeat for each account.
2. Under **Inputs**, create an input. Select the account and index, set the
   polling interval in seconds, then configure the endpoint or metric selector.
   The collection interval is the lookback window, not the polling schedule.

### Usage

For example, choose **Dynatrace API Version 2 > Entity Details**, select
entity types and start with the default serial mode. After a poll, search
the configured index, adjusting the index name as needed:

```spl
index=dynatrace sourcetype="dynatrace:entity_details" | stats count by host
```

## Troubleshooting

If no events appear, check the input status, account permissions, proxy and
certificate settings, and search time range. For partial runs, review
[run health](../package/README.entity-details-run-health.md) and
[logging controls](../package/README.entity-details-logging.md). Do not
include tokens or raw credentials in issue reports.

## Versions supported

2.1.9 targets Splunk Enterprise 10.0 and later with OpenSSL 1.1.1 or newer.
The [qualification record](release-2.1.9.md) covers Linux 10.0.11 and 10.2.8,
not every later release. This dependency build does not support Splunk 9.x.

## Contributing

See the [developer guide](development.md) and the
[Splunk Platform Apps contribution guidelines](https://github.com/splunk-platform-apps/.github/blob/main/.github/CONTRIBUTING.md).
