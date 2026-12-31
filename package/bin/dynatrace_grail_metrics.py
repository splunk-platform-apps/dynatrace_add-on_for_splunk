import json
import os
import sys
import time
import uuid

import import_declare_test  # noqa: F401 - load the add-on's bundled libraries first
from splunklib import modularinput as smi
from splunktaucclib.modinput_wrapper import base_modinput as base_mi

import grail_client
import grail_metrics
import util
from dynatrace_entity_telemetry import format_message
from metrics_util import parse_metric_selectors_text_area

bin_dir = os.path.basename(__file__)

V1_SOURCETYPE = "dynatrace:metrics"
V2_SOURCETYPE = "dynatrace:metrics_v2"
SELECTOR_INTERVAL_MINUTES = 1


def platform_url(tenant):
    """Grail serves the query API on the platform host: <env>.apps.dynatrace.com."""
    url = util.parse_url(tenant.strip()).rstrip("/")
    return url.replace(".live.dynatrace.com", ".apps.dynatrace.com")


def is_true(value):
    return str(value).strip().lower() in ("1", "true", "yes", "on")


class ModInputdynatrace_grail_metrics(base_mi.BaseModInput):
    def __init__(self):
        use_single_instance = False
        self.correlation_id = uuid.uuid4()
        super().__init__("splunk_ta_dynatrace", "dynatrace_grail_metrics", use_single_instance)
        self.global_checkbox_fields = None

    def get_scheme(self):
        """overloaded splunklib modularinput method"""
        scheme = super().get_scheme()
        scheme.title = "Dynatrace Grail Metrics"
        scheme.description = "Go to the add-on's configuration UI and configure modular inputs under the Inputs menu."
        scheme.use_external_validation = True
        scheme.streaming_mode_xml = True
        scheme.add_argument(
            smi.Argument("name", title="Name", description="", required_on_create=True)
        )
        for name, title, required in (
            ("dynatrace_account", "Dynatrace Account", True),
            ("dynatrace_collection_interval", "Dynatrace Collection Interval", True),
            ("dynatrace_grail_classic_set", "Classic Timeseries Metric Set", False),
            ("dynatrace_grail_metric_selectors", "Metric Selectors", False),
        ):
            scheme.add_argument(
                smi.Argument(
                    name,
                    title=title,
                    description="",
                    required_on_create=required,
                    required_on_edit=False,
                )
            )
        return scheme

    def get_app_name(self):
        return "Splunk_TA_Dynatrace"

    def validate_input(helper, definition):
        pass

    def collect_events(helper, ew):
        account = helper.get_arg("dynatrace_account")
        tenant = platform_url(account["username"])
        window = grail_metrics.V1_INTERVALS.get(helper.get_arg("dynatrace_collection_interval"))
        if window is None:
            helper.log_error(format_message("dynatrace_grail_invalid_interval", ()))
            return
        proxy = helper._get_proxy_uri()
        session = grail_client.new_session(
            account["password"],
            verify=util.get_ssl_certificate_verification(helper),
            proxies={"http": proxy, "https": proxy} if proxy else None,
            user_agent=f"Splunk_TA_Dynatrace/{util.__version__}",
        )
        index = helper.get_arg("index")
        stanza = helper.get_input_stanza_names()
        now_ms = int(time.time() * 1000)
        with session:
            if is_true(helper.get_arg("dynatrace_grail_classic_set")):
                collect_classic_set(helper, ew, session, tenant, index, stanza, window, now_ms)
            selectors = helper.get_arg("dynatrace_grail_metric_selectors") or ""
            if selectors.strip():
                collect_selectors(
                    helper, ew, session, tenant, index, stanza, window, now_ms, selectors
                )

    def get_account_fields(self):
        return ["dynatrace_account"]

    def get_checkbox_fields(self):
        return ["dynatrace_grail_classic_set"]

    def get_global_checkbox_fields(self):
        if self.global_checkbox_fields is None:
            checkbox_name_file = os.path.join(bin_dir, "global_checkbox_param.json")
            try:
                if os.path.isfile(checkbox_name_file):
                    with open(checkbox_name_file) as fp:
                        self.global_checkbox_fields = json.load(fp)
                else:
                    self.global_checkbox_fields = []
            except Exception as e:
                self.log_error(
                    "Get exception when loading global checkbox parameter names. " + str(e)
                )
                self.global_checkbox_fields = []
        return self.global_checkbox_fields


def _log_query_error(helper, label, error):
    helper.log_error(
        format_message(
            "dynatrace_grail_query_error",
            (
                ("correlation_id", helper.correlation_id),
                ("metric", label),
                ("error", str(error)),
            ),
        )
    )


def _run(helper, session, tenant, query, start, end, interval, key=None):
    dql = grail_metrics.build_dql(query, start, end, interval, key)
    records, _ = grail_client.execute_query(session, tenant, dql)
    return records


def _write(helper, ew, data, timestamp_ms, index, sourcetype):
    ew.write_event(
        helper.new_event(
            data=json.dumps(data, sort_keys=True),
            time=timestamp_ms / 1000,
            index=index,
            sourcetype=sourcetype,
        )
    )


def collect_classic_set(helper, ew, session, tenant, index, stanza, window, now_ms):
    """Write the Timeseries v1 metric set as dynatrace:metrics events, one per window."""
    key = f"{stanza}_grail_classic_set_end"
    windows = grail_metrics.plan_windows(now_ms, helper.get_check_point(key), window)
    if not windows:
        return
    start, end = windows[0][0], windows[-1][1]
    size = window * grail_metrics.MINUTE_MS
    written = skipped = failed = 0
    for metric in grail_metrics.CLASSIC_SET:
        if not metric.grail_key:
            skipped += 1
            continue
        query = grail_metrics.classic_query(metric)
        try:
            records = _run(helper, session, tenant, query, start, end, window)
            others = []
            if metric.derive == "failure_rate":
                others = _run(
                    helper, session, tenant, query, start, end, window, "dt.service.request.count"
                )
        except grail_client.GrailQueryError as error:
            failed += 1
            _log_query_error(helper, metric.timeseries_id, error)
            continue
        records = grail_metrics.derive_values(metric, records, others, window)
        for record, bucket_start, value in grail_metrics.series(records, start, size):
            bucket_end = bucket_start + size
            event = grail_metrics.v1_event(metric, record, bucket_end, value)
            _write(helper, ew, event, bucket_end, index, V1_SOURCETYPE)
            written += 1
    if failed < len(grail_metrics.CLASSIC_SET) - skipped:
        helper.save_check_point(key, end)
    helper.log_info(
        format_message(
            "dynatrace_grail_classic_set_summary",
            (
                ("correlation_id", helper.correlation_id),
                ("window_start", start),
                ("window_end", end),
                ("events", written),
                ("failed_metrics", failed),
                ("unsupported_metrics", skipped),
            ),
        )
    )


def collect_selectors(helper, ew, session, tenant, index, stanza, window, now_ms, text):
    """Write Metrics API v2 selectors as dynatrace:metrics_v2 events at 1-minute resolution."""
    key = f"{stanza}_grail_selectors_end"
    windows = grail_metrics.plan_windows(now_ms, helper.get_check_point(key), window)
    if not windows:
        return
    start, end = windows[0][0], windows[-1][1]
    step = SELECTOR_INTERVAL_MINUTES * grail_metrics.MINUTE_MS
    written = failed = 0
    for selector in parse_metric_selectors_text_area(text):
        try:
            query = grail_metrics.parse_selector(selector)
        except grail_metrics.SelectorError as error:
            failed += 1
            _log_query_error(helper, selector, error)
            continue
        interval = (end - start) // grail_metrics.MINUTE_MS if query.fold else 1
        try:
            records = _run(helper, session, tenant, query, start, end, interval)
        except grail_client.GrailQueryError as error:
            failed += 1
            _log_query_error(helper, selector, error)
            continue
        size = interval * grail_metrics.MINUTE_MS if query.fold else step
        for record, bucket_start, value in grail_metrics.series(records, start, size):
            event = grail_metrics.v2_event(query, record, bucket_start, value, tenant, interval)
            _write(helper, ew, event, bucket_start, index, V2_SOURCETYPE)
            written += 1
    if written or failed < len(parse_metric_selectors_text_area(text)):
        helper.save_check_point(key, end)
    helper.log_info(
        format_message(
            "dynatrace_grail_selectors_summary",
            (
                ("correlation_id", helper.correlation_id),
                ("window_start", start),
                ("window_end", end),
                ("events", written),
                ("failed_selectors", failed),
            ),
        )
    )


if __name__ == "__main__":
    exitcode = ModInputdynatrace_grail_metrics().run(sys.argv)
    sys.exit(exitcode)
