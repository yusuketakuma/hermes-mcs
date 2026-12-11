"""Synthetic loopback checks for the external liveness heartbeat."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

import bounded_http
import health_heartbeat
import mcs_config


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        length = self.headers.get("Content-Length")
        body = self.rfile.read(int(length)) if length else b""
        self.server.requests.append({
            "method": self.command,
            "path": self.path,
            "content_length": length,
            "body": body,
        })
        if self.path.startswith("/redirect"):
            self.send_response(302)
            self.send_header("Location", "/ok")
            self.end_headers()
        elif self.path.startswith("/fail"):
            self.send_response(500)
            self.end_headers()
        else:
            self.send_response(200)
            self.end_headers()

    def log_message(self, _format, *args):
        pass


@pytest.fixture
def heartbeat_server():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    server.daemon_threads = True
    server.requests = []
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address[:2]
    yield SimpleNamespace(url=f"http://{host}:{port}", requests=server.requests)
    server.shutdown()
    server.server_close()
    thread.join(timeout=2)


def test_loopback_success_sends_one_bodyless_get_without_echoing_url(heartbeat_server):
    url = heartbeat_server.url + "/ok?synthetic-secret=1"
    outcome = health_heartbeat.send_configured_heartbeat(
        {"health": {"heartbeat_url": url}})

    assert outcome["state"] == "sent"
    assert heartbeat_server.requests == [{
        "method": "GET", "path": "/ok?synthetic-secret=1",
        "content_length": None, "body": b""}]
    assert "synthetic-secret" not in json.dumps(outcome)
    assert heartbeat_server.url not in json.dumps(outcome)


def test_loopback_http_failure_is_url_free_health_evidence(heartbeat_server):
    outcome = health_heartbeat.send_configured_heartbeat(
        {"health": {"heartbeat_url": heartbeat_server.url + "/fail?secret=1"}})

    assert outcome["state"] == "failed"
    assert outcome["reason"] == "http_status"
    assert "secret" not in json.dumps(outcome)


def test_loopback_redirect_is_refused_and_not_followed(heartbeat_server):
    outcome = health_heartbeat.send_configured_heartbeat(
        {"health": {"heartbeat_url": heartbeat_server.url + "/redirect"}})

    assert outcome["state"] == "failed"
    assert outcome["reason"] == "redirect_refused"
    assert [request["path"] for request in heartbeat_server.requests] == ["/redirect"]


def test_unset_heartbeat_sends_nothing(heartbeat_server):
    assert health_heartbeat.send_configured_heartbeat({}) is None
    assert health_heartbeat.send_configured_heartbeat(
        {"health": {"heartbeat_url": None}}) is None
    assert heartbeat_server.requests == []


@pytest.mark.parametrize(("value", "problem"), [
    ("https://monitor.example/ping", None),
    ("http://127.0.0.1:8080/ping", None),
    ("http://localhost:8080/ping", None),
    ("http://[::1]:8080/ping", None),
    ("http://monitor.example/ping", "http_not_loopback"),
    ("ftp://monitor.example/ping", "scheme_not_allowed"),
    ("not-a-url", "scheme_not_allowed"),
    ("https://user@monitor.example/ping", "credentials_not_allowed"),
    ("https://monitor.example/ping#fragment", "fragment_not_allowed"),
    ("https://monitor.example/ping#", "fragment_not_allowed"),
    (" https://monitor.example/ping", "blank_or_padded"),
    ("https://monitor.example/p ing", "whitespace_or_control"),
    ("https://monitor.example/{bad}", "invalid_url_character"),
    ("https://monitor.example\\ping", "invalid_url_character"),
    ("https://monitor.example:bad/ping", "bad_syntax"),
    ("https://monitor.example:0/ping", "bad_syntax"),
    ("https://bad_host.example/ping", "host_invalid"),
    ("https://monitor.example/%zz", "bad_percent_escape"),
    ("https://xn--r8jz45g.example/ping", None),
    ("https://monitor.example/" + "a" * 2024, None),
    ("https://例え.example/ping", "non_ascii"),
    ("https://monitor.example/" + "a" * 2048, "too_long"),
    ("", "blank_or_padded"),
    (123, "not_string"),
])
def test_heartbeat_url_validation_is_strict(value, problem):
    assert health_heartbeat.heartbeat_url_problem(value) == problem


def test_config_validation_reports_fixed_problem_without_url():
    secret_url = "http://monitor.example/synthetic-secret"
    errors, _warnings = mcs_config.validate_config(
        {"health": {"heartbeat_url": secret_url}})
    heartbeat_errors = [error for error in errors if error.startswith("health.heartbeat_url:")]

    assert len(heartbeat_errors) == 1
    assert "http_not_loopback" in heartbeat_errors[0]
    assert secret_url not in heartbeat_errors[0]
    assert "synthetic-secret" not in heartbeat_errors[0]

    for value in (None, "https://monitor.example/ping?token=1"):
        errors, _warnings = mcs_config.validate_config(
            {"health": {"heartbeat_url": value}})
        assert not [error for error in errors if error.startswith("health.heartbeat_url:")]


def test_configured_target_is_single_destination_interpretation():
    target = health_heartbeat.configured_target(
        {"health": {"heartbeat_url": "https://monitor.example/ping?x=1"}})
    assert target.url == "https://monitor.example/ping?x=1"
    assert target.method == "GET"
    assert target.timeout_s == health_heartbeat.HEARTBEAT_TIMEOUT_S
    assert "synthetic-secret" not in repr(health_heartbeat.HeartbeatTarget(
        "https://monitor.example/synthetic-secret"))

    with pytest.raises(ValueError) as caught:
        health_heartbeat.configured_target(
            {"health": {"heartbeat_url": "ftp://monitor.example/synthetic-secret"}})
    assert str(caught.value) == "heartbeat_url_scheme_not_allowed"
    assert "synthetic-secret" not in str(caught.value)


def test_unauthenticated_external_transport_requires_exact_opt_in(monkeypatch):
    url = "https://monitor.example/ping"

    def forbidden_spawn(*args, **kwargs):
        pytest.fail("parent validation must stop the worker before spawn")

    monkeypatch.setattr(bounded_http.subprocess, "Popen", forbidden_spawn)
    for kwargs in ({}, {"allowed_endpoints": (url,)}, {"allow_unauthenticated": True}):
        with pytest.raises(ValueError):
            bounded_http.bounded_http_request(url, "GET", None, 1, **kwargs)


def test_unauthenticated_external_transport_is_https_get_without_body(monkeypatch):
    url = "https://monitor.example/ping"

    def forbidden_spawn(*args, **kwargs):
        pytest.fail("parent validation must stop the worker before spawn")

    monkeypatch.setattr(bounded_http.subprocess, "Popen", forbidden_spawn)
    for endpoint, method, body in (
            (url, "POST", None), (url, "GET", {"x": 1}),
            ("http://monitor.example/ping", "GET", None)):
        with pytest.raises(ValueError):
            bounded_http.bounded_http_request(
                endpoint, method, body, 1, allowed_endpoints=(endpoint,),
                allow_unauthenticated=True)


def test_worker_endpoint_policy_accepts_only_exact_unauthenticated_opt_in():
    url = "https://monitor.example/ping"
    assert bounded_http._worker_endpoint_allowed(url, [url], None, True)
    assert not bounded_http._worker_endpoint_allowed(url, [], None, True)
    assert not bounded_http._worker_endpoint_allowed(url, [url], None, False)
    assert not bounded_http._worker_endpoint_allowed(
        "https://monitor.example/other", [url], None, True)
    assert bounded_http._worker_endpoint_allowed(url, [url], "synthetic-key", False)
    assert not bounded_http._worker_endpoint_allowed(
        "https://monitor.example/other", [url], "synthetic-key", False)


def test_unauthenticated_external_transport_sends_exact_allowlisted_envelope(monkeypatch):
    url = "https://monitor.example/ping"
    envelopes = []

    class Process:
        returncode = 0

        def communicate(self, input, timeout):
            envelopes.append(json.loads(input.decode("utf-8")))
            return json.dumps(
                {"ok": True, "status": 204, "headers": {}, "body": ""}).encode(), b""

    monkeypatch.setattr(bounded_http.subprocess, "Popen", lambda *args, **kwargs: Process())
    assert bounded_http.bounded_http_request(
        url, "GET", None, 5, api_key=None, allowed_endpoints=(url,),
        allow_unauthenticated=True) == (204, {}, b"")
    assert envelopes[0]["endpoint"] == url
    assert envelopes[0]["api_key"] is None
    assert envelopes[0]["allow_unauthenticated"] is True
    assert envelopes[0]["allowed_endpoints"] == [url]
