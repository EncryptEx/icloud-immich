"""Offline guard tests. No production host, Apple account, or Immich API is used."""

import hashlib
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest import mock

from icloud_immich.errors import SafeError, UnsupportedImage
from icloud_immich import safety


def jpeg_header_fixture(width=320, height=240):
    """A structural header fixture; not a claim of a fully decodable JPEG."""
    frame = (
        b"\x08" + height.to_bytes(2, "big") + width.to_bytes(2, "big")
        + b"\x03\x01\x11\x00\x02\x11\x01\x03\x11\x01"
    )
    scan = b"\x03\x01\x00\x02\x11\x03\x11\x00\x3f\x00"
    return (
        b"\xff\xd8\xff\xc0" + (len(frame) + 2).to_bytes(2, "big") + frame
        + b"\xff\xda" + (len(scan) + 2).to_bytes(2, "big") + scan
        + b"\x11\x22\xff\x00\x33\xff\xd9"
    )


def cut_photo_with_complete_second_image():
    """A primary image cut inside its scan, then a whole one that ends in EOI."""
    return jpeg_header_fixture()[:-3] + jpeg_header_fixture(160, 120)


class PrivateFilesystemTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.stage = safety.create_private_dir(self.root / "stage")
        self.state = safety.create_private_dir(self.root / "state")

    def write(self, name="photo.jpg", content=None, mode=0o600):
        destination = self.stage / name
        destination.write_bytes(jpeg_header_fixture() if content is None else content)
        destination.chmod(mode)
        return destination

    def test_create_private_directory_does_not_change_existing_permissions(self):
        self.assertEqual(stat.S_IMODE(self.stage.stat().st_mode), 0o700)
        self.assertEqual(safety.create_private_dir(self.stage), self.stage)
        self.stage.chmod(0o755)
        with self.assertRaises(SafeError):
            safety.create_private_dir(self.stage)
        self.assertEqual(stat.S_IMODE(self.stage.stat().st_mode), 0o755)

    def test_no_implicit_creation_of_parent_hierarchy(self):
        with self.assertRaises(SafeError):
            safety.create_private_dir(self.root / "not-created" / "nested")
        self.assertFalse((self.root / "not-created").exists())

    def test_symlink_directory_and_ancestor_are_rejected(self):
        alias = self.root / "alias"
        alias.symlink_to(self.stage, target_is_directory=True)
        with self.assertRaises(SafeError):
            safety.create_private_dir(alias)
        with self.assertRaises(SafeError):
            safety.create_private_dir(alias / "nested")
        self.assertFalse((self.stage / "nested").exists())

    def test_parent_traversal_is_rejected(self):
        with self.assertRaises(SafeError):
            safety.create_private_dir(self.stage / ".." / "escape")
        self.assertFalse((self.root / "escape").exists())

    def test_jpeg_hashes_dimensions_and_timestamp(self):
        data = jpeg_header_fixture(400, 300)
        asset = self.write(content=data)
        os.utime(asset, (1_700_000_000, 1_700_000_000))
        result = safety.inspect_asset(asset, self.stage)
        self.assertEqual(result["width"], 400)
        self.assertEqual(result["height"], 300)
        self.assertEqual(result["size"], len(data))
        self.assertEqual(result["filename"], "photo.jpg")
        self.assertEqual(result["sha256"], hashlib.sha256(data).hexdigest())
        self.assertEqual(result["sha1"], hashlib.sha1(data).hexdigest())
        self.assertEqual(result["modified_at"], "2023-11-14T22:13:20.000Z")
        self.assertEqual(safety.inspect_asset("photo.jpg", self.stage), result)

    def test_changed_content_produces_different_approval_hash(self):
        asset = self.write(content=jpeg_header_fixture(400, 300))
        before = safety.inspect_asset(asset, self.stage)
        asset.write_bytes(jpeg_header_fixture(401, 300))
        after = safety.inspect_asset(asset, self.stage)
        self.assertNotEqual(before["sha256"], after["sha256"])

    def test_file_changed_during_hash_is_rejected(self):
        asset = self.write()
        real_sha256 = hashlib.sha256

        class ChangingDigest:
            def __init__(self):
                self.digest = real_sha256()

            def update(self, content):
                self.digest.update(content)
                with asset.open("ab") as target:
                    target.write(b"changed")

            def hexdigest(self):
                return self.digest.hexdigest()

        with mock.patch.object(safety.hashlib, "sha256", ChangingDigest):
            with self.assertRaises(SafeError):
                safety.inspect_asset(asset, self.stage)

    def test_asset_outside_root_nested_and_parent_traversal_rejected(self):
        asset = self.write()
        with self.assertRaises(SafeError):
            safety.inspect_asset(self.root / "other.jpg", self.stage)
        with self.assertRaises(SafeError):
            safety.inspect_asset("../stage/photo.jpg", self.stage)
        with self.assertRaises(SafeError):
            safety.inspect_asset("subfolder/photo.jpg", self.stage)
        self.assertTrue(asset.exists())

    def test_asset_symlink_hardlink_and_fifo_rejected(self):
        asset = self.write()
        alias = self.stage / "alias.jpg"
        alias.symlink_to(asset)
        with self.assertRaises(SafeError):
            safety.inspect_asset(alias, self.stage)
        alias.unlink()
        os.link(asset, alias)
        with self.assertRaises(SafeError):
            safety.inspect_asset(alias, self.stage)
        alias.unlink()
        fifo = self.stage / "fifo.jpg"
        os.mkfifo(fifo, 0o600)
        with self.assertRaises(SafeError):
            safety.inspect_asset(fifo, self.stage)

    def test_non_jpeg_truncation_and_missing_frame_rejected(self):
        cases = [
            b"not an image at all",
            jpeg_header_fixture()[:-2],
            b"\xff\xd8\xff\xc0\xff\xff" + b"x" * 32 + b"\xff\xd9",
            b"\xff\xd8\xff\xda\x00\x0c" + b"x" * 30 + b"\xff\xd9",
        ]
        for index, content in enumerate(cases):
            with self.subTest(case=index):
                asset = self.write(f"bad-{index}.jpg", content)
                with self.assertRaises(SafeError):
                    safety.inspect_asset(asset, self.stage)

    def test_data_after_a_complete_image_is_kept_in_size_and_hashes(self):
        image = jpeg_header_fixture(400, 300)
        for extra in (b"\x00" * 5000, b"gain-map\xff", jpeg_header_fixture(160, 120)):
            with self.subTest(extra=extra[:8]):
                data = image + extra
                result = safety.inspect_asset(self.write(content=data), self.stage)
                self.assertEqual((result["width"], result["height"], result["size"]), (400, 300, len(data)))
                self.assertEqual(result["sha256"], hashlib.sha256(data).hexdigest())
                self.assertEqual(result["sha1"], hashlib.sha1(data).hexdigest())

    def test_multiple_scans_restarts_and_fill_bytes_are_walked(self):
        image = jpeg_header_fixture()
        scan = image[image.index(b"\xff\xda"):-2]
        data = image[:-2] + b"\xff\xd0\x44" + scan + b"\xff\xff\xd9" + b"extra"
        self.assertEqual(safety.inspect_asset(self.write(content=data), self.stage)["size"], len(data))

    def test_cut_photos_are_rejected_whatever_follows_or_precedes_the_cut(self):
        image = jpeg_header_fixture()
        thumbnail = jpeg_header_fixture(16, 12)
        exif = b"\xff\xe1" + (len(thumbnail) + 2).to_bytes(2, "big") + thumbnail
        cases = {
            "cut scan": image[:-2] + b"\x55" * 100,
            "cut marker": image[:-1],
            "cut scan, whole thumbnail": image[:2] + exif + image[2:-2] + b"\x55" * 100,
            "cut scan, whole second image": cut_photo_with_complete_second_image(),
            "segment past the end": image[:-2] + b"\xff\xe1\xff\xf0" + b"x" * 40 + b"\xff\xd9",
            "no scan": image[:image.index(b"\xff\xda")] + b"\xff\xd9" + b"x" * 40,
        }
        for name, content in cases.items():
            with self.subTest(name), self.assertRaises(UnsupportedImage):
                safety.inspect_asset(self.write(content=content), self.stage)

    def test_pixel_and_side_limits(self):
        for width, height in ((20_001, 1), (10_001, 10_000), (1, 20_001), (0, 100)):
            with self.subTest(width=width, height=height):
                asset = self.write(content=jpeg_header_fixture(width, height))
                with self.assertRaises(SafeError):
                    safety.inspect_asset(asset, self.stage)
        asset = self.write(content=jpeg_header_fixture(8064, 6048))
        self.assertEqual(safety.inspect_asset(asset, self.stage)["width"], 8064)

    def test_oversized_file_is_rejected_before_hashing(self):
        asset = self.write()
        # A sparse test file allocates no large payload and exercises admission.
        with asset.open("r+b") as target:
            target.truncate(safety.MAX_FILE_BYTES + 1)
        with mock.patch.object(safety.hashlib, "sha256") as digest:
            with self.assertRaises(SafeError):
                safety.inspect_asset(asset, self.stage)
            digest.assert_not_called()

    def test_staging_limits_and_nonrecursive_enumeration(self):
        self.write("one.jpg", b"ab")
        self.write("two.jpg", b"cd")
        self.assertEqual(safety.stage_usage(self.stage), {"bytes": 4, "files": 2})
        with self.assertRaises(SafeError):
            safety.stage_usage(self.stage, max_bytes=3)
        with self.assertRaises(SafeError):
            safety.stage_usage(self.stage, max_files=1)
        (self.stage / "nested").mkdir(mode=0o700)
        with self.assertRaises(SafeError):
            safety.stage_usage(self.stage)

    def test_staging_symlink_is_never_followed(self):
        (self.stage / "external").symlink_to(self.root, target_is_directory=True)
        with self.assertRaises(SafeError):
            safety.stage_usage(self.stage)

    def test_private_secret_exact_value_and_read_only_mode(self):
        secret = self.root / "secret"
        secret.write_bytes(b" leading and trailing spaces \r\n")
        secret.chmod(0o600)
        self.assertEqual(safety.load_secret(secret), " leading and trailing spaces ")
        secret.chmod(0o400)
        self.assertEqual(safety.load_secret(secret), " leading and trailing spaces ")

    def test_insecure_secret_permissions_and_symlinks_rejected(self):
        secret = self.root / "secret"
        secret.write_text("never-print-this-value")
        secret.chmod(0o644)
        with self.assertRaises(SafeError) as caught:
            safety.load_secret(secret)
        self.assertNotIn("never-print-this-value", str(caught.exception))
        self.assertNotIn(str(secret), str(caught.exception))
        self.assertEqual(stat.S_IMODE(secret.stat().st_mode), 0o644)
        secret.chmod(0o600)
        alias = self.root / "secret-link"
        alias.symlink_to(secret)
        with self.assertRaises(SafeError):
            safety.load_secret(alias)

    def test_secret_bad_content_and_size_rejected(self):
        for content in (b"", b"a\nb", b"a\x00b", b"\xff", b"a" * 8193):
            secret = self.root / "secret"
            secret.write_bytes(content)
            secret.chmod(0o600)
            with self.subTest(size=len(content)):
                with self.assertRaises(SafeError):
                    safety.load_secret(secret)

    def test_exclusive_lock_refuses_overlap_and_preserves_inode(self):
        lock_path = self.state / ".import.lock"
        with safety.exclusive_lock(self.state):
            inode = lock_path.stat().st_ino
            with self.assertRaisesRegex(SafeError, "another_import_is_active"):
                with safety.exclusive_lock(self.state):
                    self.fail("second lock entered")
        self.assertTrue(lock_path.exists())
        with safety.exclusive_lock(self.state):
            self.assertEqual(lock_path.stat().st_ino, inode)
        self.assertEqual(stat.S_IMODE(lock_path.stat().st_mode), 0o600)

    def test_lock_does_not_truncate_existing_content(self):
        lock_path = self.state / ".import.lock"
        lock_path.write_bytes(b"preserve")
        lock_path.chmod(0o600)
        with safety.exclusive_lock(self.state):
            pass
        self.assertEqual(lock_path.read_bytes(), b"preserve")

    def test_lock_preserves_caller_exception_and_releases(self):
        original = OSError("caller-operation-failed")
        with self.assertRaises(OSError) as caught:
            with safety.exclusive_lock(self.state):
                raise original
        self.assertIs(caught.exception, original)
        with safety.exclusive_lock(self.state):
            pass

    def test_lock_symlink_is_rejected_without_target_modification(self):
        target = self.root / "unrelated"
        target.write_bytes(b"preserve")
        target.chmod(0o600)
        (self.state / ".import.lock").symlink_to(target)
        with self.assertRaises(SafeError):
            with safety.exclusive_lock(self.state):
                self.fail("symlink lock entered")
        self.assertEqual(target.read_bytes(), b"preserve")


class ResourceAdmissionTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.stage = safety.create_private_dir(Path(self.temporary.name) / "stage")
        self.memory = {
            "MemAvailable": 2 * safety.GiB,
            "SwapTotal": 2 * safety.GiB,
            "SwapFree": 512 * safety.MiB,
        }
        self.load = 0.1
        self.disk_free = 8 * safety.GiB

    def check(self, **overrides):
        return safety.check_resources(
            self.stage,
            meminfo_reader=lambda: self.memory,
            load_reader=lambda: (self.load, 0.1, 0.1),
            disk_free_reader=lambda path: self.disk_free,
            **overrides,
        )

    def test_returns_snapshot_not_enforcement_claim(self):
        result = self.check()
        self.assertEqual(result["mem_available_bytes"], 2 * safety.GiB)
        self.assertEqual(result["stage_bytes"], 0)
        self.assertEqual(result["stage_files"], 0)

    def test_memory_threshold(self):
        self.memory["MemAvailable"] = 512 * safety.MiB - 1
        with self.assertRaisesRegex(SafeError, "insufficient_available_memory_pause"):
            self.check()

    def test_full_or_missing_swap_is_not_a_reason_to_stop(self):
        self.memory["SwapFree"] = 0
        self.check()
        self.memory["SwapTotal"] = 0
        self.assertEqual(self.check()["swap_total_bytes"], 0)

    def test_disk_and_load_thresholds(self):
        self.disk_free = 5 * safety.GiB - 1
        with self.assertRaisesRegex(SafeError, "insufficient_staging_filesystem_space_pause"):
            self.check()
        self.disk_free = 8 * safety.GiB
        self.load = 2.01
        with self.assertRaisesRegex(SafeError, "host_load_too_high_pause"):
            self.check()

    def test_exact_thresholds_are_admitted(self):
        self.memory["MemAvailable"] = 512 * safety.MiB
        self.disk_free = 5 * safety.GiB
        self.load = 2.0
        self.check()

    def test_unavailable_or_invalid_metrics_fail_closed(self):
        del self.memory["MemAvailable"]
        with self.assertRaises(SafeError):
            self.check()
        self.memory["MemAvailable"] = True
        with self.assertRaises(SafeError):
            self.check()
        self.memory["MemAvailable"] = 2 * safety.GiB
        self.load = float("nan")
        with self.assertRaises(SafeError):
            self.check()
        self.load = 0.1
        self.memory["SwapFree"] = self.memory["SwapTotal"] + 1
        with self.assertRaises(SafeError):
            self.check()

    def test_staging_violation_stops_admission(self):
        (self.stage / "unexpected-directory").mkdir(mode=0o700)
        with self.assertRaises(SafeError):
            self.check()

    def test_invalid_thresholds_rejected(self):
        for overrides in (
            {"min_mem_bytes": 0}, {"min_disk_bytes": -1},
            {"max_load": float("inf")}, {"max_load": True},
        ):
            with self.subTest(overrides=overrides):
                with self.assertRaises(SafeError):
                    self.check(**overrides)


if __name__ == "__main__":
    unittest.main()
