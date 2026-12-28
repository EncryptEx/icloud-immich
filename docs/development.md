# Development

The tests need no account, server or network, and use synthetic data only.

```bash
python3.12 -m venv .venv
.venv/bin/pip install --require-hashes --only-binary=:all: -r requirements.lock
.venv/bin/python -m unittest discover
```

To run without Docker, create a private `data` directory and load your `.env`:

```bash
set -a; . ./.env; set +a
ICLOUD_IMMICH_DATA="$PWD/data" .venv/bin/python -m icloud_immich status
```

| File | Purpose |
|---|---|
| `icloud_immich/apple.py` | Bounded, read-only Shared Albums client |
| `icloud_immich/immich.py` | Strict Immich API client, without delete |
| `icloud_immich/importer.py` | Dry run and import |
| `icloud_immich/journal.py` | SQLite record of intents and results |
| `icloud_immich/safety.py` | Private files, JPEG checks, locks, host limits |
| `icloud_immich/config.py` | Environment variables |

Never include cookies, session files, API keys, signed URLs or personal photos in issues, tests or commits. CI scans the history with gitleaks.
