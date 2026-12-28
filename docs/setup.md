# Setup

The [README](../README.md) has the short version. This page covers the rest.

## Files and permissions

If your user id is not 1000, set `PUID` and `PGID` in `.env` (see `id -u` and `id -g`). The `data` directory must belong to that user and have mode 0700.

## Immich API key

In Immich, open **Account settings > API keys** and create a key with only these permissions:

```text
asset.upload
album.create
albumAsset.create
server.storage
```

Put it in `.env` as `IMMICH_API_KEY`, or keep it in a file:

```bash
(umask 077; read -rs KEY; printf %s "$KEY" > data/immich.key)
# then in .env: IMMICH_API_KEY_FILE=/data/immich.key
```

Set one or the other, not both.

## Immich in another container

Inside the importer, `localhost` is the importer itself. To reach an Immich container directly, create `compose.override.yaml` with the name of its network:

```yaml
services:
  importer:
    networks: [default, immich]
networks:
  immich:
    external: true
    name: immich_default
```

Then set this in `.env`:

```bash
IMMICH_URL=http://immich-server:2283
IMMICH_ALLOW_INSECURE_HTTP=true
```

Plain HTTP sends the API key and your photos unencrypted. Use it only on a network you trust.

## Choosing albums

`albums` lists every shared album it can see. Copy the names or ids of those with `"readable": true` to `ICLOUD_ALBUMS`, separated by commas. If a name contains a comma, use a JSON list:

```bash
ICLOUD_ALBUMS='["Summer, 2024", "Family"]'
```

`dry-run` counts photos from Apple's metadata without downloading them, so it can't tell yet which ones Immich already has.

## Apple session

The importer only sends Apple an allowlist of requests, but a copy of the session files is not bound by that. Keep `data/apple` private.

- **Another account, or an unusable session:** move the files out of `data/apple` and run `login`. It holds one session.
- **Revoke access:** remove the browser session or device in your Apple account settings, then delete the contents of `data/apple`.
- **`login` stops at verification:** your account uses a method that is [not supported](../README.md#apple-sign-in). There is no setting to work around it.
