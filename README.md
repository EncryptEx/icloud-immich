# icloud-immich

[![CI](https://github.com/EncryptEx/icloud-immich/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/EncryptEx/icloud-immich/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

Copy your private iCloud Shared Albums into [Immich](https://immich.app). It never deletes anything, skips what Immich already has, and stays off until you turn it on.

You need Linux, Docker Compose v2 and Immich 4.x:

```bash
git clone https://github.com/EncryptEx/icloud-immich.git && cd icloud-immich
cp .env.example .env && chmod 600 .env
mkdir -m 700 data
docker compose build
```

Set `IMMICH_URL` and `IMMICH_API_KEY` in `.env`. The key needs four permissions: `asset.upload`, `album.create`, `albumAsset.create` and `server.storage`. Then sign in to Apple and list your albums:

```bash
docker compose run --rm importer login
docker compose run --rm importer albums
```

Put the ones you want in `ICLOUD_ALBUMS`, and start with a single photo:

```bash
docker compose run --rm importer dry-run            # changes nothing in Immich
docker compose run --rm importer import --limit 1   # one photo
docker compose run --rm importer import             # the rest
```

Immich in another container, a user id other than 1000, or the key in a file? See [Setup](docs/setup.md).

> [!IMPORTANT]
> This project is not affiliated with Apple or Immich. It uses the private protocol behind icloud.com, through [pyicloud](https://github.com/timlaing/pyicloud), and Apple can change it at any time. Shared albums hold reduced copies, so this is not a backup of your originals.

## Why

Photos that friends and family add to a shared album never reach your own library, so Immich doesn't see them. Saving them by hand works once, not every week.

- **Never deletes.** The Immich client has no delete, replace or edit operation, and nothing changes in iCloud.
- **Picks up where it left off.** A local SQLite journal remembers every photo.
- **Easy on your server.** One transfer at a time with capped bandwidth, in a container limited to 256 MiB of RAM and half a CPU.

## Turn it on and off

Set `ENABLED=true` in `.env` to import new photos every `SYNC_INTERVAL_HOURS`, 24 by default. Then apply it:

```bash
docker compose up -d
docker compose logs -f
```

To turn it off, set `ENABLED=false` and run `docker compose up -d` again, or remove the service with `docker compose down`. Either way it finishes the photo in progress and keeps the journal. Immich may go on with thumbnails and machine learning for photos it already has.

`ENABLED` only controls the service. The commands below always work.

## Commands

Run them with `docker compose run --rm importer <command>`.

| Command | What it does | Contacts |
|---|---|---|
| `login` | Signs in to Apple and saves the session | Apple |
| `session` | Checks the saved session | Apple |
| `albums` | Lists your shared albums | Apple |
| `dry-run` | Counts what an import would process | Apple, Immich (read) |
| `import [--limit N]` | Runs one import | Apple, Immich (**write**) |
| `status` | Shows the local journal | Nobody |
| `resolve [--new-album]` | Clears an [uncertain write](docs/troubleshooting.md#uncertain-writes) for another look | Nobody |
| `serve` | The service: imports periodically if `ENABLED=true` | Apple, Immich (**write**) |

Output is one JSON object per line. It includes album names, so check it before you share it. Every setting is explained in [`.env.example`](.env.example).

## Apple sign-in

`login` asks for your account, password and six-digit code with hidden input. The password is never stored; the session is saved in `data/apple`.

**Treat `data/apple` like your password.** Apple has no read-only token for shared albums, so a stolen session reaches more of your account than this tool ever uses.

Codes from a trusted device or by SMS work. Security keys, the older two-step verification and Apple's newer trusted-device bridge don't. Don't weaken your account's security to get around that.

Imports never ask for a password or send a code. When the session expires they stop, and you run `login` again. [Switching accounts and revoking access](docs/setup.md#apple-session).

## What gets imported

| | |
|---|---|
| **Imported** | JPEG photos, up to `MAX_FILE_MIB`, from private shared albums that you own or have joined. Includes iPhone HDR and MPF files, which carry extra data after the image: they are uploaded byte for byte |
| **Skipped** | Videos · items without a JPEG version · photos without a date · incomplete or damaged JPEGs |
| **Not supported** | Your iCloud Photos library · regular albums · the iCloud Shared Photo Library · albums with a public website · pending invitations, which are never accepted for you |

Some limits to know about:

- **Reduced quality.** Apple shrinks photos in shared albums, typically to 2048 pixels on the long edge, and may remove metadata.
- **Only exact duplicates are detected.** If your phone already uploaded the original, the shared copy is a different file and both will appear.
- **One way, additions only.** Deletions, captions, comments, likes and album renames are not synced. Photos Immich already had are not added to the new album, and photos in its trash stay there.
- **Slow by design.** Expect several seconds per photo.
- **Legacy albums only.** It reads Apple's `sharedstreams` protocol. Shared albums on a newer one may not be listed.

## Safeguards

**Writes are never repeated blindly.** Each one is recorded in the journal before it is sent. If the connection drops and the result is unknown, imports stop until you [review it](docs/troubleshooting.md#uncertain-writes). Only downloads and metadata reads are retried after a timeout, a few times.

**Every photo is checked.** The size must match the one Apple announced, and the JPEG must be complete from its first marker to its real end. A truncated photo is not uploaded. The only files deleted are the importer's own temporary copies.

**It backs off.** Before each transfer it checks free disk space, memory and load on its own machine, and free space in Immich. It can't see the load on a remote Immich server, or limit the jobs that uploads start there.

**Any Immich 4.x works.** Responses are still checked strictly, against the API of 4.0.1. If a later release changes one, the import stops instead of guessing. Other major versions are refused.

**Logs stay clean.** Secrets, signed URLs and server responses are never logged.

## Something broken?

`import` stops with a reason. Look it up in [Troubleshooting](docs/troubleshooting.md). The two most common:

- **The Apple session expired** (`http_401`, `requires_2fa`): run `login` again.
- **Apple times out inside Docker** but works on the host: set `APPLE_TCP_MSS=1200`. [Why this happens](docs/troubleshooting.md#timeouts-with-apple-mtumss).

## Community

- [Issues](https://github.com/EncryptEx/icloud-immich/issues) for bugs, questions and ideas. Pull requests are welcome; see [Development](docs/development.md).
- Found a vulnerability? Report it privately: [SECURITY.md](SECURITY.md).
- Never post cookies, session files, API keys, signed URLs or personal photos.

## License

[MIT](LICENSE)
