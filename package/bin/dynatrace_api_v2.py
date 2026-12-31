import json
import os
import sys
import time
import uuid

import import_declare_test  # noqa: F401 - load the add-on's bundled libraries first
from splunklib import modularinput as smi
from splunktaucclib.modinput_wrapper import base_modinput as base_mi

import util
from dynatrace_entity_selectors import (
    ENTITY_SELECTOR_FIELD,
    get_selected_entity_types,
)
from util import Endpoint
from dynatrace_entity_plan import CONFIG_DEFAULTS, PREFIX, CollectionError, policy_from_values
from dynatrace_entity_transport import HttpTransport, snapshot_transport
from dynatrace_entity_collector import EntityCollector
from dynatrace_entity_telemetry import EntityDetailsTelemetry, parse_schedule_seconds
from dynatrace_types import APIToken, CollectionInterval, Tenant

bin_dir = os.path.basename(__file__)


def optional_input(helper, name):
    try:
        return helper.get_arg(name)
    except (AttributeError, KeyError):
        return None


def write_entity_records(helper, ew, records, index, on_written, on_stage=None, diagnostics=False):
    for record in records:
        if on_stage:
            on_stage("serialize", record.get("type"))
        started = time.perf_counter() if diagnostics else 0.0
        serialized = json.dumps(record, sort_keys=True)
        serialized_at = time.perf_counter() if diagnostics else 0.0
        if on_stage:
            on_stage("event_create", record.get("type"))
        event = helper.new_event(
            data=serialized,
            time=None,
            host=None,
            index=index,
            source=None,
            sourcetype="dynatrace:entity_details",
            done=True,
            unbroken=True,
        )
        created_at = time.perf_counter() if diagnostics else 0.0
        if on_stage:
            on_stage("event_write", record.get("type"))
        ew.write_event(event)
        written_at = time.perf_counter() if diagnostics else 0.0
        on_written(
            record.get("type"),
            len(serialized.encode("utf-8")),
            (serialized_at - started) * 1000,
            (created_at - serialized_at) * 1000,
            (written_at - created_at) * 1000,
        )


def collect_entity_details(
    helper, ew, tenant, token, time_start, entity_types, verify, index, lookback_minutes
):
    policy = policy_from_values(
        {PREFIX + name: optional_input(helper, PREFIX + name) for name, _ in CONFIG_DEFAULTS}
    )
    schedule = parse_schedule_seconds(optional_input(helper, "interval"))
    if policy.mode == "legacy_serial":
        telemetry = EntityDetailsTelemetry(
            helper,
            helper.correlation_id,
            entity_types,
            schedule,
            lookback_minutes,
            diagnostics=policy.diagnostics,
        )
        telemetry.start()
        try:
            records = util.execute_session(
                (Endpoint.ENTITIES, Endpoint.ENTITY),
                tenant,
                token,
                {"time": time_start},
                extra_params=entity_types,
                verify=verify,
                opt_helper=helper,
                entity_telemetry=telemetry,
            )
            write_entity_records(
                helper,
                ew,
                records,
                index,
                telemetry.record_event,
                telemetry.enter_stage,
                policy.diagnostics,
            )
        except Exception:
            telemetry.record_processing_error(
                "event_write", None, CollectionError("collection_failure")
            )
            raise CollectionError("collection_failure") from None
        finally:
            telemetry.finish()
        return
    # Helpers/configuration/certificate resolution never run on worker threads.
    proxy = helper._get_proxy_uri()
    config = snapshot_transport(
        tenant,
        token,
        verify,
        {"http": proxy, "https": proxy} if proxy else {},
        version_header=util.prepare_dynatrace_headers(token)["version"],
    )
    transport = HttpTransport(config, policy)
    with EntityCollector(
        transport, policy, entity_types, time_start, helper, helper.correlation_id, schedule
    ) as collector:
        try:
            write_entity_records(
                helper,
                ew,
                collector.records(),
                index,
                collector.telemetry.written,
                collector.telemetry.enter_stage,
                policy.diagnostics,
            )
        except CollectionError:
            raise
        except Exception:
            helper.log_error("event=dynatrace_entity_details_failure code=writer_failure")
            raise CollectionError("writer_failure") from None


class ModInputdynatrace_api_v2(base_mi.BaseModInput):
    def __init__(self):
        use_single_instance = False
        self.correlation_id = uuid.uuid4()
        super().__init__("splunk_ta_dynatrace", "dynatrace_api_v2", use_single_instance)
        self.global_checkbox_fields = None

    def get_scheme(self):
        """overloaded splunklib modularinput method"""
        scheme = super().get_scheme()
        scheme.title = "Dynatrace API v2"
        scheme.description = "Go to the add-on's configuration UI and configure modular inputs under the Inputs menu."
        scheme.use_external_validation = True
        scheme.streaming_mode_xml = True

        scheme.add_argument(
            smi.Argument("name", title="Name", description="", required_on_create=True)
        )

        """
        For customized inputs, hard code the arguments here to hide argument detail from users.
        For other input types, arguments should be get from input_module. Defining new input types could be easier.
        """
        scheme.add_argument(
            smi.Argument(
                "dynatrace_account",
                title="Dynatrace Account",
                description="",
                required_on_create=True,
                required_on_edit=False,
            )
        )

        scheme.add_argument(
            smi.Argument(
                "dynatrace_collection_interval",
                title="Dynatrace Collection Interval",
                description="Relative timeframe passed to Dynatrace API. Timeframe of data to be collected at each polling interval.",
                required_on_create=True,
                required_on_edit=False,
            )
        )

        scheme.add_argument(
            smi.Argument(
                "dynatrace_apiv2_endpoint",
                title="Dynatrace API Endpoint",
                description="Dynatrace API endpoint to be used for data collection.",
                required_on_create=True,
                required_on_edit=False,
            )
        )

        scheme.add_argument(
            smi.Argument(
                ENTITY_SELECTOR_FIELD,
                title="Dynatrace Entities",
                description="Select one or more Dynatrace entity types.",
                required_on_create=False,
                required_on_edit=False,
            )
        )

        for name, _ in CONFIG_DEFAULTS:
            scheme.add_argument(
                smi.Argument(
                    PREFIX + name,
                    title="Entity Details " + name,
                    description="Opt-in Entity Details scaling; legacy_serial is the default.",
                    required_on_create=False,
                    required_on_edit=False,
                )
            )
        return scheme

    def get_app_name(self):
        return "Splunk_TA_Dynatrace"

    def validate_input(helper, definition):
        values = definition.parameters
        if values.get("dynatrace_apiv2_endpoint", "").replace(" ", "") == "ENTITIES,ENTITY":
            policy_from_values(values)

    def collect_events(helper, ew):
        dynatrace_account_input = helper.get_arg("dynatrace_account")
        dynatrace_tenant_input = dynatrace_account_input["username"]
        opt_dynatrace_tenant: Tenant = util.parse_url(dynatrace_tenant_input)
        opt_dynatrace_api_token: APIToken = dynatrace_account_input["password"]

        endpoint_string = helper.get_arg("dynatrace_apiv2_endpoint")
        if "," in endpoint_string:
            endpoint = tuple(
                Endpoint.get_endpoint(val.strip()) for val in endpoint_string.split(",")
            )
            helper.log_info(f"endpoint: {endpoint}")
        else:
            endpoint: Endpoint = Endpoint.get_endpoint(endpoint_string)

        opt_dynatrace_collection_interval_minutes: CollectionInterval = CollectionInterval(
            int(helper.get_arg("dynatrace_collection_interval"))
        )
        opt_ssl_certificate_verification = util.get_ssl_certificate_verification(helper)
        index = helper.get_arg("index")

        time_start = util.get_from_time(opt_dynatrace_collection_interval_minutes)
        selected_entity_types = get_selected_entity_types(helper)

        is_entity_endpoint = endpoint in (
            Endpoint.ENTITIES,
            (Endpoint.ENTITIES, Endpoint.ENTITY),
        )
        extra_params = (
            selected_entity_types if is_entity_endpoint and selected_entity_types else None
        )

        # TODO - Change synthetic_tests_on_demand to synthetic_executions_on_demand
        # Will also need to change strings in the apiv2.py file and the util.py selectors and enpoints
        sourcetype_mapping = {
            Endpoint.ENTITIES: "dynatrace:entity",
            (Endpoint.ENTITIES, Endpoint.ENTITY): "dynatrace:entity_details",
            Endpoint.EVENTS: "dynatrace:event",
            Endpoint.PROBLEMS: "dynatrace:problem",
            (Endpoint.PROBLEMS, Endpoint.PROBLEM): "dynatrace:problem_details",
            Endpoint.SYNTHETIC_LOCATIONS: "dynatrace:synthetic_location",
            Endpoint.SYNTHETIC_MONITORS_HTTP: "dynatrace:synthetic_monitor",
            Endpoint.SYNTHETIC_TESTS_ON_DEMAND: "dynatrace:on_demand_execution",
            (
                Endpoint.SYNTHETIC_MONITORS_HTTP,
                Endpoint.SYNTHETIC_MONITOR_HTTP,
            ): "dynatrace:synthetic_monitor_details",
            (
                Endpoint.SYNTHETIC_MONITORS_HTTP,
                Endpoint.SYNTHETIC_MONITOR_ENTITY_V2,
            ): "dynatrace:synthetic_monitor_entity_details",
        }

        sourcetype = sourcetype_mapping.get(endpoint, None)
        helper.log_debug(f"sourcetype: {sourcetype}")

        params = {"time": time_start}
        if endpoint == (Endpoint.ENTITIES, Endpoint.ENTITY):
            return collect_entity_details(
                helper,
                ew,
                opt_dynatrace_tenant,
                opt_dynatrace_api_token,
                time_start,
                extra_params or list(Endpoint.ENTITIES.extra_params),
                opt_ssl_certificate_verification,
                index,
                int(opt_dynatrace_collection_interval_minutes),
            )
        helper.log_info(
            f"correlation_id: {helper.correlation_id}, executing session for endpoint: {endpoint}"
        )
        dynatrace_data = util.execute_session(
            endpoint,
            opt_dynatrace_tenant,
            opt_dynatrace_api_token,
            params,
            extra_params=extra_params,
            verify=opt_ssl_certificate_verification,
            opt_helper=helper,
        )

        helper.log_debug(
            f"dynatrace_collection_interval: {opt_dynatrace_collection_interval_minutes}"
        )

        counter = 0
        if dynatrace_data:
            for record in dynatrace_data:
                serialized = json.dumps(record, sort_keys=True)
                event = helper.new_event(
                    data=serialized,
                    host=None,
                    index=index,
                    source=None,
                    sourcetype=sourcetype,
                    done=True,
                    unbroken=True,
                )
                ew.write_event(event)
                counter += 1
        else:
            helper.log_warning(f"No data returned from Dynatrace API for endpoint: {endpoint}")

        helper.log_info(
            f"correlation_id: {helper.correlation_id}, {counter} events written to index: {index}"
        )

    def get_account_fields(self):
        account_fields = []
        account_fields.append("dynatrace_account")
        return account_fields

    def get_checkbox_fields(self):
        checkbox_fields = []
        checkbox_fields.append("ssl_certificate_verification")
        return checkbox_fields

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


if __name__ == "__main__":
    exitcode = ModInputdynatrace_api_v2().run(sys.argv)
    sys.exit(exitcode)
