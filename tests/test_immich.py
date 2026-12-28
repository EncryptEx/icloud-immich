"""Loopback-only adapter tests. No production service or real key is used."""

import email.parser
import email.policy
import hashlib
import http.client
import http.server
import json
import queue
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from icloud_immich.errors import AmbiguousWrite, SafeError
from icloud_immich.immich import ImmichClient


ASSET = "11111111-1111-4111-8111-111111111111"
OTHER = "22222222-2222-4222-8222-222222222222"
OWNER = {"role": "owner", "user": {"id": "44444444-4444-4444-8444-444444444444"}}
ALBUM = "33333333-3333-4333-8333-333333333333"
STAMP = "2026-01-02T03:04:05Z"
FAKE_KEY = "synthetic-test-key"


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        self.handle_request()

    def do_POST(self):
        self.handle_request()

    def do_PUT(self):
        self.handle_request()

    def handle_request(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        self.server.captured.append((self.command, self.path, dict(self.headers), body))
        try:
            action = self.server.answers.get_nowait()
        except queue.Empty:
            action = {"status": 500, "body": {"unexpected": True}}
        if before_reply := action.get("before_reply"):
            before_reply()
        if action.get("drop"):
            self.connection.shutdown(socket.SHUT_RDWR)
            self.connection.close()
            return
        if action.get("delay"):
            time.sleep(action["delay"])
        value = action.get("body", {})
        raw = value if isinstance(value, bytes) else json.dumps(value).encode()
        try:
            self.send_response(action.get("status", 200))
            self.send_header("Content-Type", "application/json")
            if not action.get("omit_length"):
                self.send_header("Content-Length", str(len(raw)))
            for name, value in action.get("headers", {}).items():
                self.send_header(name, value)
            self.end_headers()
            if action.get("trickle"):
                for byte in raw:
                    self.wfile.write(bytes([byte]))
                    self.wfile.flush()
                    time.sleep(action["trickle"])
            else:
                self.wfile.write(raw)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass


class ImmichTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.server.daemon_threads = True
        cls.server.answers = queue.Queue()
        cls.server.captured = []
        cls.worker = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.worker.start()
        cls.base = f"http://127.0.0.1:{cls.server.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.worker.join(timeout=2)

    def setUp(self):
        self.server.captured.clear()
        while not self.server.answers.empty():
            self.server.answers.get_nowait()
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.file = Path(self.temporary.name) / "synthetic.jpg"
        self.file.write_bytes(b"\xff\xd8\xff" + b"synthetic-only" * 100)

    def client(self, **kwargs):
        return ImmichClient(self.base, FAKE_KEY, min_interval=0, **kwargs)

    def answer(self, body, status=200, **kwargs):
        self.server.answers.put({"body": body, "status": status, **kwargs})

    def upload(self, client):
        return client.upload(self.file, "Platja d'estiu.jpg", STAMP, STAMP)

    def test_public_connectivity_does_not_send_key(self):
        self.answer({"major": 4, "minor": 0, "patch": 1, "prerelease": None, "featureLevel": 1})
        self.answer({"res": "pong"})
        client = self.client()
        self.assertEqual(client.version(), {"major": 4, "minor": 0, "patch": 1})
        self.assertEqual(client.ping(), {"res": "pong"})
        self.assertTrue(all("x-api-key" not in request[2] for request in self.server.captured))

    def test_all_mutations_are_disabled_by_default(self):
        client = self.client()
        for operation in (lambda: client.create_album("Album"), lambda: self.upload(client), lambda: client.add_to_album(ALBUM, [ASSET])):
            with self.assertRaises(SafeError):
                operation()
        self.assertEqual(self.server.captured, [])

    def test_readonly_duplicate_check_with_write_gate_closed(self):
        rows = [
            {"id": "two", "action": "reject", "reason": "duplicate", "assetId": ASSET, "isTrashed": False},
            {"id": "one", "action": "accept"},
        ]
        self.answer({"results": rows})
        result = self.client().check_duplicates([{"id": "one", "checksum": "0" * 40}, {"id": "two", "checksum": "1" * 40}])
        self.assertEqual([row["id"] for row in result], ["one", "two"])
        request = self.server.captured[0]
        self.assertEqual(request[:2], ("POST", "/api/assets/bulk-upload-check"))
        self.assertEqual(request[2]["x-api-key"], FAKE_KEY)

    def test_bad_duplicate_contract_stops(self):
        responses = [
            {"results": []},
            {"results": [{"id": "wrong", "action": "accept"}]},
            {"results": [{"id": "one", "action": "reject", "reason": "duplicate", "assetId": ASSET}]},
            {"results": [{"id": "one", "action": "reject", "reason": "future-behaviour"}]},
        ]
        for response in responses:
            with self.subTest(response=response):
                self.answer(response)
                with self.assertRaises(SafeError):
                    self.client().check_duplicates([{"id": "one", "checksum": "0" * 40}])

    def test_upload_multipart_is_bounded_and_has_required_fields(self):
        content = b"\xff\xd8\xff" + b"x" * (1024 * 1024)
        self.file.write_bytes(content)
        self.answer({"id": ASSET, "status": "created"}, 201)
        sent_sizes = []
        original_send = http.client.HTTPConnection.send

        def capture_send(connection, data):
            sent_sizes.append(len(data))
            return original_send(connection, data)

        with mock.patch.object(http.client.HTTPConnection, "send", capture_send):
            result = self.upload(self.client(write_enabled=True))
        self.assertEqual(result, {"id": ASSET, "status": "created"})
        self.assertLessEqual(max(sent_sizes), 64 * 1024)
        method, path, headers, body = self.server.captured[0]
        self.assertEqual((method, path), ("POST", "/api/assets"))
        self.assertNotIn("x-immich-checksum", headers)
        self.assertEqual(len(body), int(headers["Content-Length"]))
        message = email.parser.BytesParser(policy=email.policy.default).parsebytes(
            b"Content-Type: " + headers["Content-Type"].encode() + b"\r\n\r\n" + body
        )
        fields = {part.get_param("name", header="Content-Disposition"): part.get_payload(decode=True) for part in message.iter_parts()}
        self.assertEqual(set(fields), {"filename", "fileCreatedAt", "fileModifiedAt", "assetData"})
        self.assertEqual(fields["assetData"], content)
        self.assertEqual(fields["filename"], b"Platja d'estiu.jpg")
        self.assertEqual(fields["fileCreatedAt"], STAMP.encode())

    def test_upload_duplicate_is_not_reported_as_created(self):
        self.answer({"id": ASSET, "status": "duplicate"})
        self.assertEqual(self.upload(self.client(write_enabled=True))["status"], "duplicate")
        self.assertEqual(len(self.server.captured), 1)

    def test_create_album_has_no_sharing_or_existing_assets(self):
        self.answer({"id": ALBUM, "albumName": "Album", "shared": False, "hasSharedLink": False, "albumUsers": [OWNER], "assetCount": 0}, 201)
        self.assertEqual(self.client(write_enabled=True).create_album("Album"), {"id": ALBUM, "albumName": "Album"})
        self.assertEqual(json.loads(self.server.captured[0][3]), {"albumName": "Album"})

    def test_album_with_another_member_or_no_owner_is_ambiguous(self):
        for users in ([], [OWNER, {"role": "viewer", "user": {}}], [{"role": "editor", "user": {}}]):
            with self.subTest(users=users):
                self.answer({"id": ALBUM, "albumName": "Album", "shared": False, "hasSharedLink": False,
                             "albumUsers": users, "assetCount": 0}, 201)
                with self.assertRaises(AmbiguousWrite):
                    self.client(write_enabled=True).create_album("Album")

    def test_prerelease_or_incomplete_version_stops(self):
        for body in ({"major": 4, "minor": 0}, {"major": 4, "minor": 0, "patch": 1, "prerelease": 1}):
            with self.subTest(body=body):
                self.answer(body)
                with self.assertRaises(SafeError):
                    self.client().version()

    def test_album_partial_success_is_ambiguous(self):
        self.answer([{"id": ASSET, "success": True}, {"id": OTHER, "success": False, "error": "no_permission"}])
        with self.assertRaises(AmbiguousWrite):
            self.client(write_enabled=True).add_to_album(ALBUM, [ASSET, OTHER])
        self.assertEqual(len(self.server.captured), 1)

    def test_add_to_album_accepts_only_complete_success(self):
        self.answer([{"id": ASSET, "success": True}])
        self.assertEqual(self.client(write_enabled=True).add_to_album(ALBUM, [ASSET]), [{"id": ASSET, "success": True}])

    def test_asset_already_in_the_album_counts_as_added(self):
        row = {"id": ASSET, "success": False, "error": "duplicate"}
        self.answer([row])
        self.assertEqual(self.client(write_enabled=True).add_to_album(ALBUM, [ASSET]), [row])

    def test_refused_connection_is_not_an_uncertain_write(self):
        with socket.socket() as unused:
            unused.bind(("127.0.0.1", 0))  # Bound but not listening: refuses connections.
            client = ImmichClient(f"http://127.0.0.1:{unused.getsockname()[1]}", FAKE_KEY, write_enabled=True)
            with self.assertRaises(SafeError) as caught:
                client.create_album("Album")
        self.assertNotIsInstance(caught.exception, AmbiguousWrite)

    def test_response_lost_after_upload_never_retries(self):
        self.answer({}, drop=True)
        with self.assertRaises(AmbiguousWrite) as caught:
            self.upload(self.client(write_enabled=True))
        self.assertNotIn(FAKE_KEY, str(caught.exception))
        self.assertEqual(len(self.server.captured), 1)

    def test_timeout_after_write_is_ambiguous_without_retry(self):
        self.answer({"id": ASSET, "status": "created"}, 201, delay=0.15)
        started = time.monotonic()
        with self.assertRaises(AmbiguousWrite):
            self.upload(self.client(write_enabled=True, timeout=0.03, max_duration=0.08))
        self.assertLess(time.monotonic() - started, 0.5)
        self.assertEqual(len(self.server.captured), 1)

    def test_absolute_deadline_interrupts_a_trickling_response(self):
        self.answer({"id": ASSET, "status": "created"}, 201, trickle=0.01)
        started = time.monotonic()
        with self.assertRaises(AmbiguousWrite):
            self.upload(self.client(write_enabled=True, timeout=1, max_duration=0.08))
        self.assertLess(time.monotonic() - started, 0.5)
        self.assertEqual(len(self.server.captured), 1)

    def test_redirect_is_not_followed_or_leaked(self):
        self.answer({}, 302, headers={"Location": self.base + "/leaked-credential"})
        with self.assertRaises(SafeError) as caught:
            self.client().storage()
        self.assertNotIn(FAKE_KEY, str(caught.exception))
        self.assertEqual(len(self.server.captured), 1)
        self.assertEqual(self.server.captured[0][1], "/api/server/storage")

    def test_response_cap_with_or_without_length(self):
        for omit_length in (True, False):
            with self.subTest(omit_length=omit_length):
                self.answer(b" " * 200, omit_length=omit_length)
                with self.assertRaises(SafeError):
                    self.client(max_response_bytes=100).version()

    def test_malformed_write_response_is_ambiguous(self):
        for body in (b'{"id":"x", "id":"y"}', {"id": ASSET, "status": "replaced"}, {"id": ASSET, "status": "created"}):
            self.answer(body, 200)
            with self.assertRaises(AmbiguousWrite):
                self.upload(self.client(write_enabled=True))

    def test_client_rejects_nonloopback_http_credentials_and_arbitrary_path(self):
        for url in ("http://192.168.1.1:2283", "http://example.test", "http://user:secret@127.0.0.1", self.base + "/other", self.base + "/api?x=1"):
            with self.subTest(url=url), self.assertRaises(SafeError):
                ImmichClient(url)
        with self.assertRaises(SafeError):
            ImmichClient(self.base, "key\r\nInjected: true")
        self.assertEqual(self.server.captured, [])

    def test_plain_http_beyond_loopback_needs_an_explicit_opt_in(self):
        client = ImmichClient("http://immich-server:2283", FAKE_KEY, allow_insecure_http=True)
        self.assertEqual((client._scheme, client._host, client._port), ("http", "immich-server", 2283))
        with self.assertRaises(SafeError):
            ImmichClient("ftp://immich-server", allow_insecure_http=True)

    def test_upload_refuses_oversize_and_symlink_before_network(self):
        with self.assertRaises(SafeError):
            self.upload(self.client(write_enabled=True, max_upload_bytes=10))
        linked = Path(self.temporary.name) / "linked.jpg"
        linked.symlink_to(self.file)
        with self.assertRaises(SafeError):
            self.client(write_enabled=True).upload(linked, "one.jpg", STAMP, STAMP)
        self.assertEqual(self.server.captured, [])

    def test_hash_is_checked_on_the_exact_opened_file_before_network(self):
        original_hash = hashlib.sha256(self.file.read_bytes()).hexdigest()
        self.file.write_bytes(b"\xff\xd8\xff" + b"different-bytes")
        with self.assertRaises(SafeError):
            self.client(write_enabled=True).upload(
                self.file, "one.jpg", STAMP, STAMP, expected_sha256=original_hash
            )
        self.assertEqual(self.server.captured, [])

    def test_correct_hash_uploads(self):
        digest = hashlib.sha256(self.file.read_bytes()).hexdigest()
        self.answer({"id": ASSET, "status": "created"}, 201)
        result = self.client(write_enabled=True).upload(
            self.file, "one.jpg", STAMP, STAMP, expected_sha256=digest
        )
        self.assertEqual(result["status"], "created")

    def test_storage_is_restricted_to_server_storage_endpoint(self):
        self.answer({"diskSizeRaw": 1000, "diskUseRaw": 100, "diskAvailableRaw": 800})
        self.assertEqual(self.client().storage()["diskAvailableRaw"], 800)
        self.assertEqual(self.server.captured[0][:2], ("GET", "/api/server/storage"))


if __name__ == "__main__":
    unittest.main()
