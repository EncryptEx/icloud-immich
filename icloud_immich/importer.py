"""Serial import: one photo at a time from iCloud, through scratch, to Immich."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import threading
from typing import Any, Callable

from . import safety
from .apple import MAX_CATALOG_WAIT_SECONDS, AppleReader
from .config import Config
from .errors import PhotoTooLarge, SafeError, StopRequested, UnsupportedImage
from .immich import ImmichClient
from .journal import FINAL, FILENAME, Journal


PAGE = 10
MAX_READ_RETRIES = 20
_SCRATCH = re.compile(r"photo-[0-9a-f]{64}\.jpg\Z")


def emit(**event: Any) -> None:
    # JSON escapes control characters in album names received from Apple.
    print(json.dumps(event, ensure_ascii=False), flush=True)


def source_key(album_id: str, asset_id: str) -> str:
    return hashlib.sha256((album_id + "\0" + asset_id).encode()).hexdigest()


class Session:
    """What a dry run and an import share: guards, Apple access and retries."""

    def __init__(self, config: Config, stop: threading.Event, *, write: bool,
                 reader_factory: Callable = AppleReader.auth, client_factory: Callable = ImmichClient):
        self.config, self.stop, self.reader = config, stop, None
        self._reader_factory = reader_factory
        self._read_retries = 0
        self.client = client_factory(
            config.immich_url, config.load_api_key(), write_enabled=write, timeout=60,
            max_upload_bytes=config.max_file_bytes, max_duration=3600,
            allow_insecure_http=config.allow_insecure_http)

    def close(self) -> None:
        if self.reader is not None:
            self.reader.close()

    def wait(self, seconds: float) -> None:
        if self.stop.wait(seconds):
            raise StopRequested("stop_requested")

    def check_server(self) -> None:
        version = self.client.version()
        if version != self.config.immich_version:
            show = lambda value: "{major}.{minor}.{patch}".format(**value)
            raise SafeError(f"immich_version_is_{show(version)}_but_IMMICH_VERSION_is_"
                            f"{show(self.config.immich_version)}")
        self.client.ping()
        self.check_storage()

    def check_storage(self) -> None:
        if self.client.storage()["diskAvailableRaw"] < self.config.min_immich_free_bytes:
            raise SafeError("immich_free_space_below_MIN_IMMICH_FREE_GIB")

    def guard(self) -> None:
        """Run before every download and upload. Waits out a busy host."""
        self.wait(0)
        for attempt in range(11):
            try:
                safety.check_resources(
                    self.config.stage, min_mem_bytes=self.config.min_memory_bytes,
                    min_disk_bytes=self.config.min_disk_bytes + self.config.max_file_bytes,
                    max_load=self.config.max_load, max_stage_bytes=self.config.max_file_bytes)
                break
            except SafeError as error:
                if attempt == 10 or not str(error).endswith("_pause"):
                    raise
                emit(event="waiting", reason=str(error))
                self.wait(60)
        self.check_storage()

    def select_albums(self) -> list[dict[str, Any]]:
        for attempt in range(2):
            self.reader = self._reader_factory(self.config.apple, None, cached_only=True,
                                               tcp_mss=self.config.tcp_mss)
            self.reader.set_metadata_wait(MAX_CATALOG_WAIT_SECONDS)
            try:
                catalogue = self.reader.list_albums(wait_seconds=MAX_CATALOG_WAIT_SECONDS)
                break
            except SafeError as error:
                if attempt or not any(code in str(error) for code in (
                    "read_timeout", "connection_timeout", "catalogue_total_time_limit",
                )):
                    raise
                self.reader.close()
                emit(event="retry", phase="catalogue")
                self.wait(15)
        selected = []
        for wanted in self.config.albums:
            matches = [album for album in catalogue if wanted in (album["name"], album["id"])]
            quoted = json.dumps(wanted, ensure_ascii=False)
            if not matches:
                raise SafeError(f"album_not_found: {quoted}")
            if len(matches) > 1:
                raise SafeError(f"album_name_is_ambiguous_use_its_id: {quoted}")
            if not matches[0]["readable"]:
                raise SafeError(f"album_is_public_pending_or_unsupported: {quoted}")
            if matches[0] in selected:
                raise SafeError(f"album_selected_twice: {quoted}")
            selected.append(matches[0])
        return selected

    def read(self, action: Callable, phase: str):
        """Only reads that timed out are repeated, within a small budget."""
        for attempt in range(3):
            try:
                return action()
            except SafeError:
                if attempt == 2 or self._read_retries >= MAX_READ_RETRIES or not self.reader._retryable_timeout:
                    raise
                self.reader.resume_timed_out_read()
                self._read_retries += 1
                emit(event="retry", phase=phase)
                self.wait(15 * (attempt + 1))

    def pages(self, album: dict[str, Any], count: int):
        """Yield (elements examined, importable JPEG assets) for each page."""
        for offset in range(0, count, PAGE):
            self.wait(0)
            expected = min(PAGE, count - offset)
            assets = self.read(lambda: self.reader.list_assets(
                album["id"], limit=expected, start_offset=offset, jpeg_only=True,
                max_jpeg_bytes=self.config.max_file_bytes), "metadata")
            if self.reader.last_discovery["examined"] != expected:
                raise SafeError("album_changed_during_import_run_again")
            yield expected, assets


def prepare_directories(config: Config) -> None:
    for path in (config.stage, config.state, config.apple):
        safety.create_private_dir(path)


def dry_run(config: Config, stop: threading.Event, **factories: Callable) -> dict[str, Any]:
    """Read metadata only. Nothing is downloaded and nothing changes in Immich."""
    config.require_import_settings()
    prepare_directories(config)
    with safety.exclusive_lock(config.state):
        # Do not leave a journal behind merely because someone looked.
        journal = Journal(config.state) if (config.state / FILENAME).exists() else None
        session = None
        try:
            session = Session(config, stop, write=False, **factories)
            session.check_server()
            totals = {"elements": 0, "already_handled": 0, "to_process": 0, "without_usable_jpeg": 0}
            for album in session.select_albums():
                count = session.read(lambda: session.reader.count_assets(album["id"]), "count")
                row = {"elements": count, "already_handled": 0, "to_process": 0, "without_usable_jpeg": 0}
                for examined, assets in session.pages(album, count):
                    row["without_usable_jpeg"] += examined - len(assets)
                    for asset in assets:
                        known = journal and journal.asset(source_key(album["id"], asset["id"]))
                        row["already_handled" if known and known[0] in FINAL else "to_process"] += 1
                emit(event="album", album=album["name"], **row)
                totals = {key: totals[key] + row[key] for key in totals}
            result = {"dry_run": True, **totals,
                      "uncertain_writes": len(journal.uncertain()) if journal else 0}
            emit(event="finished", **result)
            return result
        finally:
            if session is not None:
                session.close()
            if journal is not None:
                journal.close()


def run_import(config: Config, stop: threading.Event, **factories: Callable) -> dict[str, int]:
    config.require_import_settings()
    prepare_directories(config)
    with safety.exclusive_lock(config.state):
        journal = Journal(config.state)
        session = None
        try:
            journal.ensure_clear()
            clear_scratch(config.stage)
            session = Session(config, stop, write=True, **factories)
            session.check_server()
            uploads = 0
            for album in session.select_albums():
                count = session.read(lambda: session.reader.count_assets(album["id"]), "count")
                journal.album(album["id"], album["name"])
                emit(event="album", album=album["name"], elements=count)
                excluded = 0
                for examined, assets in session.pages(album, count):
                    excluded += examined - len(assets)
                    for asset in assets:
                        key = source_key(album["id"], asset["id"])
                        known = journal.asset(key)
                        if known and known[0] in FINAL:
                            continue
                        if config.max_uploads and uploads >= config.max_uploads:
                            emit(event="upload_limit_reached", uploads=uploads)
                            emit(event="finished", summary=journal.summary())
                            return journal.summary()
                        uploads += import_photo(session, journal, album, asset, key)
                        emit(event="progress", album=album["name"], summary=journal.summary())
                        session.wait(config.pause_seconds)
                emit(event="album_done", album=album["name"], without_usable_jpeg=excluded)
                if session.read(lambda: session.reader.count_assets(album["id"]), "count") != count:
                    raise SafeError("album_changed_during_import_run_again")
            emit(event="finished", summary=journal.summary())
            return journal.summary()
        finally:
            if session is not None:
                session.close()
            journal.close()


def import_photo(session: Session, journal: Journal, album: dict[str, Any],
                 asset: dict[str, Any], key: str) -> bool:
    """Bring one photo to a final state. Returns whether it was uploaded."""
    config, client = session.config, session.client
    journal.add_asset(key, album["id"])
    status, remote = journal.asset(key)
    if status == "uploaded":  # Interrupted between the upload and the album.
        add_to_album(session, journal, album, key, remote)
        return False
    if asset["created_at"] is None:
        journal.set_asset(key, "skipped_no_date")
        return False
    session.guard()
    path = config.stage / f"photo-{key}.jpg"
    try:
        downloaded = session.read(lambda: session.reader.download_one(
            album["id"], asset["id"], path, max_bytes=config.max_file_bytes,
            allow_header_size=True), "download")
    except PhotoTooLarge:
        # Not final: a later run tries again, in case MAX_FILE_MIB was raised.
        journal.set_asset(key, "skipped_too_large")
        return False
    try:
        meta = safety.inspect_asset(path, config.stage, max_bytes=config.max_file_bytes)
    except UnsupportedImage:
        journal.set_asset(key, "skipped_unsupported")
        path.unlink()
        return False
    if meta["sha256"] != downloaded["sha256"]:
        raise SafeError("download_changed_on_disk")
    created = False
    check = client.check_duplicates([{"id": key, "checksum": meta["sha1"]}])[0]
    if check["action"] == "accept":
        ensure_album(session, journal, album)
        session.guard()
        uploaded = journal.write("upload", key, lambda: client.upload(
            path, downloaded["filename"], downloaded["created_at"], meta["modified_at"],
            expected_sha256=meta["sha256"]))
        created = uploaded["status"] == "created"
        if created:
            add_to_album(session, journal, album, key, uploaded["id"])
    elif check["reason"] != "duplicate":
        journal.set_asset(key, "skipped_unsupported")
    elif check["isTrashed"]:
        journal.set_asset(key, "skipped_trashed", check["assetId"])
    elif journal.uploaded_by_us(key, check["assetId"]):
        journal.set_asset(key, "uploaded", check["assetId"])
        add_to_album(session, journal, album, key, check["assetId"])
    else:
        journal.set_asset(key, "existing_duplicate", check["assetId"])
    # Only this run's own scratch copy is removed, after its result is recorded.
    path.unlink()
    return created


def ensure_album(session: Session, journal: Journal, album: dict[str, Any]) -> str:
    remote = journal.remote_album(album["id"])
    if remote is None:
        name = (session.config.album_prefix + album["name"])[:200]
        remote = journal.write("create_album", album["id"], lambda: session.client.create_album(name))["id"]
    return remote


def add_to_album(session: Session, journal: Journal, album: dict[str, Any], key: str, remote: str) -> None:
    target = ensure_album(session, journal, album)

    def associate() -> dict[str, str]:
        session.client.add_to_album(target, [remote])
        return {"id": remote}

    journal.write("associate", key, associate)


def clear_scratch(stage: Path) -> None:
    """Remove leftovers of an interrupted run; refuse to touch anything else."""
    leftovers = list(stage.iterdir())
    if any(not _SCRATCH.fullmatch(path.name) for path in leftovers):
        raise SafeError("unexpected_file_in_stage_directory")
    for path in leftovers:
        path.unlink()
