"""Synthetic loopback S3-compatible transport tests; no real cloud access."""
from __future__ import annotations

import base64
import hashlib
import hmac
import re
import socket
import socketserver
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

import backup_evidence
import cloud_s3
import mcs_util
import mcs_test_guard


class _Server(ThreadingHTTPServer):
    daemon_threads = True

    def server_bind(self):
        # The stdlib server_bind reverse-resolves the host and can hang in a
        # hermetic test sandbox. The bound tuple is already the exact loopback.
        socketserver.TCPServer.server_bind(self)


class _S3Stub(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    @property
    def state(self):
        return self.server.state

    def do_PUT(self):
        length = int(self.headers.get("content-length", "0"))
        body = self.rfile.read(length)
        self.state["requests"].append((self.command, self.path, {key.lower(): value for key, value in self.headers.items()}, body))
        if self.state.get("redirect"):
            self.send_response(302)
            self.send_header("location", "https://invalid.test/redirect")
            self.send_header("content-length", "0")
            self.end_headers()
            return
        self.state["objects"][self.path] = body
        self.send_response(200)
        self.send_header("content-length", "0")
        self.end_headers()

    def do_HEAD(self):
        body = self.state["objects"].get(self.path)
        if body is None:
            self.send_response(404)
            self.send_header("content-length", "0")
            self.end_headers()
            return
        self.state["requests"].append((self.command, self.path, {key.lower(): value for key, value in self.headers.items()}, b""))
        self.send_response(200)
        self.send_header("content-length", str(len(body)))
        if not self.state.get("omit_checksum"):
            self.send_header("x-amz-checksum-sha256",
                             base64.b64encode(hashlib.sha256(body).digest()).decode())
        lock_mode = self.state.get("lock_mode", "COMPLIANCE")
        if lock_mode is not None:
            self.send_header("x-amz-object-lock-mode", lock_mode)
        lock_until = self.state.get("lock_until", "2099-01-01T00:00:00Z")
        if lock_until is not None:
            self.send_header("x-amz-object-lock-retain-until-date", lock_until)
        self.end_headers()

    def do_GET(self):
        body = self.state["objects"].get(self.path)
        if body is None:
            self.send_response(404)
            self.send_header("content-length", "0")
            self.end_headers()
            return
        self.state["requests"].append((self.command, self.path, {key.lower(): value for key, value in self.headers.items()}, b""))
        self.send_response(200)
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def _hmac(key: bytes, value: str) -> bytes:
    return hmac.new(key, value.encode(), hashlib.sha256).digest()


def _expected_signature(headers: dict[str, str], method: str, path: str,
                        payload_sha256: str, region: str, secret: str) -> str:
    authorization = headers["authorization"]
    signed_names = re.search(r"SignedHeaders=([^,]+)", authorization).group(1)
    canonical_headers = "".join(
        f"{name}:{headers[_header_name(headers, name)]}\n"
        for name in signed_names.split(";"))
    amz_date = headers["x-amz-date"]
    datestamp = amz_date[:8]
    canonical = "\n".join((method, path, "", canonical_headers,
                           signed_names, payload_sha256))
    digest = hashlib.sha256(canonical.encode()).hexdigest()
    key = _hmac(("AWS4" + secret).encode(), datestamp)
    key = _hmac(key, region)
    key = _hmac(key, "s3")
    key = _hmac(key, "aws4_request")
    return hmac.new(key,
        f"AWS4-HMAC-SHA256\n{amz_date}\n{datestamp}/{region}/s3/aws4_request\n{digest}".encode(),
        hashlib.sha256).hexdigest()


def _header_name(headers: dict[str, str], lower: str) -> str:
    matches = [name for name in headers if name.lower() == lower]
    assert len(matches) == 1
    return matches[0]


def _loopback_socket_guard(monkeypatch):
    originals = {(module, name): value
                 for module, name, value in mcs_test_guard._ORIGINALS}
    original_connect = originals[(socket.socket, "connect")]
    original_connect_ex = originals[(socket.socket, "connect_ex")]

    def loopback_only(address) -> bool:
        try:
            host, _port = address[:2]
            return host in ("127.0.0.1", "localhost", "::1")
        except (TypeError, ValueError):
            return False

    def connect(sock, address):
        if not loopback_only(address):
            raise RuntimeError("external network access is disabled in MCS tests")
        return original_connect(sock, address)

    def connect_ex(sock, address):
        if not loopback_only(address):
            raise RuntimeError("external network access is disabled in MCS tests")
        return original_connect_ex(sock, address)

    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)
    original_create_connection = originals[(socket, "create_connection")]

    def create_connection(address, *args, **kwargs):
        if not loopback_only(address):
            raise RuntimeError("external network access is disabled in MCS tests")
        return original_create_connection(address, *args, **kwargs)

    monkeypatch.setattr(socket, "create_connection", create_connection)


@pytest.fixture
def cloud_stub(tmp_path, monkeypatch):
    _loopback_socket_guard(monkeypatch)
    root = tmp_path / "home"
    root.mkdir(mode=0o700)
    env = root / ".env"
    env.write_text("CLOUD_W_A=write-access\nCLOUD_W_S=write-secret\n"
                   "CLOUD_R_A=read-access\nCLOUD_R_S=read-secret\n")
    env.chmod(0o600)
    monkeypatch.setattr(mcs_util, "HOME", str(root))
    state = {"objects": {}, "requests": []}
    server = _Server(("127.0.0.1", 0), _S3Stub)
    server.state = state
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    policy = backup_evidence.CloudPolicy(
        endpoint=f"http://127.0.0.1:{server.server_address[1]}", bucket="bkt",
        region="ap-northeast-1", region_jurisdiction="jp", url_style="path",
        write_access_key_env="CLOUD_W_A", write_secret_key_env="CLOUD_W_S",
        read_access_key_env="CLOUD_R_A", read_secret_key_env="CLOUD_R_S",
        timeout_seconds=2, require_object_lock=True, min_retention_seconds=60)
    bundle = tmp_path / ("snapshot-" + "a" * 32 + ".mcsb")
    bundle.write_bytes(b"synthetic encrypted bundle")
    yield server, state, policy, bundle
    server.shutdown()
    thread.join(timeout=2)
    server.server_close()


def _put(policy, bundle, *, max_bytes=1024 * 1024):
    return cloud_s3.put_object(
        policy, bundle,
        expected_sha256=hashlib.sha256(bundle.read_bytes()).hexdigest(),
        max_bytes=max_bytes)


def test_sigv4_upload_head_checksum_and_object_lock(cloud_stub):
    _server, state, policy, bundle = cloud_stub
    result = _put(policy, bundle)

    assert result["object"] == bundle.name
    assert result["size"] == bundle.stat().st_size
    put = next(item for item in state["requests"] if item[0] == "PUT")
    method, path, headers, body = put
    assert method == "PUT"
    assert path == "/bkt/" + bundle.name
    assert body == bundle.read_bytes()
    payload_sha256 = hashlib.sha256(body).hexdigest()
    assert headers["x-amz-content-sha256"] == payload_sha256
    assert headers["content-md5"] == base64.b64encode(hashlib.md5(body).digest()).decode()
    assert headers["x-amz-checksum-sha256"] == result["checksum_sha256"]
    assert result["sha256"] == payload_sha256
    assert result["object_lock_mode"] == "COMPLIANCE"
    authorization = headers["authorization"]
    assert "Credential=write-access/" in authorization
    assert "read-access" not in authorization
    expected = _expected_signature(headers, "PUT", path, payload_sha256,
                                   policy.region, "write-secret")
    assert re.search(r"Signature=([0-9a-f]{64})", authorization).group(1) == expected
    head = next(item for item in state["requests"] if item[0] == "HEAD")
    assert "Credential=read-access/" in head[2]["authorization"]


def test_bundle_symlink_or_special_file_is_rejected_before_checksum(cloud_stub):
    _server, state, policy, bundle = cloud_stub
    link = bundle.with_name("snapshot-" + "b" * 32 + ".mcsb")
    link.symlink_to("/dev/zero")
    before = len(state["requests"])

    with pytest.raises(backup_evidence.BackupError, match="bundle_size_or_type_invalid"):
        cloud_s3.put_object(policy, link, expected_sha256="0" * 64,
                            max_bytes=1024 * 1024)

    assert len(state["requests"]) == before


def test_bundle_over_upload_ceiling_is_rejected_before_checksum(cloud_stub):
    _server, state, policy, bundle = cloud_stub
    before = len(state["requests"])

    with pytest.raises(backup_evidence.BackupError, match="bundle_size_or_type_invalid"):
        _put(policy, bundle, max_bytes=bundle.stat().st_size - 1)

    assert len(state["requests"]) == before


def test_download_writes_new_private_bounded_file(cloud_stub):
    _server, _state, policy, bundle = cloud_stub
    _put(policy, bundle)
    target = bundle.parent / "downloaded.mcsb"

    result = cloud_s3.get_object(policy, bundle.name, target,
                                 max_bytes=bundle.stat().st_size)

    assert result["sha256"] == hashlib.sha256(bundle.read_bytes()).hexdigest()
    assert target.read_bytes() == bundle.read_bytes()
    assert target.stat().st_mode & 0o777 == 0o600


def test_redirect_is_never_followed(cloud_stub):
    _server, state, policy, bundle = cloud_stub
    state["redirect"] = True

    with pytest.raises(backup_evidence.BackupError, match="redirect_refused"):
        _put(policy, bundle)


def test_missing_or_short_object_lock_fails_after_upload(cloud_stub):
    _server, state, policy, bundle = cloud_stub
    state["lock_until"] = None
    with pytest.raises(backup_evidence.BackupError, match="object_lock_missing"):
        _put(policy, bundle)

    state["lock_until"] = "2000-01-01T00:00:00Z"
    with pytest.raises(backup_evidence.BackupError, match="object_lock_retention_short"):
        _put(policy, bundle)


def test_object_lock_mode_must_be_compliance(cloud_stub):
    _server, state, policy, bundle = cloud_stub
    for mode in (None, "GOVERNANCE"):
        state["lock_mode"] = mode
        with pytest.raises(backup_evidence.BackupError, match="object_lock_mode_invalid"):
            _put(policy, bundle)


def test_bundle_mutation_after_checksum_before_upload_fails_closed(cloud_stub, monkeypatch):
    _server, _state, policy, bundle = cloud_stub
    original_request = cloud_s3._request
    original = bundle.read_bytes()

    def poisoned_request(cloud, method, key, *, purpose, payload_sha256, body=None,
                         extra_headers=None):
        if method == "PUT":
            mutated = bytearray(original)
            mutated[-1] ^= 1
            bundle.write_bytes(bytes(mutated))
        return original_request(cloud, method, key, purpose=purpose,
                                payload_sha256=payload_sha256, body=body,
                                extra_headers=extra_headers)

    monkeypatch.setattr(cloud_s3, "_request", poisoned_request)
    with pytest.raises(backup_evidence.BackupError, match="cloud_bundle_changed"):
        _put(policy, bundle)


@pytest.mark.parametrize("mode", ["grow", "shrink"])
def test_bundle_size_change_around_upload_fails_closed(cloud_stub, monkeypatch, mode):
    _server, _state, policy, bundle = cloud_stub
    original_request = cloud_s3._request
    original = bundle.read_bytes()

    def poisoned_request(cloud, method, key, *, purpose, payload_sha256, body=None,
                         extra_headers=None):
        if method == "PUT":
            if mode == "grow":
                with bundle.open("ab") as stream:
                    stream.write(b"x")
            else:
                bundle.write_bytes(original[:-1])
        return original_request(cloud, method, key, purpose=purpose,
                                payload_sha256=payload_sha256, body=body,
                                extra_headers=extra_headers)

    monkeypatch.setattr(cloud_s3, "_request", poisoned_request)
    with pytest.raises(backup_evidence.BackupError,
                         match="cloud_(bundle_changed|upload_failed)"):
        _put(policy, bundle)


def test_expected_receipt_sha_is_required_before_upload(cloud_stub):
    _server, state, policy, bundle = cloud_stub
    before = len(state["requests"])
    with pytest.raises(backup_evidence.BackupError, match="cloud_bundle_changed"):
        cloud_s3.put_object(policy, bundle, expected_sha256="0" * 64, max_bytes=1024 * 1024)
    assert len(state["requests"]) == before


def test_checksum_mismatch_is_detected(cloud_stub):
    _server, state, policy, bundle = cloud_stub
    state["omit_checksum"] = True

    with pytest.raises(backup_evidence.BackupError, match="checksum_mismatch"):
        _put(policy, bundle)
