"""Minimal Dynatrace Grail Query API client: DQL via query:execute and query:poll."""

import time

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

QUERY_PATH = "/platform/storage/query/v1"
# The API rejects requestTimeoutMilliseconds above 60000 (HTTP 400).
MAX_SYNC_WAIT_MS = 60000
# query:poll waits server-side up to this long for the result (long polling).
POLL_WAIT_SECONDS = 10
FAILED_STATES = frozenset({"FAILED", "CANCELLED", "RESULT_GONE"})


class GrailQueryError(Exception):
    """A Grail query failed, was rejected, or did not finish in time.

    Messages carry the HTTP status and Grail error code only, never response bodies.
    """


def new_session(platform_token, verify=True, proxies=None, user_agent="Splunk_TA_Dynatrace"):
    """Build a session with Bearer auth and bounded retries for 429 and 5xx."""
    retry = Retry(
        total=3,
        backoff_factor=1,
        status_forcelist=(429, 502, 503, 504),
        allowed_methods=None,
        respect_retry_after_header=True,
        raise_on_status=False,
    )
    session = requests.Session()
    session.mount("https://", HTTPAdapter(max_retries=retry))
    session.headers.update(
        {
            "Authorization": f"Bearer {platform_token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": user_agent,
        }
    )
    session.verify = verify
    if proxies:
        session.proxies.update(proxies)
    return session


def _error_code(response):
    try:
        error = response.json().get("error") or {}
        details = error.get("details") or {}
        return details.get("errorType") or error.get("code") or "unknown"
    except ValueError:
        return "unknown"


def _send(session, method, url, deadline, **kwargs):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise GrailQueryError("Grail query timed out")
    try:
        response = session.request(method, url, timeout=(10, remaining), **kwargs)
    except requests.RequestException as exc:
        raise GrailQueryError(f"Grail request failed: {type(exc).__name__}") from None
    if response.status_code >= 400:
        raise GrailQueryError(
            f"Grail API returned HTTP {response.status_code} ({_error_code(response)})"
        )
    return response.json()


def execute_query(session, tenant, query, max_records=100000, timeout_seconds=300):
    """Run a DQL query to completion and return (records, metadata).

    tenant is the platform URL, for example https://<environment-id>.apps.dynatrace.com.
    timeout_seconds bounds the request and all polling. Raises GrailQueryError on HTTP
    errors, failed or cancelled queries, and timeouts.
    """
    deadline = time.monotonic() + timeout_seconds
    body = {
        "query": query,
        "requestTimeoutMilliseconds": min(timeout_seconds * 1000, MAX_SYNC_WAIT_MS),
        "maxResultRecords": max_records,
    }
    data = _send(session, "POST", tenant + QUERY_PATH + "/query:execute", deadline, json=body)
    request_token = data.get("requestToken")
    try:
        while data.get("state") != "SUCCEEDED":
            state = data.get("state")
            if state in FAILED_STATES:
                raise GrailQueryError(f"Grail query {state}")
            if not request_token:
                raise GrailQueryError("Grail query returned no result or request token")
            if time.monotonic() >= deadline:
                raise GrailQueryError("Grail query timed out")
            wait_ms = int(max(0, min(deadline - time.monotonic(), POLL_WAIT_SECONDS)) * 1000)
            data = _send(
                session,
                "GET",
                tenant + QUERY_PATH + "/query:poll",
                deadline,
                params={"request-token": request_token, "request-timeout-milliseconds": wait_ms},
            )
    except GrailQueryError:
        if request_token:
            _cancel(session, tenant, request_token)
        raise
    result = data.get("result") or {}
    return result.get("records") or [], result.get("metadata") or {}


def _cancel(session, tenant, request_token):
    try:
        session.post(
            tenant + QUERY_PATH + "/query:cancel",
            params={"request-token": request_token},
            timeout=10,
        )
    except requests.RequestException:
        pass
