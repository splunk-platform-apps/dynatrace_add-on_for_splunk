import os
from configparser import ConfigParser
from datetime import datetime, timedelta, timezone
from typing import Any, List, Optional, Tuple, Union
import urllib3
from pathlib import Path
import math
import requests
from enum import Enum
from dataclasses import dataclass
from requests import Response, Request, PreparedRequest, Session
import time
from dynatrace_types import (
    CollectionInterval, Entity, MetricData, MetricDescriptor, MetricDescriptorCollection,
    Params, PathParam, Problem, ResponseSelector, StartTime, Tenant, URL, WrittenSinceParam,
)

import json
import certifi
from string import Formatter
from dynatrace_entity_request import (
    entity_type_from_selector,
    request_kind_from_endpoint_name,
)
from dynatrace_entity_telemetry import (
    EntityDetailsTelemetry,
    REQUEST_DESCRIPTOR,
    REQUEST_DETAIL,
    normalize_entity_type,
    format_message,
    response_status,
    safe_api_error_message,
)

__author__ = "David Connett"
__maintainer__ = "David Connett"
__email__ = "dconnett@splunk.com"
__status__ = "Development"
__license__ = "Splunk General Terms"


def _app_version():
    # UCC writes the selected build version to the packaged launcher stanza.
    config = ConfigParser(interpolation=None)
    config.read(Path(__file__).resolve().parents[1] / "default" / "app.conf", encoding="utf-8")
    return config.get("launcher", "version", fallback="unknown")


__version__ = _app_version()


@dataclass
class EndpointInfo:
    url: URL
    selector: ResponseSelector
    params: Optional[Params]
    url_path_param: Optional[PathParam]
    extra_params: Optional[List[str]] = None


class Endpoint(Enum):
    METRICS = EndpointInfo(
        URL("/api/v2/metrics"),
        ResponseSelector("metrics"),
        Params({"writtenSince": "{time}", "fields": "unit,aggregationTypes"}),
        None,
    )
    METRICS_QUERY = EndpointInfo(
        URL("/api/v2/metrics/query"),
        ResponseSelector("result"),
        Params({"from": "{time}", "metricSelector": "{metricSelector}"}),
        None,
    )
    METRIC_DESCRIPTORS = EndpointInfo(
        URL("/api/v2/metrics/{metricKey}"),
        ResponseSelector("metricId"),
        None,
        PathParam("metricKey"),
    )
    ENTITIES = EndpointInfo(
        URL("/api/v2/entities"),
        ResponseSelector("entities"),
        Params({"entitySelector": 'type("{entitySelector}")', "from": "{time}"}),
        None,
        [
            "HOST",
            "PROCESS_GROUP_INSTANCE",
            "PROCESS_GROUP",
            "APPLICATION",
            "SERVICE",
            "SYNTHETIC_TEST",
            "SYNTHETIC_TEST_STEP",
            "KUBERNETES_CLUSTER",
            "KUBERNETES_NODE",
            "CLOUD_APPLICATION_NAMESPACE",
            "CLOUD_APPLICATION",
            "CLOUD_APPLICATION_INSTANCE",
            "CONTAINER_GROUP_INSTANCE",
        ],
    )
    ENTITY = EndpointInfo(
        URL("/api/v2/entities/{entityId}"),
        ResponseSelector("entityId"),
        Params({"from": "{time}"}),
        PathParam("entityId"),
    )
    ENTITY_TYPES = EndpointInfo(
        URL("/api/v2/entityTypes/{entityType}"), None, None, PathParam("entityType")
    )
    ENTITY_TYPES_LIST = EndpointInfo(
        URL("/api/v2/entityTypes"),
        ResponseSelector("types"),
        None,
        None,
    )
    PROBLEM = EndpointInfo(
        URL("/api/v2/problems/{problemId}"),
        ResponseSelector("problemId"),
        None,
        PathParam("problemId"),
    )
    PROBLEMS = EndpointInfo(
        URL("/api/v2/problems"),
        ResponseSelector("problems"),
        Params({"from": "{time}"}),
        None,
    )
    EVENTS = EndpointInfo(
        URL("/api/v2/events"),
        ResponseSelector("events"),
        Params({"from": "{time}"}),
        None,
    )
    SYNTHETIC_LOCATIONS = EndpointInfo(
        URL("/api/v2/synthetic/locations"), ResponseSelector("locations"), None, None
    )
    SYNTHETIC_TESTS_ON_DEMAND = EndpointInfo(
        URL("/api/v2/synthetic/executions"),
        ResponseSelector("executions"),
        Params({"schedulingFrom": "{time}"}),
        None,
    )
    SYNTHETIC_TEST_ON_DEMAND = EndpointInfo(
        URL("/api/v2/synthetic/executions/{executionId}/fullReport"),
        ResponseSelector("entityId"),
        None,
        PathParam("executionId"),
    )
    SYNTHETIC_MONITORS_HTTP = EndpointInfo(
        URL("/api/v1/synthetic/monitors"), ResponseSelector("monitors"), None, None
    )
    SYNTHETIC_MONITOR_HTTP = EndpointInfo(
        URL("/api/v1/synthetic/monitors/{entityId}"),
        ResponseSelector("entityId"),
        None,
        PathParam("entityId"),
    )
    SYNTHETIC_MONITOR_HTTP_V2 = EndpointInfo(
        URL("/api/v2/synthetic/execution/{monitorId}"),
        ResponseSelector("monitorId"),
        None,
        PathParam("monitorId"),
        ["SUCCESS", "FAILED"],
    )
    # This is a hack because SYNTHETIC_MONITORS_HTTP returns entityIds and others return monitorIds
    SYNTHETIC_MONITOR_ENTITY_V2 = EndpointInfo(
        URL("/api/v2/synthetic/execution/{entityId}"),
        ResponseSelector("entityId"),
        None,
        PathParam("entityId"),
        ["SUCCESS", "FAILED"],
    )
    SYNTHETIC_TESTS_RESULTS = EndpointInfo(
        URL("/api/v2/synthetic/tests/results"), ResponseSelector("results"), None, None
    )

    @property
    def url(self):
        return self.value.url if isinstance(self.value, EndpointInfo) else self.value

    @property
    def selector(self):
        return self.value.selector if isinstance(self.value, EndpointInfo) else None

    @property
    def params(self):
        return self.value.params if isinstance(self.value, EndpointInfo) else None

    @property
    def url_path_param(self):
        return (
            self.value.url_path_param if isinstance(self.value, EndpointInfo) else None
        )

    @property
    def extra_params(self):
        return self.value.extra_params

    @classmethod
    def get_endpoint(cls, endpoint_value):
        try:
            return cls[endpoint_value]
        except KeyError:
            return None


def parse_url(url):
    if not url.startswith("https://"):
        if url.startswith("http://"):
            return url.replace("http://", "https://")
        else:
            return "https://" + url
    return url


def default_time() -> WrittenSinceParam:
    written_since = (datetime.now(timezone.utc) - timedelta(minutes=1)).timestamp()
    return WrittenSinceParam({"written_since": str(written_since)})


def get_from_time(minutes: CollectionInterval = 60) -> int:
    """Return epoch milliseconds without applying the collector's local UTC offset."""
    start = datetime.now(timezone.utc) - timedelta(minutes=minutes)
    return math.floor(start.timestamp() * 1000)


def calculate_utc_start_timestamp(minutes: int = 60) -> StartTime:
    return StartTime(get_from_time(minutes))


def get_from_time_utc(minutes: int = 60) -> int:
    return calculate_utc_start_timestamp(minutes)


def find_format_key(value: str) -> Optional[str]:
    """Find the key to be formatted from a given string value."""
    format_keys = [tup[1] for tup in Formatter().parse(value) if tup[1] is not None]
    return format_keys[0] if format_keys else None


def get_formatted_key_value_pair(
    key: str, value: str, params: Params
) -> Tuple[str, Any]:
    """Return the key-value pair after formatting."""
    replaced_key = find_format_key(value)
    if replaced_key and replaced_key in params:
        formatted_value = value.format(**{replaced_key: params[replaced_key]})
        return key, formatted_value
    return key, value


def format_url_and_pop_path_params(
    endpoint: Endpoint, url: URL, params: Params
) -> Tuple[URL, Params]:
    """Format the URL and pop the URL Path parameter from the params dictionary."""
    if endpoint.url_path_param:
        endpoint_path_key = endpoint.url_path_param
        if endpoint_path_key in params:
            formatted_url = URL(
                url.format(**{endpoint_path_key: params[endpoint_path_key]})
            )
            new_params = Params(
                {k: v for k, v in params.items() if k != endpoint_path_key}
            )
            return formatted_url, new_params
    return url, params


def format_params(endpoint: Endpoint, params: Params) -> Params:
    """Format and inject parameters according to the Endpoint Enum.
    Injects default parameters from V2Endpoints Enum,
                Params Input: {}
                -> {'fields': 'unit,aggregationTypes'} for METRICS,
    Formats default parameters from V2Endpoints Enum (if it exists)
                Params Input: {'entitySelector': 'HOST'}
                V2Endpoint Input: {'entitySelector': 'type(\"{entitySelector}\")'}
                -> {'entitySelector': 'type('HOST')'},
    Renames parameters with the same meaning from the V2Endpoints Enum,
                Params Input: {'time': 1234}
                V2Endpoints Input: {'writtenSince': '{time}'}
                 -> {'writtenSince': '1234'}

    Why? Different API endpoints need specific inputs, but many are actually the same data and just need to be renamed,
    or some endpoints always need the same inputs all the time.

    Cleaner idea: defining functions or classes for each endpoint would probably be a better idea,
    but this design was chosen because of the evolution of the code over time. This is a hack, but it works... for now.

    Important to know:
        1. If you pass a parameter that changes names, the old one will be removed {time} -> {writtenSince}
        2. Parameters that have a format string will be formatted with the input params of the same key name
            {'entitySelector': 'HOST'}
            {'entitySelector': 'type(\"{entitySelector}\")'}
                -> {'entitySelector': 'type(\"HOST\")'}

    """
    formatted_params = params.copy()
    if endpoint.params:
        for key, value in endpoint.params.items():
            # If the value contains a format string
            if "{" in value:
                format_key = find_format_key(value)
                if format_key and format_key in formatted_params:
                    new_key, new_value = get_formatted_key_value_pair(
                        key, value, formatted_params
                    )
                    formatted_params[new_key] = new_value
                    # If the key has changed, remove the original key
                    if new_key != key:
                        formatted_params.pop(key)
                    # If the formatted value uses a parameter, consume that parameter
                    if format_key != key:
                        formatted_params.pop(format_key)
            else:
                formatted_params[key] = value
    return Params(formatted_params)


def build_url(endpoint: Endpoint, tenant: Tenant, params: Params) -> URL:
    url = URL(tenant + endpoint.url)
    url, params = format_url_and_pop_path_params(endpoint, url, params)
    return URL(url)


def prepare_dynatrace_headers(api_token, extra_headers=None):
    headers = {
        "Authorization": f"Api-Token {api_token}",
        "version": f"Splunk_TA_Dynatrace {__version__}",
    }
    return {**headers, **extra_headers} if extra_headers else headers


def legacy_get(helper, url, headers, verify, parameters=None):
    """Keep the UCC proxy/TLS settings and never log request or response content."""
    try:
        response = helper.send_http_request(
            url, "GET", headers=headers, parameters=parameters, verify=verify, use_proxy=True
        )
        response.raise_for_status()
        return response
    except requests.RequestException as error:
        message = format_message("dynatrace_api_error", (
            ("correlation_id", helper.correlation_id),
            ("http_status", response_status(error.response)),
            ("exception_class", type(error).__name__),
        ))
        # A transport failure aborts this poll; HTTP errors affect just this request.
        if not isinstance(error, requests.HTTPError):
            raise requests.RequestException(message) from None
        helper.log_error(message)
        return None


def prepare_dynatrace_params(base_url, endpoint: Endpoint, params, extra_params=None):
    """Prepare a Dynatrace request for the given endpoint and parameters.
    Params that are expected:
        time

    """
    endpoint_url = endpoint.url
    url = base_url + endpoint_url
    url, prepared_params = format_url_and_pop_path_params(endpoint, url, params)

    if endpoint == Endpoint.ENTITIES and extra_params:
        for entity_type in extra_params:
            prepared_params["entitySelector"] = entity_type
            yield url, format_params(endpoint, prepared_params), endpoint
    elif endpoint == Endpoint.METRICS_QUERY and extra_params:
        for metric_selector in extra_params:
            prepared_params["metricSelector"] = metric_selector
            yield url, format_params(endpoint, prepared_params), endpoint
    elif endpoint == Endpoint.METRICS and extra_params:
        # {'metricSelector': 'builtin:host.cpu.usage:merge(0):avg, metricselector2, etc...'}
        prepared_params["metricSelector"] = ",".join(extra_params)
        yield url, format_params(endpoint, prepared_params), endpoint
    elif endpoint in (Endpoint.SYNTHETIC_MONITOR_HTTP_V2, Endpoint.SYNTHETIC_MONITOR_ENTITY_V2):
        for result_type in endpoint.extra_params:
            yield url + "/" + result_type, format_params(endpoint, prepared_params), endpoint
    else:
        yield url, format_params(endpoint, prepared_params), endpoint


def prepare_dynatrace_request(session: Session, url: URL, params: Params):
    session.url = url
    session.params = params
    return session.prepare_request(Request("GET", url, params=params))


def execute_session(
    endpoints: Union[Endpoint, Tuple[Endpoint, Endpoint]],
    tenant,
    api_token,
    params,
    extra_params=None,
    proxy_uri=None,
    verify=None,
    opt_helper=None,
    entity_telemetry: Optional[EntityDetailsTelemetry] = None,
):
    params = Params(params)

    with requests.Session() as session:
        session.headers.update(prepare_dynatrace_headers(api_token))

        main_endpoint, detail_endpoints = parse_endpoints(endpoints)
        extra_params = (
            main_endpoint.extra_params
            if main_endpoint.extra_params and extra_params is None
            else extra_params
        )
        prepared_params_list = prepare_dynatrace_params(
            tenant, main_endpoint, params, extra_params
        )

        counter = initialize_counter()
        for result in get_dynatrace_data(
            session,
            prepared_params_list,
            opt_helper,
            proxy_uri=proxy_uri,
            verify=verify,
            entity_telemetry=entity_telemetry,
        ):
            counter["session_loop_count"] += 1
            if not detail_endpoints:
                yield from process_main_results(result, counter)
            else:
                yield from process_detail_endpoints(
                    result,
                    detail_endpoints,
                    tenant,
                    extra_params,
                    counter,
                    session,
                    opt_helper=opt_helper,
                    proxy_uri=proxy_uri,
                    verify=verify,
                    entity_telemetry=entity_telemetry,
                )
        if entity_telemetry is None:
            log_counters(opt_helper, counter)


def parse_endpoints(endpoints):
    if isinstance(endpoints, tuple):
        return endpoints[0], endpoints[1:]
    return endpoints, []


def initialize_counter():
    return {
        "session_loop_count": 0,
        "item_count": 0,
        "result_count": 0,
        "detail_count": 0,
        "item_size": 0,
        "result_size": 0,
        "detail_size": 0,
    }


def process_main_results(result, counter):
    if isinstance(result, list):
        for item in result:
            counter["item_count"] += 1
            counter["item_size"] += len(json.dumps(item))
            yield item
    else:
        counter["result_count"] += 1
        counter["result_size"] += len(json.dumps(result))
        yield result


def process_detail_endpoints(
    result,
    detail_endpoints,
    tenant,
    extra_params,
    counter,
    session,
    opt_helper=None,
    proxy_uri=None,
    verify=None,
    entity_telemetry: Optional[EntityDetailsTelemetry] = None,
):
    if result:
        page_entity_type = (
            result[0].get("type") if isinstance(result[0], dict) else None
        )
        entity_properties, url_entity_property_params_string = (
            get_entity_properties_if_needed(
                detail_endpoints,
                result,
                tenant,
                extra_params,
                session,
                opt_helper=opt_helper,
                proxy_uri=proxy_uri,
                verify=verify,
                entity_telemetry=entity_telemetry,
                entity_type=page_entity_type,
            )
        )
        for record in result:
            counter["detail_count"] += 1
            counter["detail_size"] += len(json.dumps(record))
            record_entity_type = (
                record.get("type") if isinstance(record, dict) else page_entity_type
            )
            if entity_telemetry is not None:
                entity_telemetry.record_detail_attempt(record_entity_type)
            try:
                id = record[detail_endpoints[0].selector]
            except Exception as error:
                if entity_telemetry is not None:
                    entity_telemetry.record_processing_error(
                        REQUEST_DETAIL, record_entity_type, error
                    )
                raise
            params = Params(
                {"time": get_from_time(), detail_endpoints[0].url_path_param: id}
            )
            if url_entity_property_params_string:
                params["url_params"] = url_entity_property_params_string
            prepared_params_list = prepare_dynatrace_params(
                tenant, detail_endpoints[0], params, extra_params
            )
            for details in get_dynatrace_data(
                session,
                prepared_params_list,
                opt_helper,
                proxy_uri=proxy_uri,
                verify=verify,
                entity_telemetry=entity_telemetry,
                entity_type=record_entity_type,
            ):
                yield details


def get_entity_properties_if_needed(
    detail_endpoints,
    result,
    tenant,
    extra_params,
    session,
    opt_helper=None,
    proxy_uri=None,
    verify=None,
    entity_telemetry: Optional[EntityDetailsTelemetry] = None,
    entity_type=None,
):
    entity_properties = []
    url_entity_property_params_string = None
    if detail_endpoints[0] == Endpoint.ENTITY and result[0].get("type"):
        prepared_params_list = prepare_dynatrace_params(
            tenant,
            Endpoint.ENTITY_TYPES,
            {"entityType": result[0].get("type")},
            extra_params,
        )
        try:
            for details in get_dynatrace_data(
                session,
                prepared_params_list,
                opt_helper,
                proxy_uri=proxy_uri,
                verify=verify,
                entity_telemetry=entity_telemetry,
                entity_type=entity_type,
            ):
                entity_properties.append(details["properties"])
            flattened_properties = entity_properties[0]
        except Exception as error:
            if entity_telemetry is not None:
                entity_telemetry.record_processing_error(
                    REQUEST_DESCRIPTOR, entity_type, error
                )
            raise
        url_entity_property_params = [
            f'+properties.{prop["id"]}' for prop in flattened_properties
        ]
        url_entity_property_params_string = "fields=" + ",".join(
            url_entity_property_params
        )
    return entity_properties, url_entity_property_params_string


def log_counters(opt_helper, counter):
    if opt_helper:
        opt_helper.log_info(
            f"correlation_id: {opt_helper.correlation_id}, session_counters: {counter}"
        )


def list_dynatrace_entity_types(
    tenant,
    api_token,
    proxy_uri=None,
    verify=None,
    opt_helper=None,
):
    entity_types = []
    seen_entity_types = set()
    for item in execute_session(
        Endpoint.ENTITY_TYPES_LIST,
        tenant,
        api_token,
        {"pageSize": 500},
        proxy_uri=proxy_uri,
        verify=verify,
        opt_helper=opt_helper,
    ):
        entity_type = item.get("type") if isinstance(item, dict) else None
        if entity_type and entity_type not in seen_entity_types:
            seen_entity_types.add(entity_type)
            entity_types.append(entity_type)
    return entity_types


def get_dynatrace_data(
    session: Session,
    prepared_params_list,
    opt_helper=None,
    proxy_uri=None,
    verify=None,
    entity_telemetry: Optional[EntityDetailsTelemetry] = None,
    entity_type=None,
):
    for url, params, endpoint in prepared_params_list:

        request_entity_type = entity_type
        if endpoint == Endpoint.ENTITIES:
            request_entity_type = (
                entity_type_from_selector(params.get("entitySelector"))
                or request_entity_type
            )

        prepared_request = prepare_dynatrace_request(session, url, params)
        effective_proxy_uri = proxy_uri
        if effective_proxy_uri is None and opt_helper:
            effective_proxy_uri = opt_helper._get_proxy_uri()

        proxies = {}
        if effective_proxy_uri:
            proxies = {"http": effective_proxy_uri, "https": effective_proxy_uri}

        effective_verify = (
            verify if verify is not None else get_ssl_certificate_verification(opt_helper)
        )

        settings = session.merge_environment_settings(
            prepared_request.url,
            proxies,
            None,
            effective_verify,
            None,
        )
        if opt_helper and entity_telemetry is None:
            opt_helper.log_debug(
                "Prepared Dynatrace request: stage={} entity_type={} "
                "proxy_used={} certificate_verification={}".format(
                    request_kind_from_endpoint_name(endpoint.name) or "other",
                    normalize_entity_type(request_entity_type),
                    bool(settings.get("proxies")),
                    bool(effective_verify),
                )
            )

        for response_json in _get_dynatrace_data(
            session,
            prepared_request,
            settings,
            opt_helper,
            entity_telemetry=entity_telemetry,
            request_kind=request_kind_from_endpoint_name(endpoint.name),
            entity_type=request_entity_type,
        ):
            try:
                parsed_response = parse_dynatrace_response(response_json, endpoint)
            except Exception as error:
                if entity_telemetry is not None:
                    entity_telemetry.record_processing_error(
                        request_kind_from_endpoint_name(endpoint.name),
                        request_entity_type,
                        error,
                    )
                raise

            if parsed_response:
                yield parsed_response


def _get_dynatrace_data(
    session,
    prepared_request: PreparedRequest,
    settings: dict,
    opt_helper,
    log_response_body=True,
    entity_telemetry: Optional[EntityDetailsTelemetry] = None,
    request_kind=None,
    entity_type=None,
) -> json:
    while True:
        response = None
        request_started = time.perf_counter() if entity_telemetry is None else 0.0
        try:
            send_request = lambda: session.send(prepared_request, **settings)
            if entity_telemetry is not None and request_kind is not None:
                response: Response = entity_telemetry.send(
                    send_request,
                    request_kind,
                    entity_type,
                )
            else:
                response = send_request()
            response.raise_for_status()  # raise HTTPError if status >=400

            if opt_helper and entity_telemetry is None:
                opt_helper.log_debug(
                    "Dynatrace response: stage={} entity_type={} status={} "
                    "bytes={}".format(
                        request_kind or "other",
                        normalize_entity_type(entity_type),
                        response.status_code,
                        len(response.content),
                    )
                )

            response_json: json = response.json()

            if entity_telemetry is not None and request_kind is not None:
                entity_telemetry.observe_response(
                    request_kind, entity_type, response_json
                )

            if opt_helper:
                # If totalCount is in the response, log it
                if entity_telemetry is None and "totalCount" in response_json:
                    opt_helper.log_info(
                        f"correlation_id: {opt_helper.correlation_id}, "
                        f'dynatrace_response_total_count: {response_json["totalCount"]}'
                    )

            yield response_json

            if (
                "nextPageKey" not in response_json
                or response_json["nextPageKey"] is None
            ):
                break

            # Remove all params except for nextPageKey
            next_url = prepared_request.url.split("?")[0]
            prepared_request.prepare_url(
                next_url, {"nextPageKey": response_json["nextPageKey"]}
            )

        except requests.exceptions.HTTPError as err:
            if opt_helper and entity_telemetry is None:
                status_code = (
                    int(err.response.status_code) if err.response is not None else 0
                )
                size = (
                    len(err.response.content) if err.response is not None else 0
                )
                opt_helper.log_error(
                    safe_api_error_message(
                        opt_helper.correlation_id,
                        request_kind,
                        entity_type,
                        status_code,
                        (time.perf_counter() - request_started) * 1000,
                        size,
                        type(err).__name__,
                    )
                )
            break

        except Exception as e:
            if entity_telemetry is not None and request_kind is not None:
                if response is not None:
                    entity_telemetry.record_processing_error(
                        request_kind, entity_type, e
                    )
            elif opt_helper:
                opt_helper.log_error(
                    safe_api_error_message(
                        opt_helper.correlation_id,
                        request_kind,
                        entity_type,
                        0,
                        (time.perf_counter() - request_started) * 1000,
                        0,
                        type(e).__name__,
                    )
                )
            break


def parse_dynatrace_response(response: json, endpoint: Endpoint):
    selector = endpoint.selector
    # Check if the response has an entityId, if so, return early, this is for entities endpoint
    if endpoint == Endpoint.ENTITIES and isinstance(response, dict):
        return response.get(selector, response)
    # Check if monitorId is a top level key, return immediately if so this is for synthetic endpoint
    elif endpoint == Endpoint.SYNTHETIC_MONITOR_HTTP_V2 and isinstance(response, dict):
        return response
    elif endpoint == Endpoint.METRIC_DESCRIPTORS and isinstance(response, dict):
        return MetricDescriptor(**response)
    elif endpoint == Endpoint.ENTITY and isinstance(response, dict):
        return Entity(**response)
    elif endpoint == Endpoint.PROBLEM and isinstance(response, dict):
        return Problem(**response)
    elif endpoint == Endpoint.METRICS_QUERY and isinstance(response, dict):
        return MetricData(**response)
    elif endpoint == Endpoint.METRICS and isinstance(response, dict):
        return MetricDescriptorCollection(**response)

    parsed_response = response.get(selector)
    return parsed_response if isinstance(parsed_response, list) else response


def write_certificate_to_file(cert_file, certificate, helper=None):
    try:
        with open(cert_file, "w") as f:
            f.write(certificate)
        if helper:
            helper.log_debug("Certificate written successfully")
        return True
    except Exception as e:
        if helper:
            helper.log_error(f"Failed to write certificate: {e}")
        return False


def get_ssl_certificate_verification(helper=None, user_certificate=None):
    local_dir = os.path.abspath(
        os.path.join(Path(__file__).resolve().parent.parent, "local")
    )
    os.makedirs(local_dir, exist_ok=True)
    cert_file = os.path.join(local_dir, "cert.pem")

    user_uploaded_certificate = user_certificate
    if user_uploaded_certificate is None and helper:
        user_uploaded_certificate = helper.get_global_setting("user_certificate")

    # Update the certificate on disk if it doesn't exist or if the user uploaded a new certificate
    if not os.path.isfile(cert_file) or (
        user_uploaded_certificate
        and open(cert_file, "r").read() != user_uploaded_certificate
    ):
        if user_uploaded_certificate:
            if not write_certificate_to_file(
                cert_file, user_uploaded_certificate, helper
            ):
                return cert_file

    return cert_file if os.path.isfile(cert_file) else certifi.where()
