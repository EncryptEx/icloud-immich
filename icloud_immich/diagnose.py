"""One cached-cookie validation against a private disposable copy; no login."""

import hashlib
import importlib.metadata
import os
from pathlib import Path
import stat
import tempfile

from .apple import (PYICLOUD_VERSION, _private_directory, _quiet_dependencies,
                    _install_auth_guard, _cached_auth_failure)
from .errors import SafeError


def diagnose(directory, *, tcp_mss=None):
    directory = _private_directory(directory, create=False)
    entries = list(directory.iterdir())
    sessions = [p for p in entries if p.suffix == ".session"]
    if len(sessions) != 1 or {p.name for p in entries} != {
        sessions[0].name, sessions[0].stem + ".cookiejar",
    }:
        raise SafeError("exactly_one_private_apple_session_required")
    fingerprints = {}
    trace = []
    with tempfile.TemporaryDirectory(prefix="apple-session-diagnostic-") as temporary:
        for source in entries:
            fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW)
            with os.fdopen(fd, "rb") as handle:
                info = os.fstat(handle.fileno())
                if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or info.st_uid != os.getuid() or info.st_mode & 0o077
                    or info.st_size > 256 * 1024):
                    raise SafeError("invalid_private_session_file")
                data = handle.read(256 * 1024 + 1)
            if len(data) > 256 * 1024:
                raise SafeError("private_session_file_exceeds_diagnostic_bound")
            fingerprints[source] = hashlib.sha256(data).digest()
            target = Path(temporary) / source.name
            copied = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(copied, "wb") as handle:
                handle.write(data)
        with _quiet_dependencies():
            if importlib.metadata.version("pyicloud") != PYICLOUD_VERSION:
                raise SafeError("reviewed_pyicloud_version_required")
            from pyicloud import PyiCloudService
            api = PyiCloudService(sessions[0].stem, None, cookie_directory=temporary,
                                 authenticate=False, accept_terms=False, refresh_interval=None,
                                 with_family=False, locate=False, verify=True)
            try:
                _install_auth_guard(api.session, validate_only=True, trace=trace, tcp_mss=tcp_mss)
                if not api.session.cookies.get("X-APPLE-WEBAUTH-TOKEN"):
                    result = {"classification": "no_usable_web_auth_cookie"}
                else:
                    # This method issues only POST /validate. In particular it
                    # never invokes authenticate(), accountLogin, SRP or 2FA.
                    data = api._validate_token()
                    if not isinstance(data, dict):
                        raise SafeError("unsupported_validation_schema")
                    result = {
                        "classification": "validation_returned_metadata",
                        "trusted_browser": data.get("hsaTrustedBrowser") is True,
                        "trust_flag_present": "hsaTrustedBrowser" in data,
                        "challenge_required": data.get("hsaChallengeRequired") is True,
                        "terms_review_required": data.get("termsUpdateNeeded") is True,
                        "sharedstreams_available": bool(data.get("webservices", {}).get("sharedstreams")),
                    }
            except SafeError as error:
                # SafeError originates in our allowlist/size/transport guards.
                result = {"classification": str(error)}
            except Exception as error:
                result = {"classification": _cached_auth_failure(error, trace)}
            finally:
                api._password_raw = None
                api.session.close()
    result.update(auth_requests=trace, immich_contacted=False, login_attempted=False)
    result["original_session_unchanged"] = all(
        hashlib.sha256(path.read_bytes()).digest() == digest
        for path, digest in fingerprints.items())
    return result
