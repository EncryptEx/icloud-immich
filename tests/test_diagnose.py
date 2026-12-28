"""Offline diagnostics use copies and send exactly one validation request."""

import importlib.util
import json
from pathlib import Path
import socket
import tempfile
import unittest
from unittest.mock import patch

from icloud_immich.diagnose import diagnose
from icloud_immich.errors import SafeError


@unittest.skipUnless(importlib.util.find_spec("pyicloud"), "optional dependency absent")
class DiagnosticTests(unittest.TestCase):
    def test_validate_only_preserves_originals_and_reports_status_without_secrets(self):
        import requests
        from pyicloud.cookie_jar import PyiCloudCookieJar

        for status in (200, 401, 503):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                session = root / "synthetic.session"
                session.write_text(json.dumps({"session_token": "secret-token", "client_id": "synthetic"}))
                session.chmod(0o600)
                cookie = root / "synthetic.cookiejar"
                jar = PyiCloudCookieJar(str(cookie))
                jar.set("X-APPLE-WEBAUTH-TOKEN", "secret-cookie", domain=".icloud.com", path="/")
                jar.save()
                cookie.chmod(0o600)
                before = {p.name: p.read_bytes() for p in root.iterdir()}
                calls = []

                def send(_session, request, **kwargs):
                    calls.append(request.url)
                    self.assertEqual(request.method, "POST")
                    self.assertEqual(request.url, "https://setup.icloud.com/setup/ws/1/validate")
                    response = requests.Response()
                    response.status_code = status
                    response.headers["Content-Type"] = "application/json"
                    response._content = json.dumps({
                        "hsaTrustedBrowser": False,
                        "webservices": {},
                        "sensitive": "secret-response",
                    }).encode()
                    response._content_consumed = True
                    return response

                with patch.object(socket.socket, "connect", side_effect=AssertionError("no network")), \
                     patch.object(socket, "getaddrinfo", side_effect=AssertionError("no DNS")), \
                     patch.object(requests.Session, "send", send):
                    result = diagnose(root)
                self.assertEqual(len(calls), 1)
                self.assertTrue(result["original_session_unchanged"])
                self.assertFalse(result["login_attempted"])
                self.assertFalse(result["immich_contacted"])
                self.assertNotIn("secret", json.dumps(result))
                self.assertEqual(before, {p.name: p.read_bytes() for p in root.iterdir()})
                if status == 200:
                    self.assertEqual(result["classification"], "validation_returned_metadata")
                    self.assertFalse(result["trusted_browser"])
                else:
                    self.assertIn(f"http_{status}", result["classification"])

    def test_symlink_session_is_rejected_without_network(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            original = root / "target"
            original.write_text("secret")
            (root / "synthetic.session").symlink_to(original)
            with self.assertRaises(SafeError):
                diagnose(root)
