"""All settings come from environment variables; see .env.example."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import math
import os
from pathlib import Path
import re
from typing import Mapping

from . import safety
from .errors import SafeError


# The API contract in immich.py was reviewed against this release.
REVIEWED_IMMICH_VERSION = "4.0.1"


@dataclass(frozen=True)
class Config:
    enabled: bool
    albums: tuple[str, ...]
    immich_url: str
    api_key: str = field(repr=False)
    api_key_file: str
    allow_insecure_http: bool
    immich_version: dict[str, int]
    album_prefix: str
    interval_hours: float
    max_uploads: int
    max_file_bytes: int
    pause_seconds: float
    min_disk_bytes: int
    min_memory_bytes: int
    max_load: float
    min_immich_free_bytes: int
    tcp_mss: int | None
    data: Path

    @property
    def stage(self) -> Path:
        return self.data / "stage"

    @property
    def state(self) -> Path:
        return self.data / "state"

    @property
    def apple(self) -> Path:
        return self.data / "apple"

    def load_api_key(self) -> str:
        if self.api_key and self.api_key_file:
            raise SafeError("set_only_one_of_IMMICH_API_KEY_and_IMMICH_API_KEY_FILE")
        if self.api_key_file:
            return safety.load_secret(self.api_key_file)
        if not self.api_key:
            raise SafeError("IMMICH_API_KEY_or_IMMICH_API_KEY_FILE_is_required")
        return self.api_key

    def require_import_settings(self) -> None:
        if not self.albums:
            raise SafeError("ICLOUD_ALBUMS_is_required")
        if not self.immich_url:
            raise SafeError("IMMICH_URL_is_required")


def _boolean(env: Mapping[str, str], name: str) -> bool:
    value = env.get(name, "").strip().lower()
    if value in ("", "false", "0", "no", "off"):
        return False
    if value in ("true", "1", "yes", "on"):
        return True
    raise SafeError(f"{name}_must_be_true_or_false")


def _number(env: Mapping[str, str], name: str, default: float, low: float, high: float,
            *, whole: bool = False):
    raw = env.get(name, "").strip()
    try:
        value = (int(raw) if whole else float(raw)) if raw else default
    except ValueError:
        raise SafeError(f"{name}_must_be_a_number") from None
    if not math.isfinite(value) or not low <= value <= high:
        raise SafeError(f"{name}_must_be_between_{low:g}_and_{high:g}")
    return value


def _albums(raw: str) -> tuple[str, ...]:
    raw = raw.strip()
    if raw.startswith("["):
        try:
            values = json.loads(raw)
        except ValueError:
            raise SafeError("ICLOUD_ALBUMS_is_not_a_valid_JSON_list") from None
        if not all(isinstance(value, str) and value for value in values):
            raise SafeError("ICLOUD_ALBUMS_must_be_a_list_of_names_or_ids")
    else:
        values = [value.strip() for value in raw.split(",") if value.strip()]
    if len(set(values)) != len(values):
        raise SafeError("ICLOUD_ALBUMS_contains_a_repeated_entry")
    return tuple(values)


def load(env: Mapping[str, str] | None = None) -> Config:
    env = os.environ if env is None else env
    version = env.get("IMMICH_VERSION", "").strip() or REVIEWED_IMMICH_VERSION
    match = re.fullmatch(r"v?([0-9]{1,5})\.([0-9]{1,5})\.([0-9]{1,5})", version)
    if not match:
        raise SafeError("IMMICH_VERSION_must_look_like_4.0.1")
    prefix = env.get("IMMICH_ALBUM_PREFIX", "iCloud - ")
    if len(prefix) > 100 or any(ord(char) < 32 for char in prefix):
        raise SafeError("IMMICH_ALBUM_PREFIX_is_invalid")
    mss = _number(env, "APPLE_TCP_MSS", 0, 0, 1460, whole=True)
    if 0 < mss < 536:
        raise SafeError("APPLE_TCP_MSS_must_be_empty_or_between_536_and_1460")
    return Config(
        enabled=_boolean(env, "ENABLED"),
        albums=_albums(env.get("ICLOUD_ALBUMS", "")),
        immich_url=env.get("IMMICH_URL", "").strip(),
        api_key=env.get("IMMICH_API_KEY", "").strip(),
        api_key_file=env.get("IMMICH_API_KEY_FILE", "").strip(),
        allow_insecure_http=_boolean(env, "IMMICH_ALLOW_INSECURE_HTTP"),
        immich_version=dict(zip(("major", "minor", "patch"), map(int, match.groups()))),
        album_prefix=prefix,
        interval_hours=_number(env, "SYNC_INTERVAL_HOURS", 24, 1, 720),
        max_uploads=_number(env, "MAX_UPLOADS_PER_RUN", 0, 0, 1_000_000, whole=True),
        max_file_bytes=_number(env, "MAX_FILE_MIB", 100, 1, 2048, whole=True) * safety.MiB,
        pause_seconds=_number(env, "PAUSE_SECONDS", 2, 0, 3600),
        min_disk_bytes=int(_number(env, "MIN_LOCAL_FREE_GIB", 5, 0.1, 100_000) * safety.GiB),
        min_memory_bytes=_number(env, "MIN_LOCAL_MEMORY_MIB", 512, 1, 1_000_000, whole=True) * safety.MiB,
        max_load=_number(env, "MAX_LOAD", max(2, os.cpu_count() or 1), 0.1, 1024),
        min_immich_free_bytes=int(_number(env, "MIN_IMMICH_FREE_GIB", 50, 0, 1_000_000) * safety.GiB),
        tcp_mss=mss or None,
        data=Path(env.get("ICLOUD_IMMICH_DATA", "").strip() or "/data"),
    )
