"""Configuration, the ENABLED switch and offline commands."""

import contextlib
import io
import json
from pathlib import Path
import re
import tempfile
import threading
import unittest
from unittest import mock

from icloud_immich import __main__ as cli, config as settings, safety
from icloud_immich.errors import AmbiguousWrite, SafeError
from icloud_immich.journal import Journal


ROOT = Path(__file__).resolve().parent.parent


class ConfigTests(unittest.TestCase):
    def test_defaults_are_off_and_conservative(self):
        config = settings.load({})
        self.assertFalse(config.enabled)
        self.assertEqual(config.albums, ())
        self.assertFalse(config.allow_insecure_http)
        self.assertIsNone(config.tcp_mss)
        with self.assertRaisesRegex(SafeError, "ICLOUD_ALBUMS"):
            config.require_import_settings()

    def test_album_lists(self):
        self.assertEqual(settings.load({"ICLOUD_ALBUMS": " One , Two,"}).albums, ("One", "Two"))
        self.assertEqual(settings.load({"ICLOUD_ALBUMS": '["One, two", "Três"]'}).albums, ("One, two", "Três"))
        for value in ("A,A", "[1]", "[broken"):
            with self.subTest(value=value), self.assertRaises(SafeError):
                settings.load({"ICLOUD_ALBUMS": value})

    def test_invalid_values_name_the_variable(self):
        for name, value in (("ENABLED", "maybe"), ("MAX_FILE_MIB", "4096"), ("PAUSE_SECONDS", "nan"),
                            ("APPLE_TCP_MSS", "100"), ("IMMICH_VERSION", "latest"),
                            ("SYNC_INTERVAL_HOURS", "0"), ("MAX_UPLOADS_PER_RUN", "1.5")):
            with self.subTest(name=name), self.assertRaisesRegex(SafeError, name):
                settings.load({name: value})

    def test_api_key_sources_and_no_leak_in_repr(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "key"
            path.write_text("from-file\n")
            path.chmod(0o600)
            self.assertEqual(settings.load({"IMMICH_API_KEY_FILE": str(path)}).load_api_key(), "from-file")
            with self.assertRaisesRegex(SafeError, "only_one"):
                settings.load({"IMMICH_API_KEY_FILE": str(path), "IMMICH_API_KEY": "x"}).load_api_key()
        config = settings.load({"IMMICH_API_KEY": "never-print-me"})
        self.assertNotIn("never-print-me", repr(config))
        with self.assertRaisesRegex(SafeError, "required"):
            settings.load({}).load_api_key()

    def test_example_file_documents_every_variable_and_is_disabled(self):
        example = (ROOT / ".env.example").read_text()
        documented = set(re.findall(r"^#? ?([A-Z][A-Z_]+)=", example, re.MULTILINE))
        source = (ROOT / "icloud_immich" / "config.py").read_text()
        used = set(re.findall(r'env(?:\.get\(|, )"([A-Z_]+)"', source))
        self.assertGreater(len(used), 15)
        self.assertEqual(used - documented, {"ICLOUD_IMMICH_DATA"})  # Set by the image.
        self.assertRegex(example, r"(?m)^ENABLED=false$")


class ServeTests(unittest.TestCase):
    def serve(self, config, stop):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            cli.serve(config, stop)
        return [json.loads(line) for line in output.getvalue().splitlines()]

    def test_disabled_service_idles_without_importing(self):
        stop = mock.Mock(spec=threading.Event())
        with mock.patch.object(cli.importer, "run_import") as run:
            events = self.serve(settings.load({}), stop)
        run.assert_not_called()
        stop.wait.assert_called_once_with()
        self.assertEqual(events[0]["event"], "disabled")

    def test_enabled_service_survives_failures_and_hides_unexpected_messages(self):
        stop = threading.Event()
        waits = []

        def wait(seconds):
            waits.append(seconds)
            if len(waits) == 3:
                stop.set()

        config = settings.load({"ENABLED": "true", "ICLOUD_ALBUMS": "A",
                                "IMMICH_URL": "https://immich.example", "SYNC_INTERVAL_HOURS": "6"})
        with mock.patch.object(stop, "wait", wait), \
             mock.patch.object(cli.importer, "run_import",
                               side_effect=[SafeError("reason"), RuntimeError("secret"), {}]) as run:
            events = self.serve(config, stop)
        self.assertEqual((run.call_count, waits), (3, [21600.0] * 3))
        self.assertEqual([event["reason"] for event in events if event["event"] == "stopped"],
                         ["reason", "unexpected_RuntimeError"])
        self.assertNotIn("secret", json.dumps(events))


class OfflineCommandTests(unittest.TestCase):
    def main(self, *argv, **env):
        output, errors = io.StringIO(), io.StringIO()
        with mock.patch.dict("os.environ", env, clear=True), mock.patch.object(cli.signal, "signal"), \
             contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            code = cli.main(list(argv))
        return code, output.getvalue(), errors.getvalue()

    def test_status_and_resolve(self):
        with tempfile.TemporaryDirectory() as directory:
            env = {"ICLOUD_IMMICH_DATA": directory}
            self.assertEqual(json.loads(self.main("status", **env)[1])["photos"], {})
            self.assertEqual(list(Path(directory).iterdir()), [])
            self.assertEqual(self.main("resolve", **env)[0], 2)
            journal = Journal(Path(directory) / "state")
            journal.album("source", "Summer")
            with self.assertRaises(SafeError):
                journal.write("create_album", "source", mock.Mock(side_effect=SafeError("not sent")))
            self.assertEqual(journal.uncertain(), [])
            with self.assertRaises(AmbiguousWrite):
                journal.write("create_album", "source", mock.Mock(side_effect=AmbiguousWrite("lost")))
            journal.close()
            uncertain = json.loads(self.main("status", **env)[1])["uncertain_writes"]
            self.assertEqual([(row["operation"], row["album"]) for row in uncertain], [("create_album", "Summer")])
            self.assertIn("no_album_was_forgotten", self.main("resolve", "--new-album", **env)[2])
            self.assertEqual(json.loads(self.main("resolve", **env)[1])["writes_to_check_again"], 1)
            self.assertEqual(json.loads(self.main("status", **env)[1])["uncertain_writes"], [])

    def test_bad_configuration_and_missing_login_fail_with_a_reason(self):
        code, _, errors = self.main("import", ENABLED="perhaps")
        self.assertEqual((code, errors), (2, "STOP: ENABLED_must_be_true_or_false\n"))
        self.assertEqual(self.main("import", "--limit", "0")[2], "STOP: limit_must_be_at_least_1\n")
        with tempfile.TemporaryDirectory() as directory:
            code, _, errors = self.main("albums", ICLOUD_IMMICH_DATA=directory)
        self.assertEqual((code, errors), (2, "STOP: exactly_one_private_apple_session_required\n"))

    def test_journal_hardlink_cannot_modify_an_external_file(self):
        with tempfile.TemporaryDirectory() as directory:
            state = safety.create_private_dir(Path(directory) / "state")
            outside = Path(directory) / "outside"
            outside.write_bytes(b"not a journal")
            outside.chmod(0o600)
            (state / "import.sqlite3").hardlink_to(outside)
            with self.assertRaises(SafeError):
                Journal(state)
            self.assertEqual(outside.read_bytes(), b"not a journal")


if __name__ == "__main__":
    unittest.main()
