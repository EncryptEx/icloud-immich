"""Synthetic Apple protocol tests: no accounts, network, or personal media."""

import base64
import hashlib
import json
from pathlib import Path
import signal
import socket
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from icloud_immich.apple import AppleReader, CHUNK_SIZE, JSON_LIMIT, _install_auth_guard
from icloud_immich.errors import SafeError


ROOT = "https://p1-sharedstreams.icloud.com"
LOCATION = ROOT + "/synthetic-album-token/sharedstreams/"
CDN = "https://cvws.icloud-content.com/example.jpg?synthetic-secret=must-not-print"
JPEG = b"\xff\xd8\xff" + b"synthetic-payload" * 6000 + b"\xff\xd9"


class Response:
    def __init__(self, value=None, *, body=None, status=200, headers=None, chunks=None):
        self.body = json.dumps(value).encode() if body is None else body
        self.status_code = status
        self.headers = headers if headers is not None else {"Content-Length": str(len(self.body))}
        self.closed = False
        self.chunks = chunks
        self.chunk_sizes = []

    def iter_content(self, chunk_size):
        self.chunk_sizes.append(chunk_size)
        if self.chunks is not None:
            yield from self.chunks
            return
        for start in range(0, len(self.body), chunk_size):
            yield self.body[start:start + chunk_size]

    @property
    def content(self):
        raise AssertionError("Whole-response .content must not be used")

    def close(self):
        self.closed = True


class Session:
    def __init__(self, responses=()):
        self.responses = list(responses)
        self.calls = []
        self.cookies = []
        self.headers = {}
        self.closed = False

    def mount(self, prefix, adapter):
        pass

    def _call(self, method, url, kwargs):
        self.calls.append((method, url, kwargs))
        if not self.responses:
            raise AssertionError("Unexpected HTTP request")
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    def post(self, url, **kwargs):
        return self._call("POST", url, kwargs)

    def get(self, url, **kwargs):
        return self._call("GET", url, kwargs)

    def send(self, request, **kwargs):
        return self._call(request.method, request.url, kwargs)

    def close(self):
        self.closed = True


def album(*, ident="album-1", sharing="subscribed", public=False, location=LOCATION):
    return {
        "albumguid": ident, "albumctag": "ctag-1", "ownerdsid": "54321",
        "albumlocation": location, "sharingtype": sharing, "iswebuploadsupported": False,
        "attributes": {"name": "Synthetic album", "creationDate": "1609459200000", "allowcontributions": False, "ispublic": public},
    }


def pair(index=1, *, url=CDN, size=len(JPEG), date=1609459200000, filename=None):
    name = filename if filename is not None else f"synthetic-{index}.jpg"
    master = {
        "recordType": "CPLMaster", "recordName": f"master-{index}",
        "fields": {
            "filenameEnc": {"value": base64.b64encode(name.encode()).decode()},
            "originalCreationDate": {"value": date},
            "resOriginalFileSize": {"value": size},
            "resOriginalFileType": {"value": "public.jpeg"},
            "resOriginalRes": {"value": {"downloadURL": url, "size": size}},
        },
    }
    asset = {
        "recordType": "CPLAsset", "recordName": f"asset-{index}",
        "fields": {"masterRef": {"value": {"recordName": f"master-{index}"}}},
    }
    return [master, asset]


def reader(metadata, media=()):
    session = Session(metadata)
    media_session = Session(media)
    result = AppleReader(session, ROOT, "12345", {"clientId": "synthetic-client"}, media_session=media_session, request_interval=0, bandwidth_bytes_per_second=0)
    return result, session, media_session


class AppleReadTests(unittest.TestCase):
    def test_timeout_can_be_explicitly_resumed_but_other_failures_cannot(self):
        from requests.exceptions import ReadTimeout
        obj, session, _ = reader([ReadTimeout("synthetic"), Response({"albums": [album()]})])
        with self.assertRaisesRegex(SafeError, "read_timeout"):
            obj.list_albums()
        obj.resume_timed_out_read()
        self.assertEqual(len(obj.list_albums()), 1)
        obj2, _, _ = reader([Response(body=b"invalid")])
        with self.assertRaises(SafeError):
            obj2.list_albums()
        with self.assertRaisesRegex(SafeError, "not_retryable"):
            obj2.resume_timed_out_read()
    def test_bulk_metadata_wait_applies_to_the_count_endpoint(self):
        obj, session, _ = reader([Response({"albums": [album()]}), Response({"albumassetcount": 1})])
        obj.list_albums()
        obj.set_metadata_wait(210)
        obj.count_assets("album-1")
        self.assertEqual(session.calls[-1][2]["timeout"], (5, 210))
    def test_asset_count_only_queries_a_verified_private_album(self):
        obj, session, _ = reader([Response({"albums": [album()]}),
                                  Response({"albumassetcount": "325"})])
        obj.list_albums()
        self.assertEqual(obj.count_assets("album-1"), 325)
        self.assertEqual(session.calls[-1][1], LOCATION + "webgetassetcount")
        self.assertEqual(session.calls[-1][2]["json"], {"albumguid": "album-1"})

    def test_subscribed_private_album_discovery_only_reads_metadata(self):
        obj, session, media = reader([Response({"albums": [album()]})])
        result = obj.list_albums()
        self.assertEqual(result, [{"id": "album-1", "name": "Synthetic album", "sharing_type": "subscribed", "is_public": False, "readable": True}])
        self.assertEqual(len(session.calls), 1)
        method, url, options = session.calls[0]
        self.assertEqual((method, url), ("POST", ROOT + "/12345/sharedstreams/webgetalbumslist"))
        self.assertEqual(options["json"], {})
        self.assertFalse(options["allow_redirects"])
        self.assertTrue(options["stream"])
        self.assertEqual(options["timeout"], (5, 20))
        self.assertFalse(media.calls)
        self.assertNotIn("token", json.dumps(result))
        self.assertNotIn("54321", json.dumps(result))

    def test_long_catalogue_wait_does_not_change_connection_or_asset_timeout(self):
        obj, session, _ = reader([Response({"albums": [album()]}), Response({"records": pair()})])
        obj.list_albums(wait_seconds=210)
        obj.list_assets("album-1", limit=1)
        self.assertEqual([call[2]["timeout"] for call in session.calls], [(5, 210), (5, 20)])

    def test_catalogue_wall_clock_alarm_aborts_and_restores_the_handler(self):
        obj, session, _ = reader([])
        old_handler = signal.getsignal(signal.SIGALRM)
        with patch.object(session, "post", side_effect=lambda *a, **k: signal.raise_signal(signal.SIGALRM)) as post:
            with self.assertRaisesRegex(SafeError, "catalogue_total_time_limit"):
                obj.list_albums(wait_seconds=210)
            with self.assertRaisesRegex(SafeError, "reader is paused"):
                obj.list_albums()
        post.assert_called_once()
        self.assertEqual(signal.getsignal(signal.SIGALRM), old_handler)
        self.assertEqual(signal.getitimer(signal.ITIMER_REAL), (0.0, 0.0))

    def test_catalogue_wait_above_cap_is_rejected_before_network(self):
        obj, session, _ = reader([])
        with self.assertRaisesRegex(SafeError, "between 1 and 210"):
            obj.list_albums(wait_seconds=211)
        self.assertEqual(session.calls, [])

    def test_asset_pagination_uses_end_index_not_constant_limit(self):
        first = [record for index in range(10) for record in pair(index)]
        second = [record for index in range(10, 13) for record in pair(index)]
        obj, session, _ = reader([Response({"albums": [album()]}), Response({"records": first}), Response({"records": second})])
        obj.list_albums()
        assets = obj.list_assets("album-1", limit=13)
        self.assertEqual(len(assets), 13)
        self.assertEqual(session.calls[1][2]["json"]["offset"], "0")
        self.assertEqual(session.calls[1][2]["json"]["limit"], "10")
        self.assertEqual(session.calls[2][2]["json"]["offset"], "10")
        self.assertEqual(session.calls[2][2]["json"]["limit"], "13")
        self.assertEqual(assets[0]["created_at"], "2021-01-01T00:00:00Z")
        self.assertEqual(assets[0]["type"], "image/jpeg")
        self.assertNotIn("must-not-print", json.dumps(assets))
        self.assertNotIn("downloadURL", json.dumps(assets))

    def test_asset_reference_can_be_opaque_without_becoming_a_path(self):
        master, asset = pair()
        master["recordName"] = "master/+=="
        asset["recordName"] = "asset/+=="
        asset["fields"]["masterRef"]["value"]["recordName"] = master["recordName"]
        response = Response(body=JPEG, headers={"Content-Type": "image/jpeg"})
        obj, session, media = reader([Response({"albums": [album()]}),
                                      Response({"records": [master, asset]})], [response])
        obj.list_albums()
        self.assertEqual(obj.list_assets("album-1", limit=1)[0]["id"], "asset/+==")
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "explicit.jpg"
            obj.download_one("album-1", "asset/+==", target)
            self.assertEqual(list(Path(directory).iterdir()), [target])
        self.assertEqual(len(session.calls), 2)
        self.assertEqual([call[1] for call in media.calls], [CDN])

    def test_numeric_size_text_is_compared_numerically(self):
        master, asset = pair()
        master["fields"]["resOriginalFileSize"]["value"] = str(len(JPEG))
        obj, _, _ = reader([Response({"albums": [album()]}), Response({"records": [master, asset]})])
        obj.list_albums()
        self.assertEqual(obj.list_assets("album-1", limit=1)[0]["size"], len(JPEG))

    def test_skips_conflicting_sizes_without_expanding_discovery_window(self):
        master, asset = pair()
        master["fields"]["resOriginalFileSize"]["value"] = len(JPEG) + 1
        obj, session, _ = reader([Response({"albums": [album()]}), Response({"records": [master, asset]})])
        obj.list_albums()
        self.assertEqual(obj.list_assets("album-1", limit=1, skip_unverified_sizes=True), [])
        self.assertEqual(len(session.calls), 2)

    def test_jpeg_can_verify_rendition_bytes_instead_of_nominal_original_size(self):
        master, asset = pair(filename="synthetic.HEIC")
        master["fields"]["resOriginalFileType"]["value"] = "public.heic"
        master["fields"]["resJPEGMedRes"] = {"value": {"downloadURL": CDN, "size": len(JPEG)}}
        master["fields"]["resJPEGMedFileType"] = {"value": "public.jpeg"}
        master["fields"]["resJPEGMedFileSize"] = {"value": len(JPEG) + 1}
        response = Response(body=JPEG, headers={"Content-Type": "image/jpeg"})
        obj, _, media = reader([Response({"albums": [album()]}), Response({"records": [master, asset]})],
                               [response])
        obj.list_albums()
        item = obj.list_assets("album-1", limit=1, jpeg_only=True)[0]
        self.assertEqual((item["filename"], item["quality"], item["size"]),
                         ("synthetic.HEIC.jpg", "medium", len(JPEG)))
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "photo.jpg"
            obj.download_one("album-1", item["id"], target)
            self.assertEqual(target.read_bytes(), JPEG)
        self.assertEqual(len(media.calls), 1)

    def test_jpeg_with_unknown_size_requires_content_length_before_writing(self):
        master, asset = pair()
        master["fields"]["resOriginalRes"]["value"]["size"] = 0
        for expected_length in (None, len(JPEG)):
            with self.subTest(expected_length=expected_length), tempfile.TemporaryDirectory() as directory:
                headers = {"Content-Type": "image/jpeg"}
                if expected_length is not None:
                    headers["Content-Length"] = str(expected_length)
                response = Response(body=JPEG, headers=headers)
                obj, _, _ = reader([Response({"albums": [album()]}), Response({"records": [master, asset]})],
                                   [response])
                obj.list_albums()
                item = obj.list_assets("album-1", limit=1, jpeg_only=True)[0]
                self.assertIsNone(item["size"])
                target = Path(directory) / "photo.jpg"
                if expected_length is None:
                    with self.assertRaisesRegex(SafeError, "announce the bounded JPEG length"):
                        obj.download_one("album-1", item["id"], target, allow_header_size=True)
                    self.assertFalse(target.exists())
                    self.assertEqual(response.chunk_sizes, [])
                else:
                    obj.download_one("album-1", item["id"], target, allow_header_size=True)
                    self.assertEqual(target.read_bytes(), JPEG)

    def test_only_discovered_asset_can_download_streamed_and_exclusively(self):
        media_response = Response(body=JPEG, headers={"Content-Type": "image/jpeg", "Content-Length": str(len(JPEG))})
        obj, _, media = reader([Response({"albums": [album()]}), Response({"records": pair()})], [media_response])
        obj.list_albums()
        obj.list_assets("album-1", limit=1)
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "new.jpg"
            result = obj.download_one("album-1", "asset-1", target)
            self.assertEqual(target.read_bytes(), JPEG)
            self.assertEqual(target.stat().st_mode & 0o777, 0o600)
            self.assertEqual(result["sha256"], hashlib.sha256(JPEG).hexdigest())
            self.assertEqual(result["created_at"], "2021-01-01T00:00:00Z")
            self.assertEqual(media_response.chunk_sizes, [CHUNK_SIZE])
            self.assertTrue(media_response.closed)
            self.assertEqual(media.calls[0][0], "GET")
            self.assertFalse(media.calls[0][2]["allow_redirects"])
            self.assertNotIn("must-not-print", json.dumps(result))

    def test_existing_destination_is_never_overwritten_or_removed(self):
        obj, _, _ = reader([Response({"albums": [album()]}), Response({"records": pair()})], [Response(body=JPEG, headers={"Content-Type": "image/jpeg"})])
        obj.list_albums()
        obj.list_assets("album-1", 1)
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "existing.jpg"
            target.write_bytes(b"irreplaceable")
            with self.assertRaises(SafeError):
                obj.download_one("album-1", "asset-1", target)
            self.assertEqual(target.read_bytes(), b"irreplaceable")

    def test_download_size_overrun_deletes_only_new_partial_file(self):
        obj, _, _ = reader([Response({"albums": [album()]}), Response({"records": pair(size=10)})], [Response(body=JPEG, headers={"Content-Type": "image/jpeg"})])
        obj.list_albums()
        obj.list_assets("album-1", 1)
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "partial.jpg"
            with self.assertRaises(SafeError):
                obj.download_one("album-1", "asset-1", target)
            self.assertFalse(target.exists())

    def test_truncated_download_fails_and_leaves_no_file(self):
        obj, _, _ = reader([Response({"albums": [album()]}), Response({"records": pair()})],
                           [Response(body=JPEG[:-9], headers={"Content-Type": "image/jpeg"})])
        obj.list_albums()
        obj.list_assets("album-1", 1)
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(SafeError, "truncated"):
                obj.download_one("album-1", "asset-1", Path(directory) / "new.jpg")
            self.assertEqual(list(Path(directory).iterdir()), [])

    def test_redirect_is_not_followed_and_no_file_created(self):
        response = Response(body=b"", status=302, headers={"Location": "https://attacker.example/token"})
        obj, _, media = reader([Response({"albums": [album()]}), Response({"records": pair()})], [response])
        obj.list_albums()
        obj.list_assets("album-1", 1)
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "new.jpg"
            with self.assertRaises(SafeError) as caught:
                obj.download_one("album-1", "asset-1", target)
            self.assertFalse(target.exists())
            self.assertNotIn("attacker", str(caught.exception))
            self.assertEqual(len(media.calls), 1)

    def test_oversized_catalogue_response_fails_before_full_body(self):
        response = Response(body=b"x", headers={"Content-Length": str(JSON_LIMIT + 1)})
        obj, session, _ = reader([response])
        with self.assertRaises(SafeError):
            obj.list_albums()
        self.assertEqual(response.chunk_sizes, [])
        with self.assertRaises(SafeError):
            obj.list_albums()
        self.assertEqual(len(session.calls), 1)

    def test_chunked_catalogue_cap_is_enforced_without_content_length(self):
        response = Response(body=b"", headers={}, chunks=[b"x" * CHUNK_SIZE] * 17)
        obj, _, _ = reader([response])
        with self.assertRaises(SafeError):
            obj.list_albums()
        self.assertTrue(response.closed)

    def test_invalid_json_identifies_operation_and_omits_response_body(self):
        response = Response(body=b"<html>private-token</html>")
        obj, session, _ = reader([response])
        with self.assertRaisesRegex(SafeError, r"list_albums: invalid_metadata_json") as failure:
            obj.list_albums()
        self.assertNotIn("private-token", str(failure.exception))
        with self.assertRaises(SafeError):
            obj.list_albums()
        self.assertEqual(len(session.calls), 1)

    def test_http_status_is_reported_without_body_or_redirect_target(self):
        response = Response(body=b"private-token", status=302,
                            headers={"Location": "https://example.invalid/private-token"})
        obj, session, _ = reader([response])
        with self.assertRaisesRegex(SafeError, r"list_albums: Metadata HTTP 302") as failure:
            obj.list_albums()
        self.assertNotIn("private-token", str(failure.exception))
        self.assertEqual(len(session.calls), 1)

    def test_wrapped_dns_error_is_reported_without_transport_details(self):
        try:
            from requests.exceptions import ConnectionError
        except ImportError:
            self.skipTest("optional requests dependency is not installed")
        transport_error = ConnectionError("private-url", socket.gaierror(-2, "private-host"))
        obj, session, _ = reader([transport_error])
        with self.assertRaisesRegex(SafeError, r"list_albums: dns_resolution_failed") as failure:
            obj.list_albums()
        self.assertNotIn("private-", str(failure.exception))
        self.assertEqual(len(session.calls), 1)

    def test_catalogue_count_limit(self):
        obj, _, _ = reader([Response({"albums": [album(ident=f"a-{index}") for index in range(3)]})])
        with self.assertRaises(SafeError):
            obj.list_albums(max_albums=2)

    def test_pending_or_public_album_never_reads_assets(self):
        for entry in (album(sharing="pending"), album(public=True), album(sharing="new-unknown-state")):
            with self.subTest(entry=entry["sharingtype"]):
                obj, session, _ = reader([Response({"albums": [entry]})])
                obj.list_albums()
                with self.assertRaises(SafeError):
                    obj.list_assets("album-1")
                self.assertEqual(len(session.calls), 1)

    def test_bad_privacy_and_duplicate_identity_do_not_hide_verified_albums(self):
        unknown = album(ident="unknown", public="false")
        repeated = [album(ident="repeated"), album(ident="repeated", public=True)]
        valid = album(ident="valid")
        obj, session, _ = reader([Response({"albums": [unknown, *repeated, valid]}),
                                  Response({"records": pair()})])
        entries = obj.list_albums()
        self.assertIsNone(entries[0]["is_public"])
        self.assertEqual(entries[0]["privacy_shape"], "text_false")
        self.assertEqual([entry.get("issue") for entry in entries],
                         ["privacy_unverified", "duplicate_album_id", "duplicate_album_id", None])
        self.assertEqual([entry["readable"] for entry in entries], [False, False, False, True])
        self.assertEqual(len(obj.list_assets("valid", limit=1)), 1)
        self.assertEqual(len(session.calls), 2)

    def test_unknown_privacy_or_duplicate_cannot_open_an_asset_listing(self):
        for records in ([album(ident="blocked", public=0)],
                        [album(ident="blocked"), album(ident="blocked")]):
            with self.subTest(records=len(records)):
                obj, session, _ = reader([Response({"albums": records})])
                obj.list_albums()
                with self.assertRaises(SafeError):
                    obj.list_assets("blocked", limit=1)
                self.assertEqual(len(session.calls), 1)

    def test_numeric_text_privacy_flags(self):
        private = album(ident="p", public="0")
        public = album(ident="q", public="1")
        public["publicurl"] = "https://example.invalid/synthetic-never-used"
        obj, session, _ = reader([Response({"albums": [private, public]}), Response({"records": pair()})])
        albums = obj.list_albums()
        self.assertEqual([item["is_public"] for item in albums], [False, True])
        self.assertEqual([item["readable"] for item in albums], [True, False])
        self.assertNotIn("never-used", json.dumps(albums))
        obj.list_assets("p", limit=1)
        self.assertEqual(len(session.calls), 2)

    def test_public_link_on_a_private_flag_blocks_only_that_album(self):
        private = album(ident="p", public="0")
        inconsistent = album(ident="r", public="0")
        inconsistent["publicurl"] = "https://example.invalid/contradiction"
        obj, _, _ = reader([Response({"albums": [private, inconsistent]})])
        result = obj.list_albums()
        self.assertEqual([item["readable"] for item in result], [True, False])
        self.assertEqual(result[1]["issue"], "privacy_unverified")

    def test_bad_url_schemes_hosts_or_ports_fail_closed(self):
        for url in ("http://cvws.icloud-content.com/a", "https://icloud-content.com.attacker.test/a", "https://localhost/a", "https://cvws.icloud-content.com:444/a", "https://user:pass@cvws.icloud-content.com/a"):
            with self.subTest(url=url):
                obj, _, media = reader([Response({"albums": [album()]}), Response({"records": pair(url=url)})])
                obj.list_albums()
                with self.assertRaises(SafeError) as caught:
                    obj.list_assets("album-1", 1)
                self.assertNotIn(url, str(caught.exception))
                self.assertFalse(media.calls)

    def test_filename_traversal_is_rejected(self):
        obj, _, _ = reader([Response({"albums": [album()]}), Response({"records": pair(filename="../../private.jpg")})])
        obj.list_albums()
        with self.assertRaises(SafeError):
            obj.list_assets("album-1", 1)

    def test_schema_or_auth_error_stops_reader_without_retry_or_body_leak(self):
        for response in (
            Response(body=b"secret-token", status=401),
            Response({"errorMessage": "secret-token"}),
            Response({"albums": {"secret-token": "unexpected"}}),
            RuntimeError("secret-token"),
        ):
            obj, session, _ = reader([response])
            with self.assertRaises(SafeError) as caught:
                obj.list_albums()
            self.assertNotIn("secret-token", str(caught.exception))
            with self.assertRaises(SafeError):
                obj.list_albums()
            self.assertEqual(len(session.calls), 1)

    def test_repeated_page_fails_instead_of_looping_or_partial_result(self):
        records = [record for index in range(10) for record in pair(index)]
        obj, session, _ = reader([Response({"albums": [album()]}), Response({"records": records}), Response({"records": records})])
        obj.list_albums()
        with self.assertRaises(SafeError):
            obj.list_assets("album-1", 20)
        self.assertEqual(len(session.calls), 3)

    def test_unmatched_record_fails(self):
        obj, _, _ = reader([Response({"albums": [album()]}), Response({"records": pair()[1:]})])
        obj.list_albums()
        with self.assertRaises(SafeError):
            obj.list_assets("album-1", 1)

    def test_no_download_without_discovery(self):
        obj, _, media = reader([Response({"albums": [album()]})])
        obj.list_albums()
        with self.assertRaises(SafeError):
            obj.download_one("album-1", "asset-99", "/unused")
        self.assertFalse(media.calls)

    def test_asset_above_byte_limit_never_opens_media_connection(self):
        obj, _, media = reader([Response({"albums": [album()]}), Response({"records": pair(size=101 * 1024 * 1024)})])
        obj.list_albums()
        obj.list_assets("album-1", 1)
        with self.assertRaises(SafeError):
            obj.download_one("album-1", "asset-1", "/unused")
        self.assertFalse(media.calls)

    def test_symlink_destination_cannot_overwrite_another_file(self):
        obj, _, _ = reader([Response({"albums": [album()]}), Response({"records": pair()})], [Response(body=JPEG, headers={"Content-Type": "image/jpeg"})])
        obj.list_albums()
        obj.list_assets("album-1", 1)
        with tempfile.TemporaryDirectory() as directory:
            original = Path(directory) / "original"
            original.write_bytes(b"keep")
            target = Path(directory) / "link.jpg"
            target.symlink_to(original)
            with self.assertRaises(SafeError):
                obj.download_one("album-1", "asset-1", target)
            self.assertEqual(original.read_bytes(), b"keep")
            self.assertTrue(target.is_symlink())

    def test_guard_rejects_pcs_terms_subscription_and_photo_writes(self):
        for url in (
            "https://setup.icloud.com/setup/ws/1/enableDeviceConsentForPCS",
            "https://setup.icloud.com/setup/ws/1/repairDone",
            LOCATION + "accept",
            "https://p1-ckdatabasews.icloud.com/database/1/write",
        ):
            session = Session()
            _install_auth_guard(session)
            with self.assertRaises(SafeError):
                session.send(SimpleNamespace(url=url, method="POST", headers={}))
            self.assertFalse(session.calls)

    def test_auth_guard_caps_response_and_forces_timeout_tls_no_redirect(self):
        response = Response({"synthetic": True})
        session = Session([response])
        _install_auth_guard(session)
        request = SimpleNamespace(url="https://setup.icloud.com/setup/ws/1/validate", method="POST", headers={})
        result = session.send(request, timeout=None, allow_redirects=True)
        self.assertEqual(json.loads(result._content), {"synthetic": True})
        self.assertFalse(session.trust_env)
        self.assertTrue(session.verify)
        self.assertFalse(session.calls[0][2]["allow_redirects"])
        self.assertEqual(session.calls[0][2]["timeout"], (5, 20))
        self.assertEqual(request.headers["Accept-Encoding"], "identity")

    def test_auth_service_failure_has_numeric_diagnostic_without_secret_body(self):
        for status in (429, 500, 503):
            response = Response(body=b"private-account-token", status=status)
            session = Session([response])
            trace = []
            _install_auth_guard(session, validate_only=True, trace=trace)
            request = SimpleNamespace(
                url="https://setup.icloud.com/setup/ws/1/validate?secret=query-token",
                method="POST", headers={})
            with self.assertRaisesRegex(SafeError, f"service_unavailable_http_{status}_phase_validate"):
                session.send(request)
            self.assertEqual(trace[0]["status"], status)
            self.assertEqual(trace[0]["operation"], "validate")
            self.assertNotIn("token", json.dumps(trace))
            self.assertEqual(len(session.calls), 1)

    def test_auth_transport_timeout_is_not_reported_as_expired_session(self):
        import requests
        from icloud_immich.apple import _cached_auth_failure

        session = Session([requests.ReadTimeout("private-url-token")])
        trace = []
        _install_auth_guard(session, validate_only=True, trace=trace)
        with self.assertRaises(requests.ReadTimeout) as caught:
            session.send(SimpleNamespace(url="https://setup.icloud.com/setup/ws/1/validate",
                                         method="POST", headers={}))
        category = _cached_auth_failure(caught.exception, trace)
        self.assertEqual(category, "apple_cached_auth_read_timeout_phase_validate")
        self.assertNotIn("token", json.dumps(trace))


class FakeApi:
    requires_2fa = False
    requires_2sa = False
    is_trusted_session = True
    security_key_names = []
    bridge = False

    def __init__(self, *args, **kwargs):
        self.args = args
        self.kwargs = kwargs
        self._password_raw = args[1]
        self.session = Session()
        self.params = {"clientId": "synthetic-client"}
        self.data = {"dsInfo": {"dsid": "12345"}}
        self.authenticated = False
        self.code_requested = False

    def authenticate(self, *, pause_2fa):
        if pause_2fa is not False:
            raise AssertionError("Paused-token login may skip challenge discovery")
        # Mirror automatic dispatch during regular challenge discovery.
        if self.requires_2fa:
            self.request_2fa_code()
        self.authenticated = True

    def get_webservice_url(self, name):
        if name != "sharedstreams":
            raise AssertionError("Unrelated service access")
        return ROOT

    @property
    def photos(self):
        raise AssertionError("api.photos would trigger unwanted PCS consent")

    def _supports_trusted_device_bridge(self):
        return self.bridge

    def request_2fa_code(self):
        self.code_requested = True
        return True

    def validate_2fa_code(self, code):
        self.requires_2fa = False
        return code == "123456"


class AppleAuthTests(unittest.TestCase):
    def test_cache_can_rehydrate_with_saved_trust_without_credentials_or_2fa(self):
        with tempfile.TemporaryDirectory() as directory:
            for suffix in ("session", "cookiejar"):
                (Path(directory) / f"synthetic.{suffix}").touch(mode=0o600)
            fake = FakeApi("synthetic", None)
            fake.session.data = {"session_token": "synthetic-token", "trust_token": "synthetic-trust"}
            fake._try_reuse_cached_session = lambda **kwargs: False
            calls = []

            def rehydrate(*, require_trust):
                self.assertTrue(require_trust)
                calls.append(True)
                fake.session.responses.append(Response({"trusted": True}))
                fake.session.send(SimpleNamespace(url="https://setup.icloud.com/setup/ws/1/accountLogin",
                                                  method="POST", headers={}))

            fake._authenticate_with_token = rehydrate
            fake._update_state = lambda: None
            fake.authenticate = lambda **kwargs: self.fail("credential authentication is forbidden")
            with patch("icloud_immich.apple.prompt_secret", side_effect=AssertionError("no prompting")):
                obj = AppleReader.auth(directory, None, cached_only=True,
                                       _service_factory=lambda *a, **k: fake, _http_factory=Session)
            obj.close()
            self.assertEqual(calls, [True])

    def test_cache_only_uses_one_existing_private_pair_and_never_prompts_or_signs_in(self):
        with tempfile.TemporaryDirectory() as directory, \
             patch("icloud_immich.apple.prompt_secret", side_effect=AssertionError("no prompting")):
            for suffix in ("session", "cookiejar"):
                path = Path(directory) / f"synthetic.{suffix}"
                path.touch(mode=0o600)
            fake = FakeApi("synthetic", None)
            validate = fake.session.responses.append
            validate(Response({"validated": True}))
            fake.authenticate = lambda **kwargs: self.fail("unexpected sign-in")

            def reuse(*, force_refresh, pause_2fa):
                self.assertFalse(force_refresh)
                self.assertFalse(pause_2fa)
                fake.session.send(SimpleNamespace(
                    url="https://setup.icloud.com/setup/ws/1/validate", method="POST", headers={}))
                return True

            fake._try_reuse_cached_session = reuse
            fake._update_state = lambda: None
            reader = AppleReader.auth(directory, None, cached_only=True,
                                      _service_factory=lambda *a, **k: fake, _http_factory=Session)
            reader.close()
            self.assertEqual(len(fake.session.calls), 1)
            with self.assertRaisesRegex(SafeError, "outside the reviewed allowlist"):
                fake.session.send(SimpleNamespace(
                    url="https://idmsa.apple.com/appleauth/auth/signin/init", method="POST", headers={}))

    def test_cache_only_without_a_matching_pair_never_constructs_a_service(self):
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(SafeError, "exactly_one_private_apple_session_required"):
                AppleReader.auth(directory, None, cached_only=True,
                                 _service_factory=lambda *a, **k: self.fail("unexpected service"))

    def test_auth_is_lazy_no_terms_no_pcs_no_monitor_and_drops_password(self):
        instances = []

        def factory(*args, **kwargs):
            api = FakeApi(*args, **kwargs)
            instances.append(api)
            return api

        with tempfile.TemporaryDirectory() as directory:
            obj = AppleReader.auth(directory, "synthetic@example.test", "never-log-me", _service_factory=factory, _http_factory=Session)
        api = instances[0]
        self.assertFalse(api.kwargs["authenticate"])
        self.assertFalse(api.kwargs["accept_terms"])
        self.assertIsNone(api.kwargs["refresh_interval"])
        self.assertFalse(api.kwargs["locate"])
        self.assertFalse(api.kwargs["with_family"])
        self.assertTrue(api.authenticated)
        self.assertTrue(api.session.closed)
        self.assertIsNone(api._password_raw)
        self.assertIsNot(obj._session, obj._media)
        obj.close()

    def test_new_unreviewed_auth_bridge_fails_before_opening_it(self):
        instances = []

        def factory(*args, **kwargs):
            api = FakeApi(*args, **kwargs)
            api.requires_2fa = True
            api.bridge = True
            instances.append(api)
            return api

        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(SafeError) as caught:
                AppleReader.auth(directory, "synthetic@example.test", "never-log-me", _service_factory=factory, _http_factory=Session)
        self.assertIn("trusted-device", str(caught.exception))
        self.assertNotIn("never-log-me", str(caught.exception))
        self.assertFalse(instances[0].code_requested)

    def test_code_callback_used_once_and_success_completes_auth(self):
        instances = []
        calls = []

        def factory(*args, **kwargs):
            api = FakeApi(*args, **kwargs)
            api.requires_2fa = True
            instances.append(api)
            return api

        def code():
            calls.append(True)
            return "123456"

        with tempfile.TemporaryDirectory() as directory:
            obj = AppleReader.auth(directory, "synthetic@example.test", "never-log-me", code, _service_factory=factory, _http_factory=Session)
        self.assertEqual(calls, [True])
        self.assertTrue(instances[0].code_requested)
        obj.close()

    def test_password_prompt_requires_tty(self):
        with tempfile.TemporaryDirectory() as directory, patch("icloud_immich.safety.sys.stdin.isatty", return_value=False):
            with self.assertRaises(SafeError):
                AppleReader.auth(directory, "synthetic@example.test", _service_factory=FakeApi, _http_factory=Session)

    def test_auth_errors_do_not_expose_exception_bodies(self):
        def factory(*args, **kwargs):
            raise RuntimeError("password=never-log-me signed-url-token=secret")

        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(SafeError) as caught:
                AppleReader.auth(directory, "synthetic@example.test", "never-log-me", _service_factory=factory, _http_factory=Session)
        self.assertNotIn("never-log-me", str(caught.exception))
        self.assertNotIn("signed-url-token", str(caught.exception))

    def test_auth_session_symlink_is_rejected_before_credentials_are_used(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "state"
            state.mkdir(mode=0o700)
            target = Path(directory) / "unchanged"
            target.write_bytes(b"keep")
            (state / "cookie").symlink_to(target)
            with self.assertRaises(SafeError):
                AppleReader.auth(state, "synthetic@example.test", "never-log-me", _service_factory=FakeApi, _http_factory=Session)
            self.assertEqual(target.read_bytes(), b"keep")

    def test_auth_session_symlink_parent_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            real = Path(directory) / "real"
            real.mkdir(mode=0o700)
            link = Path(directory) / "linked"
            link.symlink_to(real, target_is_directory=True)
            with self.assertRaises(SafeError):
                AppleReader.auth(link / "state", "synthetic@example.test", "never-log-me", _service_factory=FakeApi, _http_factory=Session)
            self.assertFalse((real / "state").exists())

    def test_integer_dsid_from_apple_is_normalized_without_accepting_bool(self):
        obj = AppleReader(Session(), ROOT, 12345, media_session=Session())
        self.assertEqual(obj._dsid, "12345")
        obj.close()
        with self.assertRaises(SafeError):
            AppleReader(Session(), ROOT, True, media_session=Session())


if __name__ == "__main__":
    unittest.main()
