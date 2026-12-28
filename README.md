# icloud-immich

Copy the photos of your private **iCloud Shared Albums** into
[Immich](https://immich.app), one at a time, without ever deleting anything.

- **Off by default.** A background service that does nothing until you set
  `ENABLED=true`, plus manual `dry-run` and `import` commands.
- **Never deletes.** The Immich client has no delete, replace or edit
  operation. Nothing is changed in iCloud either.
- **Skips duplicates.** Photos that Immich already has are left untouched.
- **Resumable.** A local SQLite journal remembers every photo, so a new run
  continues where the last one ended.
- **Gentle.** One transfer at a time, capped bandwidth, and hard container
  limits of 256 MiB of RAM and half a CPU.

> [!IMPORTANT]
> This is an unofficial project, not affiliated with Apple or Immich. It uses
> the private web protocol behind icloud.com through
> [pyicloud](https://github.com/timlaing/pyicloud). Apple can change it at any
> time. Read [Limitations](#limitations) first, and keep a separate backup of
> your photos.

## Requirements

- Linux with Docker and Docker Compose v2.
- Immich **4.0.1** ([other versions](#immich-versions)).
- An Apple account that owns, or has already joined, the shared albums.

## Installation

```bash
git clone https://github.com/EncryptEx/icloud-immich.git
cd icloud-immich
cp .env.example .env && chmod 600 .env
mkdir -m 700 data
docker compose build
```

If your user id is not 1000, set `PUID` and `PGID` in `.env` (see `id -u` and
`id -g`). The `data` directory must belong to that user and have mode 0700.

### 1. Create an Immich API key

In Immich, go to **Account settings > API keys** and create a key with only
these permissions:

```text
asset.upload
album.create
albumAsset.create
server.storage
```

Put it in `.env` as `IMMICH_API_KEY`, or in a file:

```bash
(umask 077; read -rs KEY; printf %s "$KEY" > data/immich.key)
# then in .env: IMMICH_API_KEY_FILE=/data/immich.key
```

Set `IMMICH_URL` too. Inside the container, `localhost` is the container
itself, not your server. To reach an Immich container directly, create
`compose.override.yaml` with the name of its network:

```yaml
services:
  importer:
    networks: [default, immich]
networks:
  immich:
    external: true
    name: immich_default
```

and use `IMMICH_URL=http://immich-server:2283` with
`IMMICH_ALLOW_INSECURE_HTTP=true`. Plain HTTP sends the API key and your photos
unencrypted, so use it only on a network you trust.

### 2. Sign in to Apple

```bash
docker compose run --rm importer login
```

It asks for your account, password and six-digit verification code with hidden
input. The password is not stored. The resulting **session** is saved in
`data/apple`. See [Apple sign-in and 2FA](#apple-sign-in-and-2fa).

### 3. Choose the albums

```bash
docker compose run --rm importer albums
```

Copy the names, or ids, of albums with `"readable": true` to `ICLOUD_ALBUMS` in
`.env`.

### 4. Try it

```bash
docker compose run --rm importer dry-run            # changes nothing in Immich
docker compose run --rm importer import --limit 1   # a single photo
docker compose run --rm importer import             # everything that is left
```

`dry-run` counts photos from Apple's metadata. It downloads nothing, so it
cannot tell yet which ones Immich already has.

## Turning it on and off

To import new photos periodically, set `ENABLED=true` in `.env`, then:

```bash
docker compose up -d        # apply the current value of ENABLED
docker compose logs -f
```

To turn it off, set `ENABLED=false` and run `docker compose up -d` again, or
remove the service with `docker compose down`. The journal is kept in both
cases. `ENABLED` does not affect manual commands.

Stopping is safe: the photo in progress is finished first. Work that Immich has
already accepted, such as thumbnails or machine learning, continues there.

## Commands

| Command | What it does | Contacts |
| --- | --- | --- |
| `login` | Interactive Apple sign-in; saves the session | Apple |
| `session` | Checks the saved session, without signing in | Apple |
| `albums` | Lists shared albums | Apple |
| `dry-run` | Counts what an import would process | Apple, Immich (read) |
| `import [--limit N]` | Runs one import | Apple, Immich (**write**) |
| `status` | Shows the local journal | Nobody |
| `resolve [--new-album]` | Lets the next import re-check uncertain writes | Nobody |
| `serve` | The service: periodic imports if `ENABLED=true` | Apple, Immich (**write**) |

Output is one JSON object per line. It includes album names, so check it before
sharing it.

## Configuration

Every setting is an environment variable, documented in
[`.env.example`](.env.example). The essential ones are `ENABLED`,
`ICLOUD_ALBUMS`, `IMMICH_URL` and `IMMICH_API_KEY`.

## Apple sign-in and 2FA

- **Treat `data/apple` like your password.** Apple does not offer a read-only
  token for shared albums, so the session can reach more of your account. This
  program only sends an allowlist of requests, but a copy of the files would
  not be bound by that.
- Supported: password plus a six-digit code, by SMS or from a trusted device
  when Apple offers the regular web flow.
- **Not supported:** security keys, the older two-step verification, and
  Apple's newer trusted-device bridge. `login` stops with an explanation. There
  is no setting to work around it, and you should not weaken your account's
  security for this tool.
- Imports only reuse the saved session. They never ask for a password or send a
  code. When the session expires they stop with a reason, and you run `login`
  again.
- To use another account, or if `login` left an unusable session, move the
  files out of `data/apple` first. It holds one session.
- To revoke access, remove the browser session or device from your Apple
  account settings, then delete the contents of `data/apple`.

## Limitations

- **Shared Albums only.** It reads the legacy `sharedstreams` protocol. It does
  not read your iCloud Photos library, regular albums or the iCloud Shared
  Photo Library. Shared albums on a newer protocol may not be listed.
- **Private albums only.** Albums with a public website and pending invitations
  are listed but not imported. The program never accepts invitations.
- **JPEG only: no videos.** Videos and other items without a JPEG version are
  counted as `without_usable_jpeg` and skipped. A video is not replaced by its
  thumbnail.
- **Shared quality, not originals.** Apple reduces photos in shared albums,
  typically to 2048 pixels on the long edge, and may remove metadata. Do not
  use this as a backup of your originals.
- **Duplicates are exact.** Immich compares file contents. The original you
  uploaded from your phone differs from the reduced shared copy, so both will
  appear.
- **One way, additions only.** Deletions, captions, comments, likes and album
  renames are not synchronised. A photo Immich already had is not added to the
  new album. A photo in your Immich trash is not restored.
- **No capture date, no import.** Photos without a date are recorded as
  `skipped_no_date`.
- **Plain JPEGs only.** Files with extra data after the image, such as some
  motion photos, are recorded as `skipped_unsupported`. Photos above
  `MAX_FILE_MIB` are left out, and tried again if you raise it.
- **Slow by design.** Expect several seconds per photo.

### Immich versions

Responses are checked strictly against Immich 4.0.1, and imports stop if the
server reports a different version, so an Immich upgrade pauses them until you
change `IMMICH_VERSION`. The API changed in version 4: older servers do not
work. If you set `IMMICH_VERSION` to another
release, an incompatible response still stops the run instead of being guessed
at, but nobody has reviewed that combination. Try `import --limit 1` first.

## Safeguards

- Before every write, the intent is saved to the journal. Writes are **never
  retried automatically**.
- If the outcome of a write is unknown, for example because the connection
  dropped, all further imports stop until you [review it](#uncertain-writes).
- Only downloads and metadata reads that time out are retried, a few times.
- Before each download and upload, it checks free disk space, memory and load
  on this machine and free space in Immich.
- Each photo is checked for size, JPEG structure and hash. Only the temporary
  copy made by the importer is deleted afterwards.
- Secrets, signed URLs and server responses are never logged.

The load and memory checks only see the machine running the importer, and its
container limits do not limit the jobs that uploads trigger in Immich.

### Uncertain writes

`uncertain_write_needs_review` means that Immich may or may not have applied one
request.

1. Run `docker compose run --rm importer status` to see which one, and look at
   Immich.
2. Run `docker compose run --rm importer resolve`.
3. Import again. A photo that did arrive is recognised by its checksum and just
   added to its album.

If the uncertain write was `associate` and you **deleted that album in Immich**,
use `resolve --new-album` in step 2. The next import creates a new album for
that photo and later ones; photos imported before are not added to it.

If the uncertain write was `create_album`, a second album may be created. You
can delete the empty one by hand.

## Troubleshooting

| Message contains | What to do |
| --- | --- |
| `exactly_one_private_apple_session_required` | Run `login`. If you already did, leave only one account's files in `data/apple` |
| `saved_apple_session_not_trusted`, `http_401`, `http_403`, `requires_2fa` | Session expired: run `login` |
| `requires_terms_review` | Accept Apple's terms at icloud.com or on a device |
| `timeout` | See [Timeouts](#timeouts-with-apple-mtumss) |
| `immich_version_is_...` | See [Immich versions](#immich-versions) |
| `directory_unavailable_or_unsafe`, `mode_0700` | `data` must exist, belong to `PUID` and have mode 0700 |
| `another_import_is_active` | Wait, or stop the service, before running a manual command |
| `album_changed_during_import` | Someone edited the album: run it again |
| `unexpected_file_in_stage_directory` | Move your file out of `data/stage` |

### Timeouts with Apple (MTU/MSS)

If `login` or `session` time out in Docker while icloud.com works on the host,
full-size packets may be getting lost on the way. This happens on some
container networks, VPNs and PPPoE lines. Set this in `.env`:

```bash
APPLE_TCP_MSS=1200
```

It makes TCP segments smaller on the connections to Apple only. TLS
verification stays on and your system's network settings are not changed. Leave
it empty if you do not need it. Run `session` to check the result.

## Development

The tests need no account, server or network. They use synthetic data only.

```bash
python3.12 -m venv .venv
.venv/bin/pip install --require-hashes --only-binary=:all: -r requirements.lock
.venv/bin/python -m unittest discover
```

To run without Docker, create a private data directory and use
`set -a; . ./.env; set +a; ICLOUD_IMMICH_DATA="$PWD/data" .venv/bin/python -m icloud_immich status`.

| File | Purpose |
| --- | --- |
| `icloud_immich/apple.py` | Bounded, read-only Shared Albums client |
| `icloud_immich/immich.py` | Strict Immich API client, without delete |
| `icloud_immich/importer.py` | Dry run and import |
| `icloud_immich/journal.py` | SQLite record of intents and results |
| `icloud_immich/safety.py` | Private files, JPEG checks, locks, host limits |
| `icloud_immich/config.py` | Environment variables |

Issues and pull requests are welcome. Never include cookies, session files, API
keys, signed URLs or personal photos in them.

## License

[MIT](LICENSE)
