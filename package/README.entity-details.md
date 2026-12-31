# Entity Details collection and upgrade guide

## Upgrade to 2.1.10

Install `Splunk_TA_Dynatrace-2.1.10.tar.gz` using your normal Splunk app upgrade
procedure after verifying its SHA-256 against the supplied manifest. The customer
handoff ZIP is not an installable Splunk app. Retain the previous app archive and
exact local configuration in your secure backup process.

Prefer maintenance immediately after a completed run. Disable the existing input
and confirm its process has stopped before upgrading or switching modes. Depending
on the platform lifecycle, Disable can interrupt an active run or merely prevent
future scheduling; it is not a promise of graceful completion. An interrupted run
can lack a completion summary, and its missed snapshot is not automatically
replayed. Follow the approved maintenance procedure if a run cannot drain. Restart
as required by that procedure and read back the installed version/build and
effective input. Do not run old and new collectors concurrently for the same population.

Preserve account, index, sourcetype, selected types, schedule and lookback. The
effective selector is `dynatrace_entity_selectors_v2_textarea`. Do not replace
the entire `inputs.conf`. No account, token or active input is included.

Existing beta settings remain valid. **An upgrade preserves the configured
retrieval mode.** Inputs with no mode configured use `legacy_serial`; installing
the app does not automatically enable the performance modes. Detailed performance
measurements are now off by default, including on upgraded beta inputs.

## Retrieval modes

| Mode | Behavior |
|---|---|
| `legacy_serial` (default) | Historical single-entity requests; new engine rate/concurrency limits do not apply. |
| `parallel_single` (opt-in) | Bounded concurrent single-entity reads with worker-owned connections and per-run descriptor caching. |
| `bulk_ids` (experimental, opt-in) | Discover IDs, fetch projected entity batches for explicitly allowlisted types, and use singles for other selected types. |

Bulk uses the entities-list API with descriptor-derived fields rather than the
single-detail endpoint. Validate properties, relationships and query-window
semantics before production activation. Successful counts or `status=complete`
alone do not establish full payload equivalence. Returned unknown values inside
requested fields are preserved; new or unrequested top-level fields may differ.
No new platform compatibility or universal throughput guarantee is implied.

## Optional profile

`entity-details-inputs.conf.example` contains the same six-key hybrid profile
used in customer QA: four workers, at most twenty request starts per second,
fifty IDs per batch, fifty discovery records per page, and ten bulk types.
Merge only its keys into the existing Entity Details stanza, after validation.
For a single-request control, change only mode to `parallel_single`.

The bulk allowlist is HOST, PROCESS_GROUP_INSTANCE, PROCESS_GROUP, SERVICE,
KUBERNETES_CLUSTER, KUBERNETES_NODE, CLOUD_APPLICATION_NAMESPACE,
CLOUD_APPLICATION, CLOUD_APPLICATION_INSTANCE and CONTAINER_GROUP_INSTANCE.
APPLICATION, SYNTHETIC_TEST and SYNTHETIC_TEST_STEP, plus other selected types
outside the allowlist, remain single reads. The allowlist does not select or
remove entity types. Empty allowlist means all singles.

Caps are per input process, not tenant-wide. Agree on a combined request budget
across all inputs/hosts; lower the cap if necessary. Worker defaults remain two,
rate twenty/s, page/batch fifty, empty bulk allowlist. Actual batches can be
smaller because of URL/body limits. Do not automatically increase caps on errors.

The new engine retains shared 429 cooldown, bounded retries, batch splitting and
selective single fallback. Unresolved work is reported, not silently discarded.
Limits are 4 MiB per encoded/decoded response and 16 MiB accumulated per batch;
over-limit singles fail visibly, not by truncating their content. These are not
an RSS bound or a hard DNS/header/process deadline. Details retain the rolling
sixty-minute lookback; faster calls observe entities at different instants, and
fixed query windows are not immutable backend snapshots.

## Acceptance and rollback

Before production activation, validate one QA input against Dynatrace itself:

1. Observe three completed runs with zero unresolved occurrences. Verify mode,
   selected types, configured rate and actual bulk/single routing in the logs.
2. Reconcile listed/returned/written populations and expected polling frequency
   against backend counts. Daily Splunk event totals count repeated snapshots,
   not unique inventory. Preserve the existing schedule/lookback for comparison.
3. Compare full field content: properties, tags, management zones, icon, both
   relationship directions, arrays, null versus absent and duplicate occurrences.
   Classify legitimate time/property drift without ignoring all differences.
4. Verify indexed full JSON, including the largest events, using bounded arrival
   windows and `_indextime`. `events_written` is not an indexing acknowledgement.
   This release sets `TRUNCATE = 0` only for `dynatrace:entity_details` to preserve
   complete JSON. Deploy that setting on the actual parsing tier and check for
   higher-precedence overrides. It does not repair already-truncated events or
   impose a finite memory/response-size bound; see the parsing section in README.txt.
5. Verify target Linux disable/restart behavior and repeated schedule headroom.
   Suggested targets are <=240 s for 300-second inputs or <=720 s for 900-second
   inputs, with healthy host/API behavior. QA volume alone does not prove capacity
   for production's population or lookback.

Stop on unexplained missing fields/entities, partial/aborted runs, invalid or
truncated JSON, authentication failures, persistent 429s, growing fallback/split
counts, excessive host/API load or schedule overruns. Retried transient failures
are evidence to review, not by themselves proof of lost records.

To restore historical collection, disable/drain the exact input, set
`dynatrace_entity_mode = legacy_serial`, read back the effective value and resume.
Other performance keys are ignored in legacy mode. If the app itself cannot run,
restore the retained archive and local configuration through the approved upgrade
rollback procedure. Neither rollback restores previously missed snapshots.

## Operational logs

Keep the global log level at INFO. Compact run/type summaries contain counts,
status and elapsed time. Schedule warnings occur at 80% and 100% of the interval;
an independent progress monitor warns about stalls. These warnings do not kill
collection. Expected non-allowlisted single reads no longer create warnings.

Optional `dynatrace_entity_diagnostics = true` enables separate aggregate INFO
diagnostic events for just that input. It is false by default and skips optional
measurement work, not merely log output. See
[logging controls](README.entity-details-logging.md) and
[unfinished-run detection](README.entity-details-run-health.md). The supplied
saved search is disabled and unscheduled until an administrator validates it.

```spl
index=_internal source="*splunk_ta_dynatrace_dynatrace_api_v2.log"
  host="<collector-host>" earliest=-24h
  "event=dynatrace_entity_details_run_summary"
| eval elapsed_s=round(elapsed_ms/1000,2)
| table _time host correlation_id mode status elapsed_s schedule_seconds
    events_written unwritten_occurrences requests retries status_429
```

Limit returned evidence to version/build/hash, sanitized settings and selected
types, aggregate run/type summaries and indexing-integrity findings. Keep raw
events, entity IDs, URLs, account configuration and tokens inside your environment.
Do not enable global DEBUG to obtain performance diagnostics.
