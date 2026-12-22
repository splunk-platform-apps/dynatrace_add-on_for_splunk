# Entity Details production logging

The default is compact health logging, in all three retrieval modes. Existing
inputs need no new setting. This source change does not install or enable a build.

| Always enabled | Optional aggregate diagnostics |
|---|---|
| Run start/end, correlation/input identity, mode, interval and elapsed time | HTTP totals/maxima, admission/header/body/decode phase timing |
| Per-type listed/returned/written and request/failure/retry/429 counts | Latency histogram percentile, CPU/RSS, concurrency/queue high-water marks |
| Large-event count/maximum, incomplete results and unexpected fallback reporting | Response/serialized-byte totals and serialization/event-create/write timing |
| 80% interval warning, overrun warning, stalled-progress checks and heartbeats | Separate `type_diagnostics` and `run_diagnostics` events |

The optional measurements are **not collected** when disabled. Deadline clocks,
byte limits, request/concurrency budgets, cancellation and progress monitoring
remain enabled. Event contents are never truncated or otherwise changed by this
setting. Maximum event size remains measured to warn about potentially oversized
indexed events; writer success is not confirmation of indexing or JSON integrity.

Normal completion of thirteen types produces fifteen INFO records: one start,
thirteen type summaries and one run summary, plus any warnings or long-run
heartbeats. Enabling diagnostics adds fourteen aggregate INFO records. There is
no diagnostic message per entity/request and no unbounded request-history buffer.

## Temporarily enable diagnostics for one input

Under the existing Entity Details stanza in `local/inputs.conf`, add:

```ini
dynatrace_entity_diagnostics = true
```

Alternatively select **Entity Details aggregate diagnostics: On** in the input
UI. Keep the add-on logging level at INFO. Apply through the normal input-change
process without overlapping collector runs; the setting is read at run start.
After the agreed capture window set it to `false` (the default). Do not change
retrieval mode, concurrency, interval or type selection merely to obtain logs.

The explicit flag works with `legacy_serial`, `parallel_single` and `bulk_ids`.
Other input endpoints ignore it. The old laboratory environment variables and
`dynatrace_entity_profile.conf` are not production diagnostic controls.

The diagnostic events contain aggregate numbers and bounded labels, not entity
IDs, payloads, property names, request URLs, cursors or credentials. Treat these
operational counts as customer data when sharing. **Do not enable global DEBUG**
for this purpose: unrelated input paths still have raw-record DEBUG logging.

## Searches

Keep using `dynatrace_entity_details_run_summary` and
`dynatrace_entity_details_type_summary` for health/count comparisons. Detailed
timing/resource fields were removed from those events, even when diagnostics is
on. Any earlier beta searches relying on those fields must use the diagnostic
events instead. Field availability differs between legacy and scaling modes;
an absent measurement means unavailable/disabled, not zero cost.

```spl
index=_internal source="*splunk_ta_dynatrace_dynatrace_api_v2.log"
  host="<collector-host>" correlation_id="<run-id>"
  ("event=dynatrace_entity_details_type_diagnostics"
   OR "event=dynatrace_entity_details_run_diagnostics")
| table _time host correlation_id input_id entity_type mode
    http_total_ms http_max_ms http_p95_bucket_upper_ms
    admission_ms headers_ms body_ms decode_ms serialize_ms event_create_ms write_ms
    response_bytes serialized_bytes cpu_ms peak_rss_bytes
    active_requests_high_water pending_jobs_high_water queued_body_bytes_high_water
```

This is an operator example, not a search executed against customer systems.
Concurrent request durations must not be summed as elapsed wall-clock time.
Use run-summary elapsed time to assess schedule headroom. Intentional singles
for types outside the bulk allowlist remain counted as `fallback_occurrences`,
but no longer emit `single_detail_fallback` warnings. Unexpected degradation
still warns. Large-event warnings indicate indexing risk, not proven data loss.

See [run-health checks](README.entity-details-run-health.md) for independent
schedule/stall monitoring and the external missing-completion checker. Those
checks do not require diagnostics and are unchanged by this setting.
