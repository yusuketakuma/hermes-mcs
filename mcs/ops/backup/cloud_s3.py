"""Stdlib-only SigV4 S3-compatible object transport for encrypted backup bundles.

Only exact HTTPS endpoints from the owner policy are used, plus loopback HTTP for
synthetic tests. urllib proxy discovery and redirect handling are not used at all;
HTTP 3xx is a failure, never a followed instruction. Response bodies are never
surfaced in errors, because compatible services may echo implementation details.
"""
from __future__ import annotations

import base64
from datetime import datetime, timezone
import hashlib
import hmac
import http.client
import os
from pathlib import Path
import re
import ssl
import stat
import time
from urllib.parse import quote, urlsplit

import backup_evidence
from mcs_util import private_env_value

_CHUNK = 65536
_EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()


def _policy_error() -> backup_evidence.BackupError:
    return backup_evidence.BackupError("backup_cloud_policy_required")


def validate_endpoint(endpoint: str, *, loopback_http: bool = False):
    try:
        parts = urlsplit(endpoint)
        port = parts.port
    except ValueError:
        raise _policy_error() from None
    host = parts.hostname
    loopback = host in ("127.0.0.1", "localhost", "::1")
    if (not isinstance(endpoint, str) or host is None
            or parts.username is not None or parts.password is not None
            or parts.query or parts.fragment or parts.path not in ("", "/")
            or (parts.scheme == "http" and not (loopback_http and loopback))
            or (parts.scheme != "http" and parts.scheme != "https")
            or (parts.scheme == "https" and port is not None and not 1 <= port <= 65535)):
        raise _policy_error()
    return parts


def validate_cloud_policy(cloud) -> None:
    """Validate owner-supplied cloud transport decisions; no provider defaults."""
    fields = {
        "endpoint", "bucket", "region", "region_jurisdiction", "url_style",
        "write_access_key_env", "write_secret_key_env",
        "read_access_key_env", "read_secret_key_env",
        "timeout_seconds", "require_object_lock", "min_retention_seconds",
    }
    try:
        values = {name: getattr(cloud, name) for name in fields}
    except AttributeError:
        raise _policy_error() from None
    endpoint = values["endpoint"]
    validate_endpoint(endpoint, loopback_http=True)
    env_names = [values[name] for name in (
        "write_access_key_env", "write_secret_key_env",
        "read_access_key_env", "read_secret_key_env")]
    bucket = values["bucket"]
    region = values["region"]
    if (not isinstance(bucket, str)
            or re.fullmatch(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]", bucket) is None
            or ".." in bucket or re.fullmatch(r"\d+\.\d+\.\d+\.\d+", bucket)
            or not isinstance(region, str)
            or values["region_jurisdiction"] != "jp"
            or not (region in ("ap-northeast-1", "ap-northeast-3")
                    or re.fullmatch(r"jp(?:an)?-[a-z0-9][a-z0-9-]{0,62}", region))
            or values["url_style"] not in ("path", "virtual")
            or any(not isinstance(name, str)
                   or re.fullmatch(r"[A-Z][A-Z0-9_]{2,127}", name) is None
                   for name in env_names)
            or len(set(env_names)) != 4
            or type(values["timeout_seconds"]) is not int
            or not 1 <= values["timeout_seconds"] <= 30
            or values["require_object_lock"] is not True
            or type(values["min_retention_seconds"]) is not int
            or values["min_retention_seconds"] < 1):
        raise _policy_error()


def _credentials(cloud, purpose: str) -> tuple[str, str]:
    if purpose not in ("write", "read"):
        raise _policy_error()
    access_name = getattr(cloud, purpose + "_access_key_env")
    secret_name = getattr(cloud, purpose + "_secret_key_env")
    access = private_env_value(access_name)
    secret = private_env_value(secret_name)
    # Fixed token only. The absent/duplicate/weak-file reason and all values
    # stay out of logs because credential names are policy metadata, not secrets.
    if access is None or secret is None:
        raise backup_evidence.BackupError("backup_cloud_credential_unavailable")
    return access, secret


def _hmac_sha256(key: bytes, value: str) -> bytes:
    return hmac.new(key, value.encode("utf-8"), hashlib.sha256).digest()


def _signature(method: str, host: str, path: str, headers: dict[str, str],
               payload_sha256: str, region: str, access_key: str, secret_key: str,
               now: float | None = None) -> dict[str, str]:
    moment = datetime.fromtimestamp(time.time() if now is None else now, timezone.utc)
    amz_date = moment.strftime("%Y%m%dT%H%M%SZ")
    datestamp = moment.strftime("%Y%m%d")
    signed = {key.lower(): str(value).strip() for key, value in headers.items()}
    signed["host"] = host
    signed["x-amz-date"] = amz_date
    signed["x-amz-content-sha256"] = payload_sha256
    names = sorted(signed)
    canonical_headers = "".join(f"{name}:{signed[name]}\n" for name in names)
    signed_names = ";".join(names)
    canonical = "\n".join((method, path, "", canonical_headers,
                           signed_names, payload_sha256))
    scope = f"{datestamp}/{region}/s3/aws4_request"
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    key = _hmac_sha256(("AWS4" + secret_key).encode("utf-8"), datestamp)
    key = _hmac_sha256(key, region)
    key = _hmac_sha256(key, "s3")
    key = _hmac_sha256(key, "aws4_request")
    signature = hmac.new(key, f"AWS4-HMAC-SHA256\n{amz_date}\n{scope}\n{digest}".encode("utf-8"),
                         hashlib.sha256).hexdigest()
    return {**signed, "authorization":
            f"AWS4-HMAC-SHA256 Credential={access_key}/{scope}, "
            f"SignedHeaders={signed_names}, Signature={signature}"}


def _object_endpoint(cloud, key: str) -> tuple[str, int | None, str, bool]:
    parts = validate_endpoint(cloud.endpoint, loopback_http=True)
    host = parts.hostname
    assert host is not None
    display_host = f"[{host}]" if ":" in host else host
    netloc = display_host if parts.port is None else f"{display_host}:{parts.port}"
    quoted_key = "/" + quote(key, safe="-_.~")
    if cloud.url_style == "virtual":
        netloc = cloud.bucket + "." + netloc
        host = cloud.bucket + "." + host
        path = quoted_key
    else:
        path = "/" + quote(cloud.bucket, safe="-_.~") + quoted_key
    return netloc, parts.port, path, parts.scheme == "https"


def _connection(host_header: str, port: int | None, use_tls: bool, timeout: int):
    if host_header.startswith("["):
        host = host_header[1:].split("]", 1)[0]
    elif host_header.count(":") == 1:
        host = host_header.split(":", 1)[0]
    else:
        host = host_header
    if use_tls:
        return http.client.HTTPSConnection(
            host, port=port, timeout=timeout, context=ssl.create_default_context())
    return http.client.HTTPConnection(host, port=port, timeout=timeout)


def _request(cloud, method: str, key: str, *, purpose: str, payload_sha256: str,
             body=None, extra_headers: dict[str, str] | None = None) -> http.client.HTTPResponse:
    validate_cloud_policy(cloud)
    access, secret = _credentials(cloud, purpose)
    host_header, port, path, use_tls = _object_endpoint(cloud, key)
    headers = dict(extra_headers or {})
    signed = _signature(method, host_header, path, headers, payload_sha256,
                        cloud.region, access, secret)
    connection = _connection(host_header, port, use_tls, cloud.timeout_seconds)
    try:
        connection.request(method, path, body=body, headers=signed)
        return connection.getresponse()
    except backup_evidence.BackupError:
        connection.close()
        raise
    except (OSError, http.client.HTTPException, TimeoutError):
        connection.close()
        action = "upload" if method == "PUT" else "download"
        raise backup_evidence.BackupError(f"backup_cloud_{action}_failed") from None


def _finish(response: http.client.HTTPResponse, action: str, allowed=(200,)):
    try:
        status = response.status
        headers = {key.lower(): value for key, value in response.getheaders()}
        body = response.read(1024)
        if 300 <= status <= 399:
            raise backup_evidence.BackupError("backup_cloud_redirect_refused")
        if status not in allowed:
            raise backup_evidence.BackupError(f"backup_cloud_{action}_failed")
        return headers, body
    finally:
        response.close()


def _parse_lock_until(value: str | None) -> float | None:
    if not isinstance(value, str) or len(value) > 64:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.timestamp()


def head_object(cloud, key: str, *, purpose="read") -> dict:
    response = _request(cloud, "HEAD", key, purpose=purpose, payload_sha256=_EMPTY_SHA256)
    headers, _ = _finish(response, "download", allowed=(200,))
    size = headers.get("content-length")
    try:
        size_value = int(size) if size is not None else -1
    except ValueError:
        size_value = -1
    return {"size": size_value, "checksum_sha256": headers.get("x-amz-checksum-sha256"),
            "object_lock_mode": headers.get("x-amz-object-lock-mode"),
            "object_lock_retain_until": _parse_lock_until(
                headers.get("x-amz-object-lock-retain-until-date")),
            "last_modified": headers.get("last-modified")}


def _stream_checksums(stream, *, max_bytes: int) -> tuple[str, str, str, int]:
    sha256 = hashlib.sha256()
    md5 = hashlib.md5()  # required object-integrity header, not a security proof
    size = 0
    while size <= max_bytes:
        chunk = stream.read(min(_CHUNK, max_bytes + 1 - size))
        if not chunk:
            break
        sha256.update(chunk)
        md5.update(chunk)
        size += len(chunk)
    if size > max_bytes:
        raise backup_evidence.BackupError("backup_bundle_size_or_type_invalid")
    return (sha256.hexdigest(), base64.b64encode(md5.digest()).decode("ascii"),
            base64.b64encode(sha256.digest()).decode("ascii"), size)


class _BoundedBody:
    """File-like upload body whose total reads stop at the validated ceiling."""

    def __init__(self, stream, max_bytes: int):
        self._stream = stream
        self._max_bytes = max_bytes
        self._read = 0

    def read(self, size=-1):
        remaining = self._max_bytes + 1 - self._read
        if size is None or size < 0 or size > remaining:
            size = remaining
        chunk = self._stream.read(size)
        self._read += len(chunk)
        if self._read > self._max_bytes:
            raise backup_evidence.BackupError("backup_bundle_size_or_type_invalid")
        return chunk


def _file_stamp(st) -> tuple[int, int, int, int, int]:
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def put_object(cloud, bundle: Path, *, expected_sha256: str, max_bytes: int) -> dict:
    """Upload one pinned encrypted bundle and prove its retained remote identity.

    The checksum pass and the upload body use the same open file description.
    After PUT the file is hashed and stat-checked again, so replacement or
    in-place mutation around the upload fails closed instead of binding cloud
    success to a different local byte string. HEAD must report the same content
    checksum and COMPLIANCE-mode retention; S3-compatible checksum behavior is
    corroboration, not the only local binding.
    """
    if (re.fullmatch(r"snapshot-[0-9a-f]{32}\.mcsb", bundle.name) is None
            or re.fullmatch(r"[0-9a-f]{64}", expected_sha256 or "") is None):
        raise backup_evidence.BackupError("backup_cloud_policy_required")
    if type(max_bytes) is not int or max_bytes < 1:
        raise backup_evidence.BackupError("backup_bundle_size_or_type_invalid")
    try:
        opened = os.open(bundle, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        raise backup_evidence.BackupError("backup_bundle_size_or_type_invalid") from None
    with os.fdopen(opened, "rb") as body:
        before = os.fstat(body.fileno())
        if (not stat.S_ISREG(before.st_mode) or before.st_size < 1
                or before.st_size > max_bytes):
            raise backup_evidence.BackupError("backup_bundle_size_or_type_invalid")
        payload_sha256, content_md5, checksum_sha256, size = _stream_checksums(
            body, max_bytes=max_bytes)
        if not hmac.compare_digest(payload_sha256, expected_sha256):
            raise backup_evidence.BackupError("backup_cloud_bundle_changed")
        stamp_before = _file_stamp(before)
        headers = {
            "content-length": str(size),
            "content-md5": content_md5,
            "x-amz-checksum-sha256": checksum_sha256,
        }
        body.seek(0)
        response = _request(cloud, "PUT", bundle.name, purpose="write",
                            payload_sha256=payload_sha256,
                            body=_BoundedBody(body, max_bytes),
                            extra_headers=headers)
        _finish(response, "upload", allowed=(200,))
        body.seek(0)
        reread_sha256, _md5, _checksum, reread_size = _stream_checksums(
            body, max_bytes=max_bytes)
        after = os.fstat(body.fileno())
        if (reread_size != size or reread_sha256 != payload_sha256
                or _file_stamp(after) != stamp_before):
            raise backup_evidence.BackupError("backup_cloud_bundle_changed")
    head = head_object(cloud, bundle.name, purpose="read")
    if head["size"] != size:
        raise backup_evidence.BackupError("backup_cloud_size_mismatch")
    if head["checksum_sha256"] != checksum_sha256:
        raise backup_evidence.BackupError("backup_cloud_checksum_mismatch")
    if head["object_lock_mode"] != "COMPLIANCE":
        raise backup_evidence.BackupError("backup_cloud_object_lock_mode_invalid")
    retain_until = head["object_lock_retain_until"]
    if retain_until is None:
        raise backup_evidence.BackupError("backup_cloud_object_lock_missing")
    if retain_until - time.time() < cloud.min_retention_seconds:
        raise backup_evidence.BackupError("backup_cloud_object_lock_retention_short")
    return {"object": bundle.name, "size": size, "sha256": payload_sha256,
            "checksum_sha256": checksum_sha256,
            "object_lock_retain_until": retain_until,
            "object_lock_mode": "COMPLIANCE",
            "uploaded_at": time.time()}


def get_object(cloud, key: str, target: Path, *, max_bytes: int) -> dict:
    """Download one object to a new private file, bounded before hash validation."""
    if re.fullmatch(r"snapshot-[0-9a-f]{32}\.mcsb", key) is None:
        raise backup_evidence.BackupError("backup_cloud_policy_required")
    response = _request(cloud, "GET", key, purpose="read", payload_sha256=_EMPTY_SHA256)
    if 300 <= response.status <= 399:
        response.close()
        raise backup_evidence.BackupError("backup_cloud_redirect_refused")
    if response.status != 200:
        response.close()
        raise backup_evidence.BackupError("backup_cloud_download_failed")
    digest = hashlib.sha256()
    size = 0
    try:
        with target.open("xb") as out:
            os.chmod(target, 0o600)
            while chunk := response.read(min(_CHUNK, max_bytes + 1 - size)):
                size += len(chunk)
                if size > max_bytes:
                    raise backup_evidence.BackupError("backup_bundle_size_or_type_invalid")
                digest.update(chunk)
                out.write(chunk)
        if size == 0 or response.read(1):
            raise backup_evidence.BackupError("backup_cloud_download_failed")
    except (OSError, http.client.HTTPException):
        target.unlink(missing_ok=True)
        raise backup_evidence.BackupError("backup_cloud_download_failed") from None
    except backup_evidence.BackupError:
        target.unlink(missing_ok=True)
        raise
    finally:
        response.close()
    return {"object": key, "size": size, "sha256": digest.hexdigest(),
            "downloaded_at": time.time()}
