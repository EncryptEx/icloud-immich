# Security policy

## Reporting a vulnerability

Please don't open a public issue. [Report it privately](https://github.com/EncryptEx/icloud-immich/security/advisories/new) instead: on GitHub, **Security > Advisories > Report a vulnerability**.

Include what an attacker could do, how to reproduce it and the commit you tested. Use synthetic data. Never send Apple session files, cookies, API keys, signed URLs or personal photos, not even in a private report.

This is a volunteer project, so there is no guaranteed response time. You will be credited in the advisory unless you prefer not to be.

## Supported versions

Only the latest commit on `main` gets security fixes.

## Scope

The most sensitive parts are the Apple session in `data/apple`, the Immich API key, and anything that could delete or change photos that already exist. Problems in Apple's services, Immich or pyicloud should go to those projects, unless this tool makes them worse.

If your Apple session leaks, [revoke it](docs/setup.md#apple-session) right away. Do the same with a leaked API key, in Immich.
