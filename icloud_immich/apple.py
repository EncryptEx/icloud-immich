"""Bounded, read-only reader for *legacy private Apple Shared Albums*.

Public contract:
    reader = AppleReader.auth(session_dir, user, password=None, code_callback=None)
    reader.list_albums()
    reader.list_assets(album_id, limit=20)
    reader.download_one(album_id, asset_id, destination)

Authentication uses exactly pyicloud 2026.11.2, source commit
292875b0c7e8c9deb54f5ec47cff3d1fcca2e58a. The read protocol is checked against
pyicloud/services/photos/shared_streams.py and photos/mappers.py in that commit.
This is an unofficial Apple web protocol, not an Apple-supported public API.

No call is made to api.photos: that property can request PCS/ADP consent.
Only webgetalbumslist and webgetassets are sent after authentication. Invitations
are never accepted and albums are never published, edited, or deleted. The user
must already have accepted the album invitation in an official Apple client.
No public-album URL is used. Newer album protocols are deliberately unsupported.

Catalogues are one bounded metadata response, not server-paginated. Assets are
paged in groups of ten, with an explicit overall ceiling. Signed URLs stay in
memory and never appear in returned metadata or errors. Downloads use a separate
cookie-free HTTPS session, 64 KiB chunks, and exclusive new-file creation.

Fresh authentication supports ordinary code/SMS flows and cached sessions.
The newer trusted-device websocket bridge, security keys, old 2SA and automatic
PCS consent are outside the reviewed transport and fail closed. No
account setting is changed to work around an unsupported authentication flow.
Tests inject HTTP/auth fakes; they never authenticate or access real media.
"""

from __future__ import annotations

import base64
import binascii
from collections import Counter
from contextlib import contextmanager, nullcontext
import copy
from datetime import datetime, timezone
import functools
import hashlib
import importlib.metadata
from itertools import islice
import json
import logging
import math
import os
from pathlib import Path
import re
import signal
import socket
import stat
import sys
import threading
import time
from typing import Any, Callable
from urllib.parse import urlsplit

from .errors import PhotoError, PhotoTooLarge, SafeError
from .safety import MAX_FILE_BYTES, MAX_FILE_BYTES_CEILING, prompt_secret


PYICLOUD_VERSION = "2026.11.2"
PYICLOUD_COMMIT = "292875b0c7e8c9deb54f5ec47cff3d1fcca2e58a"
CHUNK_SIZE = 64 * 1024
JSON_LIMIT = 1024 * 1024
AUTH_BODY_LIMIT = 2 * 1024 * 1024
_TIMEOUT = (5, 20)
MAX_CATALOG_WAIT_SECONDS = 210
MAX_ALBUMS = 1000
_STREAM_HOST = re.compile(r"p[0-9]{1,4}-sharedstreams\.icloud\.com\Z")
_IDENTIFIER = re.compile(r"[A-Za-z0-9_.:-]{1,200}\Z")
_RECORD_IDENTIFIER = re.compile(r"[!-~]{1,256}\Z")
_TOKEN_PATH = re.compile(r"/[A-Za-z0-9_.~-]{1,512}/sharedstreams/\Z")
_CDN_HOST = re.compile(r"[a-z0-9-]+(?:\.[a-z0-9-]+)*\.icloud-content\.com\Z")
_LOG_LOCK = threading.RLock()


class _UnverifiedMediaSize(SafeError):
    """The provider's size metadata does not support a bounded download."""


@contextmanager
def _quiet_dependencies():
    """Single-process, single-run: never emit dependency bodies."""
    with _LOG_LOCK:
        previous = logging.root.manager.disable
        logging.disable(max(previous, logging.CRITICAL))
        try:
            yield
        finally:
            logging.disable(previous)


def _checked_url(url: Any):
    if not isinstance(url, str) or not url or len(url) > 16384:
        raise SafeError("Apple returned an unsupported URL.")
    if any(ord(char) < 33 or ord(char) == 127 for char in url):
        raise SafeError("Apple returned an unsupported URL.")
    try:
        parsed = urlsplit(url)
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.fragment
            or parsed.port not in (None, 443)
        ):
            raise ValueError
    except (ValueError, TypeError):
        raise SafeError("Apple returned an unsupported HTTPS URL.") from None
    return parsed


def _stream_url(url: Any, *, album_location: bool = False) -> str:
    parsed = _checked_url(url)
    if not _STREAM_HOST.fullmatch(parsed.hostname or "") or parsed.query:
        raise SafeError("Apple shared-album host is unsupported.")
    if album_location:
        if not _TOKEN_PATH.fullmatch(parsed.path):
            raise SafeError("Apple shared-album location is unsupported.")
        return url
    if parsed.path not in ("", "/"):
        raise SafeError("Apple shared-album service route is unsupported.")
    return url.rstrip("/")


def _cdn_url(url: Any) -> str:
    parsed = _checked_url(url)
    if not _CDN_HOST.fullmatch(parsed.hostname or ""):
        raise SafeError("Apple download host is outside the reviewed CDN allowlist.")
    return url


def _identifier(value: Any) -> str:
    if not isinstance(value, str) or not _IDENTIFIER.fullmatch(value):
        raise SafeError("Apple returned an unsupported identifier.")
    return value


def _record_identifier(value: Any) -> str:
    # CloudKit photo/master references are opaque. They are compared only in
    # memory and hashed for local filenames; never used as a URL or pathname.
    if not isinstance(value, str) or not _RECORD_IDENTIFIER.fullmatch(value):
        raise SafeError("Apple returned an unsupported opaque photo identifier.")
    return value


def _media_size(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,12}", value):
        value = int(value)
    if type(value) is not int or value < 1:
        raise _UnverifiedMediaSize("Apple returned an invalid asset size.")
    return value


def _text(value: Any, maximum: int = 512) -> str:
    if (
        not isinstance(value, str)
        or not value
        or len(value) > maximum
        or any(ord(char) < 32 or ord(char) == 127 for char in value)
    ):
        raise SafeError("Apple returned unsupported text metadata.")
    return value


def _privacy_field_shape(attributes: dict, key: str) -> str:
    if key not in attributes:
        return "missing"
    value = attributes[key]
    if value is None:
        return "null"
    if type(value) is bool:
        return "boolean"
    if type(value) is int and value in (0, 1):
        return f"integer_{value}"
    if isinstance(value, str) and value in ("true", "false", "0", "1"):
        return "text_" + value
    return "other"


def _positive_limit(value: Any, maximum: int, label: str) -> int:
    if type(value) is not int or value < 1 or value > maximum:
        raise SafeError(f"{label} must be between 1 and {maximum}.")
    return value


def _content_length(response: Any, maximum: int) -> int | None:
    encoding = response.headers.get("Content-Encoding", "identity").lower()
    if encoding not in ("", "identity"):
        raise SafeError("Compressed Apple responses are outside this bounded reader.")
    raw = response.headers.get("Content-Length")
    if raw is None:
        return None
    if not isinstance(raw, str) or not raw.isdigit():
        raise SafeError("Apple returned an invalid response length.")
    length = int(raw)
    if length > maximum:
        raise SafeError("Apple response exceeds the configured byte limit.")
    return length


def _read_bounded(response: Any, maximum: int, deadline: float) -> bytes:
    announced = _content_length(response, maximum)
    parts = []
    total = 0
    for chunk in response.iter_content(chunk_size=CHUNK_SIZE):
        if time.monotonic() > deadline:
            raise SafeError("Apple response exceeded its time budget.")
        if not chunk:
            continue
        if not isinstance(chunk, bytes) or len(chunk) > CHUNK_SIZE:
            raise SafeError("Apple response did not respect bounded streaming.")
        total += len(chunk)
        if total > maximum:
            raise SafeError("Apple response exceeds the configured byte limit.")
        parts.append(chunk)
    if announced is not None and total != announced:
        raise SafeError("Apple response was truncated or changed size.")
    return b"".join(parts)


def _private_directory(value: str | Path, *, create: bool) -> Path:
    candidate = Path(value).expanduser().absolute()
    if ".." in candidate.parts:
        raise SafeError("The private state directory must use a direct absolute path.")
    for component in (candidate, *candidate.parents):
        if component.is_symlink():
            raise SafeError("The private state directory and its parents must not be symlinks.")
    if create:
        candidate.mkdir(mode=0o700, parents=True, exist_ok=True)
    resolved = candidate.resolve(strict=True)
    info = resolved.stat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_mode & 0o077
        or (hasattr(os, "getuid") and info.st_uid != os.getuid())
    ):
        raise SafeError("Use a dedicated directory owned by you with mode 0700.")
    return resolved


def _install_apple_transport(session: Any, tcp_mss: int | None = None) -> None:
    """Mount a no-retry HTTPS adapter, optionally capping the TCP segment size.

    Some container, VPN and PPPoE paths silently drop full-size packets, which
    shows up as timeouts during the TLS handshake with Apple. ``tcp_mss`` sets
    TCP_MAXSEG on these sockets only: host MTUs are untouched and TLS
    verification stays on.
    """
    from requests.adapters import HTTPAdapter
    from urllib3.connection import HTTPSConnection

    if tcp_mss is not None and not hasattr(socket, "TCP_MAXSEG"):
        raise SafeError("apple_tcp_mss_requires_linux_tcp_support")

    class AppleAdapter(HTTPAdapter):
        def init_poolmanager(self, connections, maxsize, block=False, **kwargs):
            if tcp_mss is not None:
                kwargs["socket_options"] = [*HTTPSConnection.default_socket_options,
                                            (socket.IPPROTO_TCP, socket.TCP_MAXSEG, tcp_mss)]
            return super().init_poolmanager(connections, maxsize, block=block, **kwargs)

    session.mount("https://", AppleAdapter(pool_connections=1, pool_maxsize=1,
                                           pool_block=True, max_retries=0))


def _install_auth_guard(session: Any, *, validate_only: bool = False,
                        trace: list[dict[str, Any]] | None = None,
                        tcp_mss: int | None = None) -> None:
    """Bound pyicloud's HTTP transport before calling authenticate()."""
    original_send = session.send
    _install_apple_transport(session, tcp_mss)
    deadline = time.monotonic() + 180
    count = 0
    allowed_auth = {
        ("GET", "/appleauth/auth"),
        ("GET", "/appleauth/auth/authorize/signin"),
        ("POST", "/appleauth/auth/signin/init"),
        ("POST", "/appleauth/auth/signin/complete"),
        ("PUT", "/appleauth/auth/verify/phone"),
        ("POST", "/appleauth/auth/verify/phone/securitycode"),
        ("POST", "/appleauth/auth/verify/trusteddevice/securitycode"),
        ("GET", "/appleauth/auth/2sv/trust"),
    }
    allowed_setup = {
        ("POST", "/setup/ws/1/accountLogin"),
        ("POST", "/setup/ws/1/validate"),
    }

    def guarded_send(request: Any, **kwargs: Any):
        nonlocal count
        parsed = _checked_url(request.url)
        pair = (request.method.upper(), parsed.path)
        allowed = (
            parsed.hostname == "idmsa.apple.com" and pair in allowed_auth
        ) or (parsed.hostname == "setup.icloud.com" and pair in allowed_setup)
        if validate_only:
            allowed = parsed.hostname == "setup.icloud.com" and pair in allowed_setup
        if not allowed:
            raise SafeError("Apple requested an authentication operation outside the reviewed allowlist.")
        count += 1
        if count > (2 if validate_only else 20) or time.monotonic() > deadline:
            raise SafeError("Apple authentication exceeded its bounded request budget.")
        request.headers["Accept-Encoding"] = "identity"
        kwargs.update(timeout=_TIMEOUT, stream=True, allow_redirects=False, proxies={}, verify=True)
        # Record only an allowlisted operation and numeric status/timing. Never
        # retain URLs, headers, account names, cookies or response bodies.
        started = time.monotonic()
        event = {"operation": parsed.path.rsplit("/", 1)[-1]}
        if trace is not None:
            trace.append(event)
        try:
            response = original_send(request, **kwargs)
        except Exception as error:
            event["transport"] = _read_error_category(error)
            event["elapsed_seconds"] = round(time.monotonic() - started, 2)
            raise
        event["status"] = response.status_code
        event["elapsed_seconds"] = round(time.monotonic() - started, 2)
        try:
            if response.status_code == 429 or 500 <= response.status_code <= 599:
                # pyicloud wraps these in FailedLoginException too. Stop here
                # so an outage never triggers the token-login fallback or a
                # request for new credentials, and never saves error cookies.
                raise SafeError(f"apple_auth_service_unavailable_http_{response.status_code}"
                                f"_phase_{event['operation']}")
            if 300 <= response.status_code < 400:
                raise SafeError("Apple authentication requested an unsupported redirect.")
            body = _read_bounded(response, AUTH_BODY_LIMIT, min(deadline, time.monotonic() + 30))
            response._content = body
            response._content_consumed = True
            return response
        finally:
            response.close()

    session.trust_env = False
    session.verify = True
    session.send = guarded_send


def _cached_auth_failure(error: Exception, trace: list[dict[str, Any]]) -> str:
    categories = {
        "PyiCloudAccountLockedException": "apple_account_locked_review_in_official_client",
        "PyiCloud2FARequiredException": "apple_cached_session_requires_2fa",
        "PyiCloudAcceptTermsException": "apple_cached_session_requires_terms_review",
        "PyiCloudConnectionException": "apple_cached_session_connection_failed",
        "PyiCloudServiceUnavailable": "apple_cached_service_unavailable",
    }
    name = type(error).__name__
    if name in categories and name != "PyiCloudConnectionException":
        return categories[name]
    if trace:
        last = trace[-1]
        if "transport" in last:
            return f"apple_cached_auth_{last['transport']}_phase_{last['operation']}"
        status = last.get("status")
        if type(status) is int and status >= 400:
            return f"apple_cached_auth_http_{status}_phase_{last['operation']}"
    # The pinned package wraps API errors, including 5xx, as failed logins.
    # Inspect the structured cause; never stringify the secret-bearing error.
    current: BaseException | None = error
    for _ in range(8):
        if current is None:
            break
        code = getattr(current, "code", None)
        if type(code) is int and 400 <= code <= 599:
            return f"apple_cached_auth_http_{code}"
        current = current.__cause__
    if name == "PyiCloudFailedLoginException":
        return "apple_cached_auth_failed_without_http_status"
    return categories.get(name, "apple_cached_session_unexpected_failure")


def _read_error_category(error: Exception) -> str:
    if isinstance(error, (json.JSONDecodeError, UnicodeDecodeError)):
        return "invalid_metadata_json"
    try:
        from requests import exceptions as http_errors
    except ImportError:
        return "unexpected_read_error"
    if isinstance(error, http_errors.SSLError):
        return "tls_verification_or_handshake_failed"
    if isinstance(error, http_errors.ConnectTimeout):
        return "connection_timeout"
    if isinstance(error, http_errors.ReadTimeout):
        return "read_timeout"
    if isinstance(error, http_errors.Timeout):
        return "connection_or_read_timeout"
    if isinstance(error, (http_errors.ChunkedEncodingError, http_errors.ContentDecodingError)):
        return "incomplete_or_invalid_http_body"
    if isinstance(error, http_errors.ConnectionError):
        # Requests and urllib3 can wrap a resolver error. Inspect types only.
        pending = [error]
        seen = set()
        while pending and len(seen) < 12:
            cause = pending.pop()
            if id(cause) in seen:
                continue
            seen.add(id(cause))
            if isinstance(cause, socket.gaierror):
                return "dns_resolution_failed"
            pending.extend(
                item for item in (cause.__cause__, cause.__context__, *cause.args)
                if isinstance(item, BaseException)
            )
        return "connection_failed"
    if isinstance(error, http_errors.RequestException):
        return "http_request_failed"
    if isinstance(error, OSError):
        return "local_io_failed"
    return "unexpected_read_error"


@contextmanager
def _catalogue_deadline(seconds: int):
    # This optional extended wait is supported only in the single-run CLI.
    # Interrupt the whole operation, including response headers and idle reads.
    if threading.current_thread() is not threading.main_thread() or any(signal.getitimer(signal.ITIMER_REAL)):
        raise SafeError("extended_catalogue_wait_requires_an_unshared_main_thread_timer")

    def interrupt(_signum, _frame):
        raise SafeError("catalogue_total_time_limit")

    previous = signal.signal(signal.SIGALRM, interrupt)
    try:
        signal.setitimer(signal.ITIMER_REAL, seconds)
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def _operation(method):
    @functools.wraps(method)
    def guarded(self, *args, **kwargs):
        if self._failed or self._closed:
            raise SafeError("Apple reader is paused; investigate before starting a new session.")
        try:
            with _quiet_dependencies():
                return method(self, *args, **kwargs)
        except PhotoError:
            raise  # The session is healthy: later photos can still be read.
        except SafeError as error:
            self._failed = True
            raise SafeError(f"Apple {method.__name__}: {error}") from None
        except (KeyboardInterrupt, SystemExit):
            self._failed = True
            raise
        except Exception as error:
            self._failed = True
            category = _read_error_category(error)
            self._retryable_timeout = category in ("connection_timeout", "read_timeout")
            raise SafeError(f"Apple {method.__name__}: {category}. No automatic retry was made.") from None
    return guarded


class AppleReader:
    """A single bounded discovery/download session; no scheduling or retries."""

    def __init__(
        self,
        session: Any,
        service_root: str,
        dsid: str | int,
        params: dict[str, Any] | None = None,
        *,
        media_session: Any,
        request_interval: float = 1.0,
        bandwidth_bytes_per_second: int = 512 * 1024,
        tcp_mss: int | None = None,
    ):
        self._root = _stream_url(service_root)
        if type(dsid) is int and dsid > 0:
            dsid = str(dsid)
        if not isinstance(dsid, str) or not re.fullmatch(r"[0-9]{1,32}", dsid):
            raise SafeError("Apple account discovery did not return a valid identity.")
        self._dsid = dsid
        # Only the reviewed web-client parameters are forwarded.
        self._params = {
            key: value for key, value in (params or {}).items()
            if key in ("clientBuildNumber", "clientMasteringNumber", "clientId")
            and isinstance(value, str) and len(value) <= 200
        }
        self._params["dsid"] = dsid
        if media_session is session:
            raise SafeError("Media downloads require a separate cookie-free session.")
        self._session = session
        self._media = media_session
        for transport in (session, media_session):
            transport.trust_env = False
            transport.verify = True
            _install_apple_transport(transport, tcp_mss)
        if hasattr(media_session, "cookies") and len(media_session.cookies):
            raise SafeError("Media downloads require a cookie-free session.")
        if not isinstance(request_interval, (int, float)) or not 0 <= request_interval <= 10:
            raise SafeError("Invalid Apple request interval.")
        if type(bandwidth_bytes_per_second) is not int or not 0 <= bandwidth_bytes_per_second <= 1024 * 1024:
            raise SafeError("Invalid Apple bandwidth ceiling.")
        self._interval = request_interval
        self._bandwidth = bandwidth_bytes_per_second
        self._last_request = 0.0
        self._albums: dict[str, dict[str, Any]] = {}
        self._assets: dict[tuple[str, str], dict[str, Any]] = {}
        self.last_discovery: dict[str, int] = {}
        self._metadata_wait_seconds = _TIMEOUT[1]
        self._retryable_timeout = False
        self._failed = False
        self._closed = False

    @classmethod
    def auth(
        cls,
        session_dir: str | Path,
        user: str | None,
        password: str | None = None,
        code_callback: Callable[[], str] | None = None,
        *,
        cached_only: bool = False,
        tcp_mss: int | None = None,
        _service_factory: Callable[..., Any] | None = None,
        _http_factory: Callable[[], Any] | None = None,
    ) -> "AppleReader":
        """Prompt secrets on a TTY, or accept them in memory; never argv/env/logs.

        The cache-only path validates one existing pair of private session files.
        It cannot log in, send verification codes or fall back to credentials.
        """
        api = None
        transports = []
        auth_trace: list[dict[str, Any]] = []
        try:
            directory = _private_directory(session_dir, create=True)
            entries = list(islice(directory.iterdir(), 17))
            if len(entries) > 16:
                raise SafeError("The Apple session directory is not an isolated bounded state directory.")
            for entry in entries:
                info = entry.lstat()
                if (
                    not stat.S_ISREG(info.st_mode)
                    or info.st_nlink != 1
                    or info.st_mode & 0o077
                    or (hasattr(os, "getuid") and info.st_uid != os.getuid())
                ):
                    raise SafeError("Apple session state must contain private regular files only.")
            if cached_only:
                # The dependency derives both basenames by stripping non-word
                # characters from the account name. The stem is only a local
                # lookup handle: the permitted request validates the cookie.
                names = {entry.name for entry in entries}
                stems = [entry.stem for entry in entries if entry.suffix == ".session"]
                if (user is not None or password is not None or code_callback is not None
                    or len(stems) != 1 or not re.fullmatch(r"\w{1,254}", stems[0])
                    or names != {stems[0] + ".session", stems[0] + ".cookiejar"}):
                    raise SafeError("exactly_one_private_apple_session_required")
                user = stems[0]
            else:
                if not isinstance(user, str) or not user or len(user) > 254 or any(char.isspace() for char in user):
                    raise SafeError("Provide the selected Apple account name locally.")
                if password is None:
                    password = prompt_secret("Apple account password (hidden): ")
                if not isinstance(password, str) or not password:
                    raise SafeError("An Apple password is required for this authentication attempt.")
            with _quiet_dependencies():
                if _service_factory is None:
                    if importlib.metadata.version("pyicloud") != PYICLOUD_VERSION:
                        raise SafeError("The Apple reader requires the reviewed pyicloud version 2026.11.2.")
                    from pyicloud import PyiCloudService
                    _service_factory = PyiCloudService
                if _http_factory is None:
                    import requests
                    _http_factory = requests.Session
                api = _service_factory(
                    user, password,
                    cookie_directory=str(directory), verify=True,
                    accept_terms=False, refresh_interval=None,
                    with_family=False, locate=False, authenticate=False,
                )
                _install_auth_guard(api.session, validate_only=cached_only, trace=auth_trace,
                                    tcp_mss=tcp_mss)
                if cached_only:
                    if not api._try_reuse_cached_session(force_refresh=False, pause_2fa=False):
                        # validate can return a reduced, untrusted service map.
                        # Rehydrate only with the existing session and trust
                        # tokens, without SRP, credentials or a 2FA fallback.
                        if not api.session.data.get("session_token") or not api.session.data.get("trust_token"):
                            raise SafeError("saved_apple_session_not_trusted")
                        api._authenticate_with_token(require_trust=True)
                    if api.data.get("termsUpdateNeeded"):
                        raise SafeError("apple_account_requires_terms_review_in_official_client")
                    api._update_state()
                else:
                    cls._authenticate(api, code_callback)
                if api.requires_2fa or api.requires_2sa or not api.is_trusted_session:
                    raise SafeError("Apple authentication is incomplete; the reader remains paused.")
                # get_webservice_url only consults the authenticated service map.
                # Crucially, do not access api.photos (implicit PCS consent).
                root = api.get_webservice_url("sharedstreams")
                dsid = api.data.get("dsInfo", {}).get("dsid")
                read_session, media_session = _http_factory(), _http_factory()
                transports = [read_session, media_session]
                read_session.cookies = copy.deepcopy(api.session.cookies)
                read_session.headers.update({
                    "User-Agent": api.session.headers.get("User-Agent", "icloud-immich/1"),
                    "Origin": "https://www.icloud.com",
                    "Referer": "https://www.icloud.com/",
                })
                return cls(read_session, root, dsid, dict(api.params), media_session=media_session,
                           tcp_mss=tcp_mss)
        except SafeError:
            for transport in transports:
                transport.close()
            raise
        except Exception as error:
            for transport in transports:
                transport.close()
            if cached_only:
                raise SafeError(_cached_auth_failure(error, auth_trace)) from None
            raise SafeError("Apple authentication could not complete safely. No credentials or response body were recorded; use an official Apple client to inspect the account.") from None
        finally:
            password = None
            if api is not None:
                # Never retain a password for implicit reauthentication.
                api._password_raw = None
                try:
                    api.session.close()
                except Exception:
                    pass

    @staticmethod
    def _authenticate(api, code_callback):
        # Suppress automatic dispatch until regular challenge discovery has
        # populated the options. Paused-token login may skip that discovery.
        request_code = api.request_2fa_code
        api.request_2fa_code = lambda: False
        try:
            api.authenticate(pause_2fa=False)
        finally:
            api.request_2fa_code = request_code
        if api.requires_2fa:
            if api.security_key_names:
                raise SafeError("Security-key authentication is outside the reviewed flow.")
            if api._supports_trusted_device_bridge():
                raise SafeError("Apple requires its newer trusted-device authentication bridge, which is not supported.")
            if not api.request_2fa_code():
                raise SafeError("Apple did not provide a supported code authentication flow.")
            code = prompt_secret("Apple verification code (hidden): ") if code_callback is None else code_callback()
            if not isinstance(code, str) or not re.fullmatch(r"[0-9]{6}", code):
                raise SafeError("Apple verification code must contain six digits.")
            if not api.validate_2fa_code(code):
                raise SafeError("Apple verification failed. No retry was made.")
        elif api.requires_2sa:
            raise SafeError("Legacy two-step Apple authentication is outside the reviewed flow.")

    def _pace(self):
        remaining = self._interval - (time.monotonic() - self._last_request)
        if remaining > 0:
            time.sleep(remaining)
        self._last_request = time.monotonic()

    def set_metadata_wait(self, seconds: int) -> None:
        self._metadata_wait_seconds = _positive_limit(seconds, MAX_CATALOG_WAIT_SECONDS, "Metadata wait")

    def resume_timed_out_read(self) -> None:
        if self._closed or not self._failed or not self._retryable_timeout:
            raise SafeError("apple_read_failure_not_retryable")
        self._retryable_timeout = False
        self._failed = False

    def _post(self, url: str, payload: dict[str, Any], *, read_timeout: int | None = None) -> dict[str, Any]:
        timeout = self._metadata_wait_seconds if read_timeout is None else read_timeout
        deadline = (nullcontext() if any(signal.getitimer(signal.ITIMER_REAL))
                    else _catalogue_deadline(timeout + 10))
        with deadline:
            return self._post_response(url, payload, read_timeout=timeout)

    def _post_response(self, url: str, payload: dict[str, Any], *, read_timeout: int) -> dict[str, Any]:
        self._pace()
        response = self._session.post(
            url, params=self._params, json=payload,
            headers={"Content-Type": "plain/text", "Accept-Encoding": "identity"},
            timeout=(_TIMEOUT[0], read_timeout), stream=True, allow_redirects=False,
        )
        try:
            status = response.status_code
            if type(status) is not int or not 100 <= status <= 599:
                raise SafeError("Invalid metadata HTTP status.")
            if status != 200:
                raise SafeError(f"Metadata HTTP {status}. The reader is paused.")
            raw = _read_bounded(response, JSON_LIMIT, time.monotonic() + 30)
            result = json.loads(raw)
            if not isinstance(result, dict):
                raise SafeError("Apple returned an unsupported metadata schema.")
            if any(key in result for key in ("error", "errorCode", "errorMessage", "serviceErrors")):
                raise SafeError("Apple reported an error; the reader is paused.")
            return result
        finally:
            response.close()

    @_operation
    def list_albums(self, max_albums: int = MAX_ALBUMS, *, wait_seconds: int | None = None) -> list[dict[str, Any]]:
        maximum = _positive_limit(max_albums, MAX_ALBUMS, "Album discovery limit")
        url = f"{self._root}/{self._dsid}/sharedstreams/webgetalbumslist"
        if wait_seconds is None:
            result = self._post(url, {})
        else:
            wait = _positive_limit(wait_seconds, MAX_CATALOG_WAIT_SECONDS, "Catalogue wait in seconds")
            with _catalogue_deadline(wait + 10):
                result = self._post(url, {}, read_timeout=wait)
        albums = result.get("albums")
        if not isinstance(albums, list) or len(albums) > maximum:
            raise SafeError("Apple album catalogue is unsupported or exceeds the discovery limit.")
        found = {}
        entries = []
        identities = Counter(_identifier(album.get("albumguid")) for album in albums if isinstance(album, dict))
        for album in albums:
            if not isinstance(album, dict) or not isinstance(album.get("attributes"), dict):
                raise SafeError("Apple returned an unsupported album schema.")
            attrs = album["attributes"]
            ident = _identifier(album.get("albumguid"))
            public = attrs.get("ispublic")
            observed_shape = _privacy_field_shape(attrs, "ispublic")
            # This legacy endpoint sends "0"/"1" as text. A "0" that comes with
            # a public link is contradictory and is rejected just below.
            if public in ("0", "1"):
                public = public == "1"
            privacy_known = type(public) is bool
            entry = {
                "id": ident,
                "name": _text(attrs.get("name")),
                "sharing_type": _text(album.get("sharingtype"), 80),
                "is_public": public if privacy_known else None,
            }
            if identities[ident] > 1:
                entry["issue"] = "duplicate_album_id"
            elif not privacy_known or (public is False and album.get("publicurl") not in (None, "")):
                entry["issue"] = "privacy_unverified"
                entry["privacy_shape"] = observed_shape
                if "isPublic" in attrs:
                    entry["alternate_privacy_shape"] = _privacy_field_shape(attrs, "isPublic")
            # Pending invitations and public albums are never resolved to a media URL.
            entry["readable"] = ("issue" not in entry and public is False
                                 and entry["sharing_type"].lower() in ("owned", "subscribed"))
            if entry["readable"]:
                try:
                    entry["_location"] = _stream_url(album.get("albumlocation"), album_location=True)
                    entry["_ctag"] = _text(album.get("albumctag"), 512)
                except SafeError:
                    entry["readable"] = False
                    entry["issue"] = "unverified_album_location"
            if identities[ident] == 1:
                found[ident] = entry
            entries.append({key: value for key, value in entry.items() if not key.startswith("_")})
        self._albums = found
        self._assets = {}
        return entries

    def _album(self, album_id: str) -> dict[str, Any]:
        ident = _identifier(album_id)
        if ident not in self._albums:
            raise SafeError("Discover the selected Apple album before reading its assets.")
        album = self._albums[ident]
        if album["is_public"] is not False or not album["readable"]:
            raise SafeError("Only private albums with an already accepted invitation can be read.")
        return album

    @_operation
    def count_assets(self, album_id: str) -> int:
        album = self._album(album_id)
        result = self._post(album["_location"] + "webgetassetcount", {"albumguid": album["id"]})
        value = result.get("albumassetcount")
        if isinstance(value, str) and re.fullmatch(r"[0-9]{1,9}", value):
            value = int(value)
        if type(value) is not int or value < 0:
            raise SafeError("Apple returned an unsupported album asset count.")
        return value

    @staticmethod
    def _field(record: dict[str, Any], key: str) -> Any:
        field = record["fields"].get(key)
        if field is None:
            return None
        if not isinstance(field, dict) or "value" not in field:
            raise SafeError("Apple returned an unsupported asset field.")
        return field["value"]

    def _asset_metadata(self, master: dict[str, Any], asset: dict[str, Any], *,
                        jpeg_only: bool = False, max_jpeg_bytes: int = MAX_FILE_BYTES) -> dict[str, Any] | None:
        if jpeg_only and self._field(master, "resOriginalFileType") in (
            "public.mpeg-4", "com.apple.quicktime-movie", "public.movie",
        ):
            return None
        ident = _record_identifier(asset.get("recordName"))
        encoded = self._field(master, "filenameEnc")
        if not isinstance(encoded, str) or len(encoded) > 2048:
            raise SafeError("Apple asset filename is missing or unsupported.")
        try:
            filename = base64.b64decode(encoded, validate=True).decode("utf-8")
        except (ValueError, UnicodeError, binascii.Error):
            raise SafeError("Apple returned an invalid asset filename.") from None
        filename = _text(filename, 255)
        if "/" in filename or "\\" in filename or filename in (".", ".."):
            raise SafeError("Apple returned an unsafe asset filename.")
        created = self._field(master, "originalCreationDate")
        created_at = None
        if created is not None:
            if type(created) not in (int, float) or not math.isfinite(created):
                raise SafeError("Apple returned an invalid asset timestamp.")
            try:
                created_at = datetime.fromtimestamp(created / 1000, timezone.utc).isoformat().replace("+00:00", "Z")
            except (ValueError, OverflowError, OSError):
                raise SafeError("Apple returned an invalid asset timestamp.") from None
        selected = None
        for prefix, quality in (("resOriginal", "original"), ("resJPEGMed", "medium")):
            resource = self._field(master, prefix + "Res")
            if resource is None:
                continue
            if not isinstance(resource, dict) or "downloadURL" not in resource:
                raise SafeError("Apple returned an unsupported download resource.")
            file_type = self._field(master, prefix + "FileType")
            if jpeg_only and file_type != "public.jpeg":
                continue
            if jpeg_only:
                # The JPEG resource can omit a usable size. The GET must then
                # announce a valid Content-Length before any file is opened or
                # body consumed.
                try:
                    size = _media_size(resource.get("size"))
                except _UnverifiedMediaSize:
                    size = None
            else:
                token_size = _media_size(resource.get("size"))
                size = _media_size(self._field(master, prefix + "FileSize"))
                if size is None:
                    size = token_size
                elif token_size is not None and token_size != size:
                    raise _UnverifiedMediaSize("Apple returned conflicting asset sizes.")
            if jpeg_only and size is not None and size > max_jpeg_bytes:
                continue
            url = _cdn_url(resource["downloadURL"])
            selected = {
                "size": size,
                "type": {"public.jpeg": "image/jpeg", "public.png": "image/png", "public.heic": "image/heic", "public.mpeg-4": "video/mp4", "com.apple.quicktime-movie": "video/quicktime"}.get(file_type),
                "quality": quality,
                "_url": url,
            }
            break
        if selected is None:
            if jpeg_only:
                return None
            raise SafeError("Apple asset has no supported download resource.")
        if jpeg_only and not filename.lower().endswith((".jpg", ".jpeg")):
            filename = filename + ".jpg"
        return {"id": ident, "filename": filename, "created_at": created_at, **selected}

    @_operation
    def list_assets(self, album_id: str, limit: int = 20, *, skip_unverified_sizes: bool = False,
                    jpeg_only: bool = False, start_offset: int = 0,
                    max_jpeg_bytes: int = MAX_FILE_BYTES) -> list[dict[str, Any]]:
        maximum = _positive_limit(limit, 100, "Asset discovery limit")
        if type(start_offset) is not int or not 0 <= start_offset <= 100_000:
            raise SafeError("invalid_asset_page_offset")
        _positive_limit(max_jpeg_bytes, MAX_FILE_BYTES_CEILING, "JPEG byte budget")
        album = self._album(album_id)
        self._assets = {}
        found: list[dict[str, Any]] = []
        excluded_sizes = excluded_renditions = 0
        seen: set[str] = set()
        offset = start_offset
        end_offset = start_offset + maximum
        while offset < end_offset:
            page_size = min(10, end_offset - offset)
            result = self._post(album["_location"] + "webgetassets", {
                "albumguid": album["id"], "albumctag": album["_ctag"],
                "offset": str(offset), "limit": str(offset + page_size),
            })
            if "albumctag" in result and result["albumctag"] != album["_ctag"]:
                raise SafeError("Apple album changed during discovery; restart discovery after review.")
            records = result.get("records")
            if not isinstance(records, list) or len(records) > page_size * 2:
                raise SafeError("Apple asset page is unsupported or exceeds its bound.")
            if not records:
                break
            masters: dict[str, dict[str, Any]] = {}
            assets = []
            for record in records:
                if not isinstance(record, dict) or not isinstance(record.get("fields"), dict):
                    raise SafeError("Apple returned an unsupported asset record.")
                ident = _record_identifier(record.get("recordName"))
                if record.get("recordType") == "CPLMaster":
                    if ident in masters:
                        raise SafeError("Apple returned a duplicated master record.")
                    masters[ident] = record
                elif record.get("recordType") == "CPLAsset":
                    assets.append(record)
                else:
                    raise SafeError("Apple returned an unsupported asset record type.")
            if not assets or len(assets) > page_size:
                raise SafeError("Apple asset pagination could not be established safely.")
            used_masters = set()
            for asset in assets:
                reference = self._field(asset, "masterRef")
                if not isinstance(reference, dict):
                    raise SafeError("Apple asset reference is missing.")
                master_id = _record_identifier(reference.get("recordName"))
                if master_id not in masters:
                    raise SafeError("Apple asset page contains an unmatched reference.")
                identity = _record_identifier(asset.get("recordName"))
                if identity in seen:
                    raise SafeError("Apple repeated an asset during pagination; the reader is paused.")
                seen.add(identity)
                used_masters.add(master_id)
                try:
                    item = self._asset_metadata(masters[master_id], asset, jpeg_only=jpeg_only,
                                                max_jpeg_bytes=max_jpeg_bytes)
                except _UnverifiedMediaSize:
                    if not skip_unverified_sizes:
                        raise
                    excluded_sizes += 1
                    continue
                if item is None:
                    excluded_renditions += 1
                    continue
                found.append(item)
            if used_masters != set(masters):
                raise SafeError("Apple asset page contains an unmatched master.")
            offset += len(assets)
            if len(assets) < page_size:
                break
        self._assets = {(album["id"], item["id"]): item for item in found}
        self.last_discovery = {"examined": offset - start_offset, "unverified_sizes": excluded_sizes,
                               "no_bounded_jpeg_rendition": excluded_renditions}
        return [{key: value for key, value in item.items() if not key.startswith("_")} for item in found]

    @_operation
    def download_one(
        self, album_id: str, asset_id: str, destination: str | Path,
        max_bytes: int = MAX_FILE_BYTES,
        *, allow_header_size: bool = False,
    ) -> dict[str, Any]:
        maximum = _positive_limit(max_bytes, MAX_FILE_BYTES_CEILING, "Download byte limit")
        self._album(album_id)
        item = self._assets.get((album_id, _record_identifier(asset_id)))
        if item is None:
            raise SafeError("Discover this asset in the same bounded session before downloading it.")
        if item["type"] != "image/jpeg" or not item["filename"].lower().endswith((".jpg", ".jpeg")):
            raise SafeError("Only JPEG photographs can be downloaded.")
        expected = item["size"]
        if (item["created_at"] is None or (expected is None and not allow_header_size)
            or (expected is not None and expected > maximum)):
            raise SafeError("Asset date/size is unknown or the asset exceeds the byte limit.")
        dest = Path(destination).expanduser().absolute()
        parent = _private_directory(dest.parent, create=False)
        if dest.name in ("", ".", ".."):
            raise SafeError("A new destination filename is required.")
        self._pace()
        response = self._media.get(
            _cdn_url(item["_url"]), headers={"Accept-Encoding": "identity"},
            timeout=(_TIMEOUT[0], self._metadata_wait_seconds), stream=True, allow_redirects=False,
        )
        dir_fd = None
        created_file = False
        file_identity = None
        succeeded = False
        try:
            if response.status_code != 200:
                raise SafeError("Apple download failed or its URL expired. No retry was made.")
            announced = _content_length(response, sys.maxsize)
            if announced is not None and announced > maximum:
                raise PhotoTooLarge("photo_exceeds_MAX_FILE_MIB")
            if expected is None:
                if announced is None or announced < 1:
                    raise SafeError("Apple did not announce the bounded JPEG length.")
                expected = announced
            elif announced is not None and announced != expected:
                raise SafeError("Apple download size differs from the discovered asset.")
            media_type = response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
            if media_type not in ("image/jpeg", "application/octet-stream", "binary/octet-stream"):
                raise SafeError("Apple did not return the expected JPEG media type.")
            dir_fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            descriptor = os.open(dest.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=dir_fd)
            created_file = True
            opened = os.fstat(descriptor)
            file_identity = (opened.st_dev, opened.st_ino)
            digest = hashlib.sha256()
            total = 0
            started = time.monotonic()
            with os.fdopen(descriptor, "wb") as handle:
                for chunk in response.iter_content(chunk_size=CHUNK_SIZE):
                    if time.monotonic() - started > max(90, maximum / (512 * 1024) + 60):
                        raise SafeError("Apple download exceeded its time budget.")
                    if not chunk:
                        continue
                    if not isinstance(chunk, bytes) or len(chunk) > CHUNK_SIZE:
                        raise SafeError("Apple download did not respect bounded streaming.")
                    total += len(chunk)
                    if total > maximum or total > expected:
                        raise SafeError("Apple download exceeded the expected byte limit.")
                    handle.write(chunk)
                    digest.update(chunk)
                    if self._bandwidth:
                        delay = total / self._bandwidth - (time.monotonic() - started)
                        if delay > 0:
                            time.sleep(delay)
                # The caller checks the format: a complete file that is not a
                # plain JPEG is a problem of that photo, not of the transfer.
                if total != expected:
                    raise SafeError("Apple download is truncated.")
                handle.flush()
                os.fsync(handle.fileno())
            succeeded = True
            return {
                **{key: value for key, value in item.items() if not key.startswith("_")},
                "path": str(parent / dest.name), "size": total, "sha256": digest.hexdigest(),
            }
        finally:
            response.close()
            if dir_fd is not None:
                try:
                    if created_file and not succeeded:
                        # Only an exclusively created staging file is removed.
                        current = os.stat(dest.name, dir_fd=dir_fd, follow_symlinks=False)
                        if stat.S_ISREG(current.st_mode) and (current.st_dev, current.st_ino) == file_identity:
                            os.unlink(dest.name, dir_fd=dir_fd)
                finally:
                    os.close(dir_fd)

    def close(self) -> None:
        """Close this reader's sockets; do not log out/revoke account sessions."""
        self._closed = True
        self._assets.clear()
        self._albums.clear()
        self._session.close()
        self._media.close()
