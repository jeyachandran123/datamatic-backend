"""From the data network (where the database tests run), the API's normal port answers but
its private metrics listener is unreachable, and the metrics alias does not even resolve."""

from __future__ import annotations

import json
import socket
import urllib.error
import urllib.request

import pytest

from tests_datamatic import egress_guard
from tests_datamatic.db.conftest import DATABASE_ENV

API_HOST = DATABASE_ENV.get("DATAMATIC_TEST_API_HOST", "api")
METRICS_PORT = 9464
METRICS_ALIAS = "datamatic-api-metrics"


def _get(path: str) -> int:
    url = f"http://{API_HOST}:8000{path}"  # the run's own API, on its private network
    try:
        with urllib.request.urlopen(url, timeout=3) as response:  # noqa: S310
            return int(response.status)
    except urllib.error.HTTPError as exc:
        return int(exc.code)


def test_the_normal_api_port_serves_health_but_never_metrics() -> None:
    statuses = {path: _get(path) for path in ("/health/live", "/health/ready", "/metrics")}
    print("EVIDENCE " + json.dumps({"api_port_from_data_network": statuses}))
    assert statuses == {"/health/live": 200, "/health/ready": 200, "/metrics": 404}


def test_the_metrics_listener_is_unreachable_from_the_data_network() -> None:
    address = socket.getaddrinfo(API_HOST, METRICS_PORT, socket.AF_INET)[0][4]
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.settimeout(2)
        result = probe.connect_ex(address)
    egress_guard.allow_host(METRICS_ALIAS)
    with pytest.raises(socket.gaierror) as unresolved:
        socket.getaddrinfo(METRICS_ALIAS, METRICS_PORT)
    assert "test guard" not in str(unresolved.value), "the real resolver must answer"
    print(
        "EVIDENCE "
        + json.dumps(
            {
                "metrics_connect_from_data_network_errno": result,
                "metrics_alias_resolves_on_data_network": False,
            }
        )
    )
    assert result != 0
