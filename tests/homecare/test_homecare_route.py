"""Route settings and transport checks with synthetic temp files and a stub opener only; nothing is sent."""
import json
import os
import urllib.request

import pytest

import homecare_route as route

SETTINGS = {"openrouteservice_key": "synthetic-key-0000", "origin_address": "合成市1-1", "depart_time": "09:00"}


def _private(tmp_path, name="route.json"):
    path = tmp_path / name
    path.write_text(json.dumps(SETTINGS))
    path.chmod(0o600)
    return path


def test_route_settings_read_a_private_regular_file(tmp_path):
    settings = route.RouteSettings(_private(tmp_path))
    assert (settings.key, settings.origin, settings.depart) == ("synthetic-key-0000", "合成市1-1", 9 * 3600)


def test_route_settings_refuse_a_symlink_to_a_private_file(tmp_path):
    link = tmp_path / "link.json"
    link.symlink_to(_private(tmp_path))
    with pytest.raises(OSError):
        route.RouteSettings(link)


def test_route_settings_missing_file_stays_an_oserror(tmp_path):
    with pytest.raises(FileNotFoundError):
        route.RouteSettings(tmp_path / "absent.json")


def test_route_settings_refuse_a_readable_or_non_regular_file(tmp_path):
    path = _private(tmp_path)
    path.chmod(0o640)
    with pytest.raises(SystemExit, match="chmod 600"):
        route.RouteSettings(path)
    fifo = tmp_path / "route.fifo"
    os.mkfifo(fifo, 0o600)
    with pytest.raises(SystemExit, match="chmod 600"):
        route.RouteSettings(fifo)


def test_route_settings_refuse_an_oversized_file(tmp_path):
    path = _private(tmp_path)
    path.write_text(json.dumps({**SETTINGS, "padding": "x" * route._SETTINGS_LIMIT}))
    with pytest.raises(SystemExit, match="too large"):
        route.RouteSettings(path)


@pytest.mark.parametrize("url", [
    "http://api.openrouteservice.org/x",
    "https://api.openrouteservice.org:8080/x",
    "https://msearch.gsi.go.jp:80/x",
    "https://api.openrouteservice.org:notaport/x",
    "https://example.invalid/x",
])
def test_route_transport_refuses_before_opening(monkeypatch, url):
    opened = []
    monkeypatch.setattr(route, "no_proxy_opener", lambda *handlers: opened.append(handlers))
    with pytest.raises(ValueError, match="route_failed"):
        route._fetch(urllib.request.Request(url))
    assert opened == []


@pytest.mark.parametrize("url", [route.OPTIMIZE_URL, f"{route.GEOCODE_URL}?q=x",
                                 "https://api.openrouteservice.org:443/optimization"])
def test_route_transport_opens_https_to_the_fixed_hosts(monkeypatch, url):
    opened = []

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self, limit):
            return b'{"ok": true}'

    class Opener:
        def open(self, request, timeout):
            opened.append((request.full_url, timeout))
            return Response()

    monkeypatch.setattr(route, "no_proxy_opener", lambda *handlers: Opener())
    assert route._fetch(urllib.request.Request(url)) == {"ok": True}
    assert opened == [(url, route._TIMEOUT)]
