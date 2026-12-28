"""Command line entry point. Only 'import' and an enabled 'serve' write to Immich."""

from __future__ import annotations

import argparse
import dataclasses
import signal
import sys
import threading

from . import __version__, config as settings, importer, safety
from .apple import AppleReader
from .diagnose import diagnose
from .errors import SafeError, StopRequested
from .journal import FILENAME, Journal


def login(config: settings.Config) -> None:
    importer.prepare_directories(config)
    with safety.exclusive_lock(config.state):
        account = safety.prompt_secret("Apple account (hidden): ").strip()
        AppleReader.auth(config.apple, account, tcp_mss=config.tcp_mss).close()
    importer.emit(event="login_saved")


def session(config: settings.Config) -> None:
    importer.prepare_directories(config)
    with safety.exclusive_lock(config.state):
        importer.emit(event="session", **diagnose(config.apple, tcp_mss=config.tcp_mss))


def albums(config: settings.Config) -> None:
    importer.prepare_directories(config)
    with safety.exclusive_lock(config.state):
        reader = AppleReader.auth(config.apple, None, cached_only=True, tcp_mss=config.tcp_mss)
        try:
            for album in reader.list_albums(wait_seconds=210):
                importer.emit(event="album", **album)
        finally:
            reader.close()


def status(config: settings.Config) -> None:
    if not (config.state / FILENAME).exists():
        importer.emit(event="status", enabled=config.enabled, photos={}, uncertain_writes=[])
        return
    journal = Journal(config.state)
    try:
        importer.emit(event="status", enabled=config.enabled, photos=journal.summary(),
                      uncertain_writes=journal.uncertain())
    finally:
        journal.close()


def resolve(config: settings.Config, *, new_album: bool = False) -> None:
    if not (config.state / FILENAME).exists():
        raise SafeError("nothing_to_resolve")
    with safety.exclusive_lock(config.state):
        journal = Journal(config.state)
        try:
            importer.emit(event="resolved", writes_to_check_again=journal.abandon_uncertain(new_album=new_album))
        finally:
            journal.close()


def serve(config: settings.Config, stop: threading.Event) -> None:
    if not config.enabled:
        # Stay idle instead of exiting, so a restart policy does not loop.
        importer.emit(event="disabled", hint="Set ENABLED=true and recreate the container.")
        stop.wait()
        return
    config.require_import_settings()
    while not stop.is_set():
        try:
            importer.run_import(config, stop)
        except StopRequested:
            break
        except SafeError as error:
            importer.emit(event="stopped", reason=str(error))
        except Exception as error:
            # The type only: messages from dependencies may contain secrets.
            importer.emit(event="stopped", reason="unexpected_" + type(error).__name__)
        importer.emit(event="sleeping", hours=config.interval_hours)
        stop.wait(config.interval_hours * 3600)


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(prog="icloud-immich", description="Import iCloud Shared Albums into Immich.")
    root.add_argument("--version", action="version", version=__version__)
    commands = root.add_subparsers(dest="command", required=True)
    commands.add_parser("login", help="sign in to Apple interactively and save the session")
    commands.add_parser("session", help="check the saved Apple session without signing in")
    commands.add_parser("albums", help="list the shared albums of the account")
    commands.add_parser("dry-run", help="count what an import would process; changes nothing")
    run = commands.add_parser("import", help="run one import now")
    run.add_argument("--limit", type=int, metavar="N", help="stop after N uploads")
    commands.add_parser("status", help="show the local journal; no network")
    settle = commands.add_parser("resolve", help="let the next import re-check writes whose outcome is unknown")
    settle.add_argument("--new-album", action="store_true",
                        help="the Immich album was deleted: create a new one for the photo in question")
    commands.add_parser("serve", help="import periodically, only if ENABLED=true")
    return root


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    stop = threading.Event()

    def request_stop(_signum, _frame):
        # First signal: finish the photo in progress. Second one: abort now.
        if stop.is_set():
            raise KeyboardInterrupt
        stop.set()

    graceful = args.command in ("import", "dry-run", "serve")
    for number in (signal.SIGTERM, signal.SIGINT):
        signal.signal(number, request_stop if graceful else signal.default_int_handler)
    try:
        config = settings.load()
        if args.command == "serve":
            serve(config, stop)
        elif args.command == "dry-run":
            importer.dry_run(config, stop)
        elif args.command == "import":
            if args.limit is not None:
                if args.limit < 1:
                    raise SafeError("limit_must_be_at_least_1")
                config = dataclasses.replace(config, max_uploads=args.limit)
            importer.run_import(config, stop)
        elif args.command == "resolve":
            resolve(config, new_album=args.new_album)
        else:
            {"login": login, "session": session, "albums": albums,
             "status": status}[args.command](config)
    except (StopRequested, KeyboardInterrupt):
        print("Stopped.", file=sys.stderr)
        return 130
    except SafeError as error:
        print(f"STOP: {error}", file=sys.stderr)
        return 2
    except Exception as error:
        print(f"STOP: unexpected_{type(error).__name__}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
