Copyright (C) 2020 Splunk Inc. All Rights Reserved.
# splunk-dynatrace
Splunk App &amp; Add-On for Dynatrace

## What's Needed?
- Downloads
    - Splunk Add-on for Dynatrace
    - Splunk App for Dynatrace


- Dynatrace Information Required
    - Dynatrace API base URL
    - Dynatrace API Authorization Token

## Installation
This release targets Splunk Enterprise 10.0 and later with OpenSSL 1.1.1 or
newer. The locally qualified Linux versions are 10.0.11 and 10.2.8. Splunk 9.x
is not supported by this dependency build; its tested 9.4 runtime has older
OpenSSL. Use a supported, patched Splunk maintenance release.

All six input schemes and nine REST handlers declare Python 3.9 and 3.13.
Splunk selects the highest listed interpreter it provides: 3.9 on 10.0 and
3.13 on 10.2. This is an app-scoped selection, not a global Splunk setting.
Existing higher-priority python.required settings can override these defaults.
The legacy python.version setting is retained for older-platform compatibility.

The installation consists of creating a new index called "dynatrace" and
then installing both the *Dynatrace Add-on for Splunk* and the
*Dynatrace App for Splunk*.
  - The Add-on is responsible for executing the rest API calls and
collecting the data from Dynatrace.
  - The App provides a collection of dashboards and saved searches.

To install, navigate to Apps --> Manage Apps and select the “Install app
from File” button.  Specify the location of the file you downloaded and
install it.

## Configuration
The Dynatrace Add-on for Splunk utilizes a Dynatrace account URL and API authorization token.  Enter those values on the **Configuration / Account** tab in the add-on, after having clicked on **Add** button.

Once done, navigate to the **Create New Input** tab in the Add-on. From the Inputs menu, create new Input for the data you wish to collect.
Each Input requires 4 parameters:
  - Input Name
  - Polling interval
  - Splunk Index to use
  - Your Dynatrace account
  - The Timeseries Metrics Input collects a pre-defined set of Dynatrace
metrics

## Entity Details parsing
The dedicated dynatrace:entity_details stanza sets TRUNCATE = 0 to preserve
complete JSON records larger than Splunk's default 10000-byte line limit. It
does not change timestamping, line merging or field extraction. Deploy this
parsing setting on the tier that actually parses these events, not only on
search heads. Existing local, source-specific or other higher-priority settings
can override it; check the effective props configuration on that parsing tier.
Previously truncated indexed records are not repaired by this setting.

TRUNCATE = 0 removes the parser's line-length cutoff; it is not a memory or
payload-size guard. The parallel/bulk transport separately caps response bodies
at 4 MiB by default and reports oversize failures. Legacy serial has no finite
client response-size guard. Validate large-record indexing and capacity in the
target environment. The aggregate large_event warning remains in every mode;
size alone no longer makes an otherwise complete legacy run report partial.
Collection completion is not proof of downstream indexed-byte integrity.

## Entity Details scaling
Legacy serial remains the default. After environment validation, the
ENTITIES,ENTITY input can opt into dynatrace_entity_mode = parallel_single or
bulk_ids. Optional controls are dynatrace_entity_workers (default 2, 1-16),
dynatrace_entity_requests_per_second (default 20, per input), batch_size and
page_size (both prefixed dynatrace_entity_, default 50, 1-50).

Bulk mode requires dynatrace_entity_bulk_types, an explicit experimental
allowlist. Adding a type does not establish payload/window compatibility. Empty
means single-entity fallback for all types. No automatic tenant probes occur.
Other input endpoints ignore these controls. Do not change account, index,
selectors or interval as part of switching retrieval mode.

New-mode INFO run/type summaries include telemetry_version=2, mode, HTTP/bulk
request counts, listed/returned/written counts, elapsed time and explicit
complete/partial/aborted status. They contain no raw entity
payloads, IDs, URLs or credentials. Bodies are bounded, not truncated: a record
that exceeds the limit has a visible terminal failure.

Detailed performance measurements are disabled by default in all retrieval
modes. Set dynatrace_entity_diagnostics = true only on the input being diagnosed
to collect separate aggregate INFO diagnostics without global DEBUG. Timing,
histogram, CPU/RSS and queue profiling are skipped when false; deadline/size
limits and schedule/stall warnings remain active. See README.entity-details-logging.md
and README.entity-details-run-health.md. Laboratory profiling tools are not shipped.

Bulk remains experimental and opt-in: higher event counts alone do not establish
full payload equivalence. Validate full records, indexing and target-host capacity
before production activation. See README.entity-details.md and
entity-details-inputs.conf.example for upgrade, activation, acceptance and rollback.
Upgrades preserve an explicitly configured mode; an unset mode remains legacy.
The bundled Entity Details guides contain configuration, transport limits and
safe SPL. The source checkout's docs/release-2.1.9.md records release qualification.
Rollback the exact stanza to legacy_serial after stopping/draining its active
run; do not run old and new collection concurrently.

## Start Searching
Once the Splunk Add-on for Dynatrace is installed and configured you can
execute searches using any of the following searches:
```
sourcetype="dynatrace:metrics"
sourcetype="dynatrace:problem"
sourcetype="dynatrace:entity"
sourcetype="dynatrace:single-metric"
```

## Notes
1. You will need to create a "dynatrace" index and ensure any users that
need to view the data have the proper permissions.  This includes any
roles for ITSI such as "itoa_user" if you are using the APM Module of IT
Service Intelligence.
2. If you use a different index name, you will have to modify the
dashboards in the Dynatrace App for Splunk.

----
