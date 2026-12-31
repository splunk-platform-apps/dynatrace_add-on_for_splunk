# Entity Details run-health checks

These checks report collection health without DEBUG or payload logging. They
do not cancel collection, restart inputs, change API requests or enable alerts.
They remain active with `dynatrace_entity_diagnostics = false` (the default).
See [production logging](README.entity-details-logging.md) for optional aggregate
diagnostics; neither global DEBUG nor those measurements are required here.

## In-process warnings

For each run with a positive numeric `interval`:

| Event | Trigger | Repeats |
|---|---|---|
| `dynatrace_entity_details_schedule_warning` | 80% of the interval elapsed | Once per run |
| `dynatrace_entity_details_schedule_overrun` | 100% of the interval elapsed | Once per run |
| `dynatrace_entity_details_stage_stall` | No observable progress for 60 seconds | At most once per five minutes |
| `dynatrace_entity_details_heartbeat` | Run still active | Every five minutes, INFO |

Both schedule events are WARNING, not ERROR. At a 300-second interval the
thresholds are 240/300 seconds; at 900 seconds they are 720/900 seconds. The
independent watchdog checks every five seconds, so a warning may arrive up to
one tick after its threshold. Completion checks again, including short runs
that cross thresholds between ticks. Warnings never stop a successful run.
The new engine's summary uses that same completion-time snapshot, excluding
subsequent summary-log formatting/delivery from collection duration.

The new scaling watchdog observes bounded snapshots, not mutable collector
counters. Completed request results, successful writes and stage transitions
advance progress; repeated coordinator polling alone does not. A slow HTTP
request or blocked output stream can therefore warn even while the coordinator
is blocked. A stall means **no observed progress**, not proof of deadlock.

Logs identify `correlation_id`, a hashed `input_id`, `run_started_epoch`,
`observed_epoch`, schedule and current stage. No input names, entity IDs, URLs,
tokens or response bodies are added. An unavailable input identity is `unknown`;
the run ID still separates runs. Elapsed time uses a monotonic clock; epochs
support external correlation. Keep collector/search-head clocks synchronized.

## External check: a killed process cannot emit its own warning

Run this read-only command outside the input process, on logs from **one
collector host**. Include current and relevant rotated logs, in either order:

```sh
"$SPLUNK_HOME/bin/splunk" cmd python3 \
  "$SPLUNK_HOME/etc/apps/Splunk_TA_Dynatrace/bin/dynatrace_entity_run_health.py" \
  --grace-seconds 120 \
  "$SPLUNK_HOME/var/log/splunk/splunk_ta_dynatrace_dynatrace_api_v2.log.1" \
  "$SPLUNK_HOME/var/log/splunk/splunk_ta_dynatrace_dynatrace_api_v2.log"
```

Omit rotation files that do not exist; list additional relevant rotations
explicitly. Plain Python 3.9+ also works; no dependencies, token or network is
needed. The command emits aggregate JSON and exits:

- **0:** no overdue unfinished run in the supplied evidence. Not proof of
  expected cadence, complete indexing or healthy collection overall.
- **1:** at least one observed run is beyond `interval + grace` without a run
  summary. A recent heartbeat means it may still be running; examine
  `last_seen_seconds_ago`. A partial/aborted summary closes this particular
  check, but its data-integrity failure still needs investigation.
- **2:** insufficient/invalid evidence, unknown schedule, clock anomaly, missing
  file, unsupported old log format, or safety bound exceeded. Do not treat as OK.

Duplicate and out-of-order records are reconciled by input/run/start identity.
A heartbeat can retain the original start time after the start log rotates
away. The checker holds at most 100,000 observed runs and accepts lines up to
1 MiB; bound the supplied history if either limit is reached. It prints no raw
lines or file paths. It never changes logs or processes.

## Optional Splunk search-head alert

The package includes the saved search **Dynatrace Entity Details - Overdue
without completion** in `default/savedsearches.conf`, **disabled and unscheduled**.
It searches `_internal`, groups by host/input/run/start, excludes every run with
a completion summary, and returns overdue runs after a 120-second delivery
grace. Its proposed schedule is every five minutes with per-run suppression for
one hour. No email/webhook action is configured.

Review the search in QA on a search head with access to collector `_internal`
logs. Enable the search and schedule only through the customer's normal change
process; set notification actions explicitly. Confirm log ingestion lag fits
the grace period. The 48-hour search window must exceed the longest relevant
run plus log delay; a killed run disappears from this stateless search once all
its evidence ages out. Preserve/triage the resulting alert independently.

## Limits

The independent thread cannot report if the whole process/interpreter or logging
subsystem is frozen or killed. External monitoring needs an independent execution
path and reliable log delivery. Missing summary means missing completion
evidence, not necessarily a crash. Delayed/lost/rotated logs, planned termination
and clock changes can affect it. A run that never starts or emits no telemetry
requires a separate expected-input/cadence inventory check. Old beta logs without
the added identity/time fields are not sufficient for these external checks.
