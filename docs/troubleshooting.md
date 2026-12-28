# Troubleshooting

Commands stop with a reason instead of guessing. Find yours here.

| Message contains | What to do |
|---|---|
| `exactly_one_private_apple_session_required` | Run `login`. If you already did, leave only one account's files in `data/apple` |
| `saved_apple_session_not_trusted`, `http_401`, `http_403`, `requires_2fa` | The session expired: run `login` |
| `requires_terms_review` | Accept Apple's terms at icloud.com or on a device |
| `timeout` | See [Timeouts with Apple](#timeouts-with-apple-mtumss) |
| `immich_version_is_...` | The importer needs [Immich 4.x](#immich-versions) |
| `did not match the v4 contract` | See [Immich versions](#immich-versions) |
| `uncertain_write_needs_review` | See [Uncertain writes](#uncertain-writes) |
| `directory_unavailable_or_unsafe`, `mode_0700` | `data` must exist, belong to `PUID` and have mode 0700 |
| `another_import_is_active` | Wait, or stop the service, before running a manual command |
| `album_changed_during_import` | Someone edited the album: run it again |
| `unexpected_file_in_stage_directory` | Move your file out of `data/stage` |

## Uncertain writes

`uncertain_write_needs_review` means that Immich may or may not have applied one request. Nothing else is imported until you look.

1. Run `status` to see which write it was, and check Immich.
2. Run `resolve`.
3. Import again. A photo that did arrive is recognised by its checksum and only added to its album.

Two cases need more care:

- **`associate`, and you deleted that album in Immich.** Use `resolve --new-album` in step 2. The next import creates a new album for that photo and later ones. Photos imported before are not added to it.
- **`create_album`.** You may end up with a second album. Delete the empty one by hand.

## Timeouts with Apple (MTU/MSS)

If `login` or `session` time out in Docker while icloud.com works on the host, full-size packets may be getting lost on the way. It happens on some container networks, VPNs and PPPoE lines. Set this in `.env`:

```bash
APPLE_TCP_MSS=1200
```

This makes TCP segments smaller, only on the connections to Apple. TLS verification stays on and your system's network settings don't change. Run `session` to check the result, and leave the setting empty if you don't need it.

## Immich versions

Any stable 4.x release is accepted. Prereleases and other major versions are refused before anything is read from Apple.

The API was reviewed at 4.0.1, and every response is checked against it. If a later 4.x changes one, the import stops. When that happens during a write, the write is left as [uncertain](#uncertain-writes). After an Immich upgrade, try `import --limit 1` first.

`IMMICH_VERSION` from earlier releases of this tool is no longer used. You can remove it from `.env`.

## Skipped photos

`status` counts photos by result.

| Result | Meaning |
|---|---|
| `complete` | Uploaded and added to its album |
| `existing_duplicate` | Immich already had the same file; left alone |
| `skipped_trashed` | The same file is in your Immich trash; not restored |
| `skipped_no_date` | Apple gave no date for it |
| `skipped_too_large` | Larger than `MAX_FILE_MIB`; tried again if you raise it |
| `skipped_unsupported` | Not a complete JPEG, an unusual kind of JPEG, or rejected by Immich |

Items without a JPEG version, such as videos, are counted as `without_usable_jpeg` in the import output. A video is never replaced by its thumbnail.

Earlier releases also skipped complete JPEGs with extra data after the image, such as iPhone HDR photos. The first import after updating looks at everything marked `skipped_unsupported` once more.
