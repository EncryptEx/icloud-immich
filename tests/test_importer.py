"""End-to-end imports: a fake Apple reader and a stateful fake Immich over HTTP."""

import contextlib
import hashlib
import http.server
import io
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest import mock
import uuid

from icloud_immich import config as settings, importer, safety
from icloud_immich.errors import AmbiguousWrite, SafeError, StopRequested
from icloud_immich.immich import ImmichClient
from icloud_immich.journal import Journal
from tests import test_apple
from tests.test_safety import cut_photo_with_complete_second_image, jpeg_header_fixture


def photo(number):
    return jpeg_header_fixture(100 + number, 100)


class FakeImmich(http.server.BaseHTTPRequestHandler):
    """Just enough of the v4.0.1 API. Uploads are recognised by content."""

    def log_message(self, *_):
        pass

    def reply(self, body, status=200):
        raw = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def handle_request(self):
        state = self.server
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        path = self.path.removeprefix("/api")
        state.calls.append((self.command, path))
        if path == "/server/version":
            return self.reply(state.version)
        if path == "/server/ping":
            return self.reply({"res": "pong"})
        if path == "/server/storage":
            return self.reply({"diskSizeRaw": 2**40, "diskUseRaw": 0, "diskAvailableRaw": state.free})
        if path == "/assets/bulk-upload-check":
            item = json.loads(body)["assets"][0]
            found = state.assets.get(item["checksum"])
            result = {"id": item["id"], "action": "accept"}
            if found:
                result = {"id": item["id"], "action": "reject", "reason": "duplicate",
                          "assetId": found, "isTrashed": found in state.trashed}
            return self.reply({"results": [result]})
        if (self.command, path) == ("POST", "/albums"):
            name, identity = json.loads(body)["albumName"], str(uuid.uuid4())
            state.albums[identity] = (name, [])
            return self.reply({"id": identity, "albumName": name, "shared": False, "hasSharedLink": False,
                               "albumUsers": [{"role": "owner", "user": {}}], "assetCount": 0}, 201)
        if (self.command, path) == ("POST", "/assets"):
            assert b'name="filename"\r\n\r\n' in body and b"deviceId" not in body
            start = body.index(b"\xff\xd8\xff")
            boundary = self.headers.get_param("boundary", header="Content-Type")
            data = body[start:body.index(f"\r\n--{boundary}".encode(), start)]
            identity = state.assets.setdefault(hashlib.sha1(data).hexdigest(), str(uuid.uuid4()))
            if state.drop_upload_replies:
                state.drop_upload_replies -= 1
                self.close_connection = True
                return None
            return self.reply({"id": identity, "status": "created"}, 201)
        if self.command == "PUT" and path.startswith("/albums/"):
            if path.split("/")[2] not in state.albums:
                return self.reply({"message": "Album not found"}, 400)
            members = state.albums[path.split("/")[2]][1]
            rows = []
            for identity in json.loads(body)["ids"]:
                if identity in members:
                    rows.append({"id": identity, "success": False, "error": "duplicate"})
                else:
                    members.append(identity)
                    rows.append({"id": identity, "success": True})
            return self.reply(rows)
        return self.reply({"message": "not found"}, 404)

    do_GET = do_POST = do_PUT = do_DELETE = handle_request


class FakeReader:
    """albums maps a name to a list of JPEG bytes; None stands for a video."""

    _retryable_timeout = False

    def __init__(self, albums):
        self.albums = albums
        self.downloads = 0
        self.timeouts = 0
        self.undated = set()

    def set_metadata_wait(self, seconds):
        pass

    def list_albums(self, **_):
        return [{"id": "id-" + name, "name": name, "readable": True, "is_public": False}
                for name in self.albums]

    def count_assets(self, album):
        return len(self.albums[album[3:]])

    def list_assets(self, album, limit, start_offset, jpeg_only, max_jpeg_bytes):
        assert jpeg_only
        page = list(enumerate(self.albums[album[3:]]))[start_offset:start_offset + limit]
        self.last_discovery = {"examined": len(page)}
        return [{"id": f"asset-{index}",
                 "created_at": None if index in self.undated else "2026-01-02T03:04:05Z"}
                for index, data in page if data is not None]

    def download_one(self, album, asset, path, **_):
        if self.timeouts:
            self.timeouts -= 1
            self._retryable_timeout = True
            raise SafeError("read_timeout")
        self.downloads += 1
        data = self.albums[album[3:]][int(asset[6:])]
        with path.open("xb") as file:
            file.write(data)
        path.chmod(0o600)
        return {"sha256": hashlib.sha256(data).hexdigest(), "filename": f"IMG_{asset[6:]}.JPG",
                "created_at": "2026-01-02T03:04:05Z"}

    def resume_timed_out_read(self):
        self._retryable_timeout = False

    def close(self):
        pass


class NoWait(threading.Event):
    def wait(self, timeout=None):
        return self.is_set()


class ImportTests(unittest.TestCase):
    def setUp(self):
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeImmich)
        self.server.daemon_threads = True
        self.server.version = {"major": 4, "minor": 0, "patch": 1, "prerelease": None, "featureLevel": 1}
        self.server.free = 100 * safety.GiB
        self.server.calls, self.server.assets, self.server.albums = [], {}, {}
        self.server.trashed, self.server.drop_upload_replies = set(), 0
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.data = Path(temporary.name)
        resources = mock.patch.object(safety, "check_resources")
        self.resources = resources.start()
        self.addCleanup(resources.stop)
        self.stop = NoWait()

    def config(self, albums="Summer", **extra):
        return settings.load({
            "ICLOUD_ALBUMS": albums, "IMMICH_API_KEY": "synthetic-key",
            "IMMICH_URL": f"http://127.0.0.1:{self.server.server_port}",
            "ICLOUD_IMMICH_DATA": str(self.data), **extra})

    def run_command(self, command, reader, config):
        output = io.StringIO()
        try:
            with contextlib.redirect_stdout(output):
                return command(config, self.stop, reader_factory=lambda *a, **k: reader,
                               client_factory=lambda *a, **k: ImmichClient(*a, min_interval=0, **k))
        finally:
            self.events = [json.loads(line) for line in output.getvalue().splitlines()]

    def run_import(self, reader, albums="Summer", **extra):
        return self.run_command(importer.run_import, reader, self.config(albums, **extra))

    def writes(self):
        return [call for call in self.server.calls
                if call[0] != "GET" and call[1] != "/assets/bulk-upload-check"]

    def test_imports_albums_across_pages_and_a_second_run_changes_nothing(self):
        reader = FakeReader({"Summer": [photo(n) for n in range(12)] + [None], "Winter": [photo(50)],
                             "Not selected": [photo(60)]})
        self.assertEqual(self.run_import(reader, "Summer, Winter"), {"complete": 13})
        self.assertEqual({name: len(members) for name, members in self.server.albums.values()},
                         {"iCloud - Summer": 12, "iCloud - Winter": 1})
        self.assertEqual(list((self.data / "stage").iterdir()), [])
        self.assertIn({"event": "album_done", "album": "Summer", "without_usable_jpeg": 1}, self.events)
        writes = self.writes()
        self.run_import(reader, "Summer, Winter")
        self.assertEqual(self.writes(), writes)
        self.assertEqual(reader.downloads, 13)
        self.assertNotIn("DELETE", {method for method, _ in self.server.calls})

    def test_existing_and_trashed_duplicates_are_left_alone(self):
        existing, trashed = str(uuid.uuid4()), str(uuid.uuid4())
        self.server.assets = {hashlib.sha1(photo(1)).hexdigest(): existing,
                              hashlib.sha1(photo(2)).hexdigest(): trashed}
        self.server.trashed = {trashed}
        summary = self.run_import(FakeReader({"Summer": [photo(1), photo(2)]}))
        self.assertEqual(summary, {"existing_duplicate": 1, "skipped_trashed": 1})
        self.assertEqual(self.writes(), [])

    def test_a_photo_in_two_selected_albums_is_uploaded_once_and_added_to_both(self):
        reader = FakeReader({"Summer": [photo(1)], "Winter": [photo(1)]})
        self.run_import(reader, "Summer,Winter")
        self.assertEqual(len(self.server.assets), 1)
        self.assertEqual([len(members) for _, members in self.server.albums.values()], [1, 1])

    def test_unusable_photos_are_recorded_and_do_not_block_the_rest(self):
        reader = FakeReader({"Summer": [b"\xff\xd8\xffbroken" + b"x" * 40, photo(1), photo(2)]})
        reader.undated = {1}
        self.assertEqual(self.run_import(reader),
                         {"complete": 1, "skipped_no_date": 1, "skipped_unsupported": 1})
        self.assertEqual(list((self.data / "stage").iterdir()), [])

    def test_uncertain_upload_blocks_until_resolved_and_then_recovers_the_photo(self):
        reader = FakeReader({"Summer": [photo(1)]})
        self.server.drop_upload_replies = 1
        with self.assertRaises(AmbiguousWrite):
            self.run_import(reader)
        calls = list(self.server.calls)
        with self.assertRaisesRegex(SafeError, "uncertain_write"):
            self.run_import(reader)
        self.assertEqual(self.server.calls, calls)
        journal = Journal(self.data / "state")
        self.assertEqual([row["operation"] for row in journal.uncertain()], ["upload"])
        self.assertEqual(journal.abandon_uncertain(), 1)
        journal.close()
        # Immich did store it: it is recognised as ours and only filed in the album.
        self.assertEqual(self.run_import(reader), {"complete": 1})
        self.assertEqual(self.writes().count(("POST", "/assets")), 1)
        self.assertEqual([len(members) for _, members in self.server.albums.values()], [1])

    def real_reader(self, bodies, sizes):
        """The real AppleReader over scripted HTTP: catalogue, count, page, count."""
        records = [record for index, size in enumerate(sizes) for record in test_apple.pair(index, size=size)]
        count = test_apple.Response({"albumassetcount": len(sizes)})
        metadata = [test_apple.Response({"albums": [test_apple.album()]}), count,
                    test_apple.Response({"records": records}), count]
        media = [test_apple.Response(body=body, headers={
            "Content-Type": "image/jpeg", "Content-Length": str(len(body))}) for body in bodies]
        return test_apple.reader(metadata, media)[0]

    def test_trailing_data_is_uploaded_whole_and_a_cut_photo_is_skipped(self):
        bodies = [photo(1) + b"hdr-gain-map" * 60_000, cut_photo_with_complete_second_image()]
        sizes = [len(body) for body in bodies]
        self.assertEqual(self.run_import(self.real_reader(bodies, sizes), "Synthetic album"),
                         {"complete": 1, "skipped_unsupported": 1})
        self.assertEqual(set(self.server.assets), {hashlib.sha1(bodies[0]).hexdigest()})
        self.assertEqual(list((self.data / "stage").iterdir()), [])
        self.assertEqual(self.run_import(self.real_reader([], sizes), "Synthetic album"),
                         {"complete": 1, "skipped_unsupported": 1})

    def test_trailing_data_needs_the_exact_size_announced_by_apple(self):
        body = photo(1) + b"hdr-gain-map" * 100
        for size in (len(body) + 1, len(body) - 1):
            with self.subTest(size=size):
                reader = self.real_reader([body], [size])
                del reader._media.responses[0].headers["Content-Length"]
                with self.assertRaisesRegex(SafeError, "truncated|exceeded the expected"):
                    self.run_import(reader, "Synthetic album")
                self.assertEqual((self.writes(), list((self.data / "stage").iterdir())), ([], []))

    def test_photos_skipped_by_an_older_release_are_tried_once_more(self):
        reader = FakeReader({"Summer": [b"\xff\xd8\xffbroken" + b"x" * 40]})
        self.assertEqual(self.run_import(reader), {"skipped_unsupported": 1})
        self.run_import(reader)
        self.assertEqual(reader.downloads, 1)
        journal = Journal(self.data / "state")
        journal.db.execute("PRAGMA user_version=0")
        journal.close()
        reader.albums["Summer"] = [photo(1) + b"hdr-gain-map"]
        self.assertEqual(self.run_import(reader), {"complete": 1})

    def test_photo_announced_as_too_large_is_skipped_until_the_limit_is_raised(self):
        large = photo(1)[:-2] + b"x" * (2 * safety.MiB) + photo(1)[-2:]
        # Size 0 is how Apple's metadata omits a usable size.
        reader = self.real_reader([large, photo(2)], [0, 0])
        self.assertEqual(self.run_import(reader, "Synthetic album", MAX_FILE_MIB="1"),
                         {"complete": 1, "skipped_too_large": 1})
        self.assertEqual(list((self.data / "stage").iterdir()), [])
        self.assertEqual(self.run_import(self.real_reader([large], [0, 0]), "Synthetic album"), {"complete": 2})

    def test_album_deleted_in_immich_can_be_replaced(self):
        reader = FakeReader({"Summer": [photo(1)]})
        self.run_import(reader)
        self.server.albums.clear()
        reader.albums["Summer"].append(photo(2))
        for new_album in (False, True):
            with self.assertRaises(AmbiguousWrite):
                self.run_import(reader)
            journal = Journal(self.data / "state")
            self.assertEqual([row["operation"] for row in journal.uncertain()], ["associate"])
            self.assertEqual(journal.abandon_uncertain(new_album=new_album), 1)
            journal.close()
        self.assertEqual(self.run_import(reader), {"complete": 2})
        self.assertEqual([(name, len(members)) for name, members in self.server.albums.values()],
                         [("iCloud - Summer", 1)])
        self.assertEqual(self.writes().count(("POST", "/assets")), 2)

    def test_timed_out_download_is_retried_before_any_write(self):
        reader = FakeReader({"Summer": [photo(1)]})
        reader.timeouts = 2
        self.assertEqual(self.run_import(reader), {"complete": 1})
        reader.albums["Summer"].append(photo(2))
        reader.timeouts = 3
        with self.assertRaisesRegex(SafeError, "read_timeout"):
            self.run_import(reader)

    def test_upload_limit_then_resume(self):
        reader = FakeReader({"Summer": [photo(1), photo(2), photo(3)]})
        self.assertEqual(self.run_import(reader, MAX_UPLOADS_PER_RUN="1"), {"complete": 1})
        self.assertEqual(self.run_import(reader), {"complete": 3})

    def test_dry_run_writes_nothing_and_counts_remaining_work(self):
        reader = FakeReader({"Summer": [photo(1), photo(2), None]})
        result = self.run_command(importer.dry_run, reader, self.config())
        self.assertEqual((result["elements"], result["to_process"], result["without_usable_jpeg"]), (3, 2, 1))
        self.assertEqual((self.writes(), reader.downloads), ([], 0))
        self.assertEqual({path.name for path in (self.data / "state").iterdir()}, {".import.lock"})
        self.run_import(reader)
        result = self.run_command(importer.dry_run, reader, self.config())
        self.assertEqual((result["already_handled"], result["to_process"]), (2, 0))

    def test_any_4_x_server_is_accepted(self):
        for minor, patch in ((0, 0), (0, 2), (7, 3)):
            self.server.version = {"major": 4, "minor": minor, "patch": patch, "prerelease": None}
            with self.subTest(minor=minor, patch=patch):
                self.assertEqual(self.run_import(FakeReader({"Summer": [photo(1)]})), {"complete": 1})

    def test_version_mismatch_and_low_space_stop_before_apple(self):
        def forbidden(*args, **kwargs):
            raise AssertionError("Apple must not be contacted")
        for major in (3, 5):
            self.server.version = {"major": major, "minor": 1, "patch": 0, "prerelease": None, "featureLevel": 1}
            with self.assertRaisesRegex(SafeError, f"is_{major}.1.0_but_only_4.x_is_supported"):
                importer.run_import(self.config(), self.stop, reader_factory=forbidden)
        self.server.version = {"major": 4, "minor": 0, "patch": 1, "prerelease": None, "featureLevel": 1}
        self.server.free = safety.GiB
        with self.assertRaisesRegex(SafeError, "MIN_IMMICH_FREE_GIB"):
            importer.run_import(self.config(), self.stop, reader_factory=forbidden)

    def test_album_selection_errors_are_explicit(self):
        reader = FakeReader({"Summer": []})
        with self.assertRaisesRegex(SafeError, 'album_not_found: "Autumn"'):
            self.run_import(reader, "Autumn")
        with self.assertRaisesRegex(SafeError, "selected_twice"):
            self.run_import(reader, "Summer,id-Summer")
        self.assertEqual(self.run_import(reader, "id-Summer"), {})

    def test_busy_host_waits_and_a_stop_request_ends_cleanly(self):
        reader = FakeReader({"Summer": [photo(1), photo(2)]})
        self.resources.side_effect = [SafeError("host_load_too_high_pause"), None, None, None, None]
        self.assertEqual(self.run_import(reader, MAX_UPLOADS_PER_RUN="1"), {"complete": 1})
        self.assertIn({"event": "waiting", "reason": "host_load_too_high_pause"}, self.events)
        self.stop.set()
        with self.assertRaises(StopRequested):
            self.run_import(reader)
        journal = Journal(self.data / "state")
        self.assertEqual(journal.uncertain(), [])
        journal.close()

    def test_unknown_files_in_the_stage_directory_are_never_deleted(self):
        stage = safety.create_private_dir(self.data / "stage")
        (stage / "keep.jpg").write_bytes(b"mine")
        leftover = stage / f"photo-{'a' * 64}.jpg"
        leftover.write_bytes(b"scratch")
        with self.assertRaisesRegex(SafeError, "unexpected_file"):
            self.run_import(FakeReader({"Summer": []}))
        self.assertTrue(leftover.exists())
        (stage / "keep.jpg").unlink()
        self.run_import(FakeReader({"Summer": []}))
        self.assertFalse(leftover.exists())


if __name__ == "__main__":
    unittest.main()
