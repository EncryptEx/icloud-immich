"""Small, fail-closed client for the parts of the Immich API an import needs.

All mutations require ``write_enabled=True``. The caller must journal a
mutation before calling it and commit its result immediately afterwards:
nothing here is retried, and a write whose outcome is unknown raises
AmbiguousWrite.

There is deliberately no delete, replace, metadata update or job operation.
Redirects, proxy discovery and certificate bypass are not supported either.
No album GET is provided: reading albums also runs an internal
thumbnail repair that updates the database. ``POST /assets/bulk-upload-check``
is a read operation.

Uploads are streamed in 64 KiB chunks. Socket operations have a timeout and
share a monotonic request deadline.

Any 4.x server is accepted and its responses are validated strictly. The
contract was reviewed at tag v4.0.1 of immich-app/immich:
server/src/controllers/{asset-media,album,server}.controller.ts
server/src/dtos/{asset-media,asset-media-response,asset-ids.response,album}.dto.ts
server/src/services/{asset-media,album}.service.ts
server/src/utils/asset.util.ts
open-api/immich-openapi-specs.json
"""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import http.client
import ipaddress
import json
import math
import os
import re
import secrets
import socket
import ssl
import stat
import threading
import time
import urllib.parse
import uuid
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from .errors import AmbiguousWrite, SafeError
from .safety import MAX_FILE_BYTES, MAX_FILE_BYTES_CEILING


SUPPORTED_MAJOR = 4
_CHUNK = 64 * 1024
_RFC3339 = re.compile(
    r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})\Z"
)


def _integer(value: Any) -> bool:
    return type(value) is int


def _uuid(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    try:
        return str(uuid.UUID(value)) == value.lower()
    except (ValueError, AttributeError):
        return False


def _object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON key")
        result[key] = value
    return result


def _reject_json_constant(_: str) -> None:
    raise ValueError("Non-finite JSON number")


def _require(condition: bool, *, write: bool = False) -> None:
    if not condition:
        error = AmbiguousWrite if write else SafeError
        raise error("Immich response did not match the v4 contract.") from None


def _is_loopback(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class ImmichClient:
    def __init__(
        self,
        base_url: str,
        api_key: str = "",
        *,
        timeout: float = 15,
        min_interval: float = 1,
        max_response_bytes: int = 1024 * 1024,
        max_upload_bytes: int = MAX_FILE_BYTES,
        max_duration: float = 120,
        write_enabled: bool = False,
        allow_insecure_http: bool = False,
    ) -> None:
        try:
            if not isinstance(base_url, str) or any(ord(c) < 33 for c in base_url):
                raise ValueError
            parsed = urllib.parse.urlsplit(base_url)
            if (
                parsed.scheme not in {"http", "https"}
                or not parsed.hostname
                or parsed.username is not None
                or parsed.password is not None
                or parsed.query
                or parsed.fragment
                or "?" in base_url
                or "#" in base_url
                or parsed.path.rstrip("/") not in {"", "/api"}
            ):
                raise ValueError
            port = parsed.port if parsed.port is not None else (443 if parsed.scheme == "https" else 80)
            if not 1 <= port <= 65535:
                raise ValueError
            host = parsed.hostname
            if parsed.scheme == "http" and not allow_insecure_http and not _is_loopback(host):
                raise ValueError
            host.encode("ascii")
        except (ValueError, UnicodeError, AttributeError):
            raise SafeError(
                "Use an HTTPS Immich origin, optionally ending in /api. Plain HTTP needs a loopback "
                "address or IMMICH_ALLOW_INSECURE_HTTP=true."
            ) from None
        if (
            not isinstance(api_key, str)
            or len(api_key) > 4096
            or any(not 33 <= ord(c) <= 126 for c in api_key)
        ):
            raise SafeError("Invalid API credential format.") from None
        for value in (timeout, max_duration):
            if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
                raise SafeError("Invalid request timeout setting.") from None
        if (
            type(min_interval) not in (int, float)
            or not math.isfinite(min_interval)
            or not 0 <= min_interval <= 60
            or not _integer(max_response_bytes)
            or not 1 <= max_response_bytes <= 16 * 1024 * 1024
            or not _integer(max_upload_bytes)
            or not 1 <= max_upload_bytes <= MAX_FILE_BYTES_CEILING
            or type(write_enabled) is not bool
        ):
            raise SafeError("Invalid client resource limit.") from None
        self._scheme = parsed.scheme
        self._host = host
        self._port = port
        self._api_key = api_key
        self._timeout = float(timeout)
        self._interval = float(min_interval)
        self._max_response = max_response_bytes
        self._max_upload = max_upload_bytes
        self._duration = float(max_duration)
        self._write_enabled = write_enabled
        self._last_request: float | None = None
        self._lock = threading.Lock()
        self._tls_context = ssl.create_default_context() if self._scheme == "https" else None

    def _authorize(self, write: bool = False) -> None:
        if write and not self._write_enabled:
            raise SafeError("Immich writes are disabled for this command.") from None
        if not self._api_key:
            raise SafeError("This API operation needs a dedicated credential.") from None

    def _remaining(self, deadline: float) -> float:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise SafeError("Immich request exceeded its time budget.") from None
        return min(self._timeout, remaining)

    def _socket_timeout(self, connection: http.client.HTTPConnection, deadline: float) -> None:
        timeout = self._remaining(deadline)
        if connection.sock is not None:
            connection.sock.settimeout(timeout)

    def _connection(self, timeout: float) -> http.client.HTTPConnection:
        if self._scheme == "https":
            return http.client.HTTPSConnection(self._host, self._port, timeout=timeout, context=self._tls_context)
        return http.client.HTTPConnection(self._host, self._port, timeout=timeout)

    def _exchange(
        self,
        method: str,
        path: str,
        *,
        payload: Any = None,
        stream: Iterable[bytes] | None = None,
        stream_length: int | None = None,
        stream_type: str | None = None,
        authenticated: bool = True,
        write: bool = False,
        expected: tuple[int, ...] = (200,),
    ) -> tuple[int, Any]:
        if authenticated:
            self._authorize(write)
        elif write:
            raise SafeError("Unauthenticated mutations are not supported.") from None
        body = None
        if payload is not None:
            body = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
        with self._lock:
            deadline = time.monotonic() + self._duration
            connection = None
            deadline_timer = None
            attempted = False
            try:
                if self._last_request is not None:
                    wait = self._interval - (time.monotonic() - self._last_request)
                    if wait > 0:
                        if wait >= deadline - time.monotonic():
                            raise SafeError("Rate limit cannot fit within the request time budget.")
                        time.sleep(wait)
                self._last_request = time.monotonic()
                connection = self._connection(self._remaining(deadline))
                connection.connect()
                attempted = True  # Before this point Immich received no request.
                self._socket_timeout(connection, deadline)
                # Socket timeouts alone reset after successful reads. An absolute
                # timer also interrupts headers/bodies that arrive a byte at a
                # time. It can only close this client's new connection.
                transport = connection.sock

                def interrupt_at_deadline() -> None:
                    if transport is not None:
                        try:
                            transport.shutdown(socket.SHUT_RDWR)
                        except OSError:
                            pass

                deadline_timer = threading.Timer(deadline - time.monotonic(), interrupt_at_deadline)
                deadline_timer.daemon = True
                deadline_timer.start()
                connection.putrequest(method, "/api" + path, skip_accept_encoding=True)
                connection.putheader("Accept", "application/json")
                connection.putheader("Accept-Encoding", "identity")
                connection.putheader("Connection", "close")
                if authenticated:
                    connection.putheader("x-api-key", self._api_key)
                if stream is not None:
                    connection.putheader("Content-Type", stream_type)
                    connection.putheader("Content-Length", str(stream_length))
                elif body is not None:
                    connection.putheader("Content-Type", "application/json")
                    connection.putheader("Content-Length", str(len(body)))
                connection.endheaders()
                if stream is not None:
                    sent = 0
                    for chunk in stream:
                        self._socket_timeout(connection, deadline)
                        sent += len(chunk)
                        if stream_length is None or sent > stream_length:
                            raise SafeError("Upload stream changed unexpectedly.")
                        connection.send(chunk)
                    if sent != stream_length:
                        raise SafeError("Upload stream was incomplete.")
                elif body is not None:
                    self._socket_timeout(connection, deadline)
                    connection.send(body)
                self._socket_timeout(connection, deadline)
                response = connection.getresponse()
                if response.status not in expected:
                    raise SafeError("Immich returned an unexpected HTTP status; the operation stopped.")
                if response.getheader("Content-Encoding", "identity").lower() != "identity":
                    raise SafeError("Encoded API responses are not supported.")
                if response.getheader("Content-Type", "").split(";", 1)[0].strip().lower() != "application/json":
                    raise SafeError("Immich did not return JSON.")
                length = response.getheader("Content-Length")
                if length is not None and (not length.isdecimal() or int(length) > self._max_response):
                    raise SafeError("Immich response exceeded its size limit.")
                received = bytearray()
                while True:
                    self._socket_timeout(connection, deadline)
                    chunk = response.read1(min(_CHUNK, self._max_response + 1 - len(received)))
                    if not chunk:
                        break
                    received.extend(chunk)
                    if len(received) > self._max_response:
                        raise SafeError("Immich response exceeded its size limit.")
                self._remaining(deadline)
                if length is not None and len(received) != int(length):
                    raise SafeError("Immich response was incomplete.")
                result = json.loads(
                    received.decode("utf-8"), object_pairs_hook=_object, parse_constant=_reject_json_constant
                )
                return response.status, result
            except (OSError, http.client.HTTPException, ValueError, UnicodeError, SafeError, RecursionError):
                error = AmbiguousWrite if write and attempted else SafeError
                raise error(
                    "Immich request failed or returned an unexpected response. No retry was attempted."
                ) from None
            finally:
                if deadline_timer is not None:
                    deadline_timer.cancel()
                if connection is not None:
                    connection.close()

    def version(self) -> dict[str, int]:
        _, result = self._exchange("GET", "/server/version", authenticated=False)
        numbers = ("major", "minor", "patch")
        _require(isinstance(result, dict) and all(_integer(result.get(k)) for k in numbers))
        if result.get("prerelease") is not None:
            raise SafeError("immich_prerelease_versions_are_not_supported")
        return {key: result[key] for key in numbers}

    def ping(self) -> dict[str, str]:
        _, result = self._exchange("GET", "/server/ping", authenticated=False)
        _require(result == {"res": "pong"})
        return result

    def storage(self) -> dict[str, int]:
        """Requires server.storage, not an administrator account."""
        _, result = self._exchange("GET", "/server/storage")
        keys = ("diskSizeRaw", "diskUseRaw", "diskAvailableRaw")
        _require(isinstance(result, dict) and all(k in result for k in keys))
        _require(all(_integer(result[k]) and result[k] >= 0 for k in keys))
        _require(result["diskSizeRaw"] > 0)
        _require(result["diskUseRaw"] <= result["diskSizeRaw"])
        _require(result["diskAvailableRaw"] <= result["diskSizeRaw"])
        return {key: result[key] for key in keys}

    def check_duplicates(self, assets: list[dict[str, str]]) -> list[dict[str, Any]]:
        """Read-only POST; return one validated result per supplied correlation ID.

        Accepts 1-3 SHA1 checksums, either hexadecimal or base64. A trashed
        duplicate must never be restored automatically.
        """
        if not isinstance(assets, list) or not 1 <= len(assets) <= 3:
            raise SafeError("A duplicate check accepts one to three assets.") from None
        requested: list[str] = []
        for item in assets:
            if not isinstance(item, dict) or set(item) != {"id", "checksum"}:
                raise SafeError("Invalid duplicate-check input.") from None
            identity, checksum = item["id"], item["checksum"]
            if not isinstance(identity, str) or not 1 <= len(identity) <= 512 or identity in requested:
                raise SafeError("Invalid or repeated asset correlation ID.") from None
            try:
                if not isinstance(checksum, str):
                    raise ValueError
                if re.fullmatch(r"[0-9a-fA-F]{40}", checksum):
                    raw = bytes.fromhex(checksum)
                else:
                    raw = base64.b64decode(checksum, validate=True)
                if len(raw) != 20:
                    raise ValueError
            except (ValueError, TypeError):
                raise SafeError("Duplicate checking needs a SHA1 checksum.") from None
            requested.append(identity)
        _, result = self._exchange("POST", "/assets/bulk-upload-check", payload={"assets": assets})
        _require(isinstance(result, dict) and isinstance(result.get("results"), list))
        rows = result["results"]
        _require(len(rows) == len(requested))
        by_id: dict[str, dict[str, Any]] = {}
        for row in rows:
            _require(isinstance(row, dict) and isinstance(row.get("id"), str))
            identity = row["id"]
            _require(identity in requested and identity not in by_id)
            if row.get("action") == "accept":
                _require(set(row) == {"id", "action"})
            elif row.get("action") == "reject" and row.get("reason") == "duplicate":
                _require(set(row) == {"id", "action", "reason", "assetId", "isTrashed"})
                _require(_uuid(row["assetId"]) and type(row["isTrashed"]) is bool)
            elif row.get("action") == "reject" and row.get("reason") == "unsupported-format":
                _require(set(row) == {"id", "action", "reason"})
            else:
                _require(False)
            by_id[identity] = row
        return [by_id[identity] for identity in requested]

    def create_album(self, name: str) -> dict[str, str]:
        """Create an empty private album; no users, links or existing assets."""
        self._authorize(True)
        if not isinstance(name, str) or not 1 <= len(name) <= 200 or any(ord(c) < 32 for c in name):
            raise SafeError("Invalid album name.") from None
        _, result = self._exchange("POST", "/albums", payload={"albumName": name}, write=True, expected=(201,))
        _require(isinstance(result, dict), write=True)
        _require(_uuid(result.get("id")) and result.get("albumName") == name, write=True)
        _require(result.get("shared") is False and result.get("hasSharedLink") is False, write=True)
        # The owner is listed first. A second member would mean it is shared.
        users = result.get("albumUsers")
        _require(isinstance(users, list) and len(users) == 1 and isinstance(users[0], dict), write=True)
        _require(users[0].get("role") == "owner", write=True)
        _require(_integer(result.get("assetCount")) and result["assetCount"] == 0, write=True)
        return {"id": result["id"], "albumName": result["albumName"]}

    def upload(
        self,
        path: str | os.PathLike[str],
        filename: str,
        created_at: str,
        modified_at: str,
        *,
        expected_sha256: str | None = None,
    ) -> dict[str, str]:
        """Upload one regular JPEG, optionally pinned to its inspected SHA256.

        ``filename`` is only the name Immich shows; it never becomes a path here.

        No x-immich-checksum header is used: that header can produce an early
        duplicate response while the body is still being streamed. The separate
        read-only precheck and server's normal checksum deduplication still apply.
        A duplicate response must be recorded as existing, never as created.
        """
        self._authorize(True)
        if expected_sha256 is not None and (
            not isinstance(expected_sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", expected_sha256)
        ):
            raise SafeError("Invalid file checksum.") from None
        fields = {
            "filename": filename,
            "fileCreatedAt": created_at,
            "fileModifiedAt": modified_at,
        }
        if any(not isinstance(v, str) or not 1 <= len(v) <= 512 or any(ord(c) < 32 for c in v) for v in fields.values()):
            raise SafeError("Invalid upload metadata.") from None
        try:
            for value in (created_at, modified_at):
                if not _RFC3339.fullmatch(value):
                    raise ValueError
                dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
            staged_name = Path(path).name
            if Path(staged_name).suffix.lower() not in {".jpg", ".jpeg"}:
                raise ValueError
            staged_name = re.sub(r"[^A-Za-z0-9._-]", "_", staged_name)[-128:]
            nofollow = getattr(os, "O_NOFOLLOW", None)
            if nofollow is None:
                raise ValueError
            descriptor = os.open(path, os.O_RDONLY | nofollow | os.O_NONBLOCK)
        except (ValueError, TypeError, OSError):
            raise SafeError("Upload needs a readable regular JPEG and valid timestamps.") from None
        with os.fdopen(descriptor, "rb") as source:
            before = os.fstat(source.fileno())
            if not stat.S_ISREG(before.st_mode) or not 3 <= before.st_size <= self._max_upload:
                raise SafeError("JPEG is not regular or exceeds its size limit.") from None
            if source.read(3) != b"\xff\xd8\xff":
                raise SafeError("Input does not have a JPEG header.") from None
            source.seek(0)
            identity = lambda st: (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
            if expected_sha256 is not None:
                checksum = hashlib.sha256()
                remaining = before.st_size
                while remaining:
                    chunk = source.read(min(_CHUNK, remaining))
                    if not chunk:
                        raise SafeError("Staged file changed before upload.") from None
                    checksum.update(chunk)
                    remaining -= len(chunk)
                if checksum.hexdigest() != expected_sha256 or identity(os.fstat(source.fileno())) != identity(before):
                    raise SafeError("Staged file no longer matches its inspected checksum.") from None
                source.seek(0)
            boundary = "icloud-immich-" + secrets.token_hex(24)
            pieces = []
            for field, value in fields.items():
                pieces.append(
                    (f'--{boundary}\r\nContent-Disposition: form-data; name="{field}"\r\n\r\n{value}\r\n').encode("utf-8")
                )
            pieces.append(
                (f'--{boundary}\r\nContent-Disposition: form-data; name="assetData"; filename="{staged_name}"\r\n'
                 "Content-Type: image/jpeg\r\n\r\n").encode("ascii")
            )
            prefix = b"".join(pieces)
            suffix = f"\r\n--{boundary}--\r\n".encode("ascii")

            def chunks() -> Iterable[bytes]:
                yield prefix
                checksum = hashlib.sha256()
                remaining = before.st_size
                while remaining:
                    chunk = source.read(min(_CHUNK, remaining))
                    if not chunk:
                        raise SafeError("Staged file changed during upload.")
                    remaining -= len(chunk)
                    checksum.update(chunk)
                    yield chunk
                after = os.fstat(source.fileno())
                if identity(after) != identity(before) or (
                    expected_sha256 is not None and checksum.hexdigest() != expected_sha256
                ):
                    raise SafeError("Staged file changed during upload.")
                yield suffix

            status, result = self._exchange(
                "POST", "/assets", stream=chunks(), stream_length=len(prefix) + before.st_size + len(suffix),
                stream_type=f"multipart/form-data; boundary={boundary}", write=True, expected=(200, 201),
            )
        _require(isinstance(result, dict) and set(result) == {"id", "status"}, write=True)
        _require(_uuid(result["id"]), write=True)
        _require((status, result["status"]) in {(201, "created"), (200, "duplicate")}, write=True)
        return {"id": result["id"], "status": result["status"]}

    def add_to_album(self, album_id: str, asset_ids: list[str]) -> list[dict[str, Any]]:
        """Caller supplies only an album and assets created by this importer.

        Every row must report success, or that the asset is already in the
        album. Any other partial HTTP 200 result is ambiguous and stops the run.
        """
        self._authorize(True)
        if (
            not _uuid(album_id)
            or not isinstance(asset_ids, list)
            or not 1 <= len(asset_ids) <= 3
            or not all(_uuid(identity) for identity in asset_ids)
            or len(set(asset_ids)) != len(asset_ids)
        ):
            raise SafeError("Invalid album association.") from None
        _, result = self._exchange("PUT", f"/albums/{album_id}/assets", payload={"ids": asset_ids}, write=True)
        _require(isinstance(result, list) and len(result) == len(asset_ids), write=True)
        by_id: dict[str, dict[str, Any]] = {}
        for row in result:
            _require(isinstance(row, dict) and isinstance(row.get("id"), str), write=True)
            identity = row["id"]
            _require(identity in asset_ids and identity not in by_id, write=True)
            _require(row == {"id": identity, "success": True}
                     or row == {"id": identity, "success": False, "error": "duplicate"}, write=True)
            by_id[identity] = row
        return [by_id[identity] for identity in asset_ids]
