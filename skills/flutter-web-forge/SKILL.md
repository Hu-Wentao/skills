---
name: flutter-web-forge
description: Build, version, and release a Flutter Web (JS or WASM) app to S3-compatible storage or a self-hosted static site, with immutable releases, cache rules, marker verification, and rollback.
---

# Flutter Web Forge

Successor of `release-flutter-web-s3` (renamed 2026-10-08). Helper scripts are bundled under `scripts/`.

Related skill: `flutter-web-icon-swap` (replace the default Flutter icons before a first public release).

## Scope

Use from the root of a Flutter app repository that ships its Web build. Two delivery targets are covered:

- **S3-compatible object storage** (AWS S3, Cloudflare R2, MinIO, Tigris, B2, Spaces) through `scripts/release_web_s3.py`.
- **Self-hosted static site on a shared server**, installed through a host-governance owner (the project never writes the web server config or shared directories). Reference implementation: `FrelyHQ/frely-app` `tool/release_web.mjs`.

Defaults:

- Version source: `pubspec.yaml` (`MAJOR.MINOR.PATCH+BUILD`)
- Build output: `build/web`
- Tag pattern (S3 flow): `web-v<pubspec version>`, kept apart from desktop/mobile tags
- Tooling: `fvm` when the project pins Flutter (e.g. `fvm flutter ...`), `uv` for Python helpers
- `--pwa-strategy=none` (no service worker, so no stale SW cache to clean up later)

Do not print secret values (`deploy/s3.env`, CI secrets). Call out any compatibility switch before using it: `BUILD_WASM`, `FINGERPRINT_WEB_BUILD`, `S3_ADDRESSING_STYLE`, `AWS_REQUEST_CHECKSUM_CALCULATION`, `AWS_RESPONSE_CHECKSUM_VALIDATION`, `ALLOW_DIRTY`.

## Choose the build mode first

| Mode | Build | Cache busting |
| --- | --- | --- |
| JS (default) | `flutter build web --release` | Fingerprinting allowed (`FINGERPRINT_WEB_BUILD=1`) |
| WASM | `flutter build web --wasm --release` | **No fingerprinting.** Immutable release directory + no-cache serving |

### WASM: never fingerprint

`main.dart.wasm` loads `assets/FontManifest.json` by its fixed name. The fingerprint pass renames it, so a fingerprinted WASM build answers 404 for that file and the app fails to start. Reproduced in headless Chromium on Flutter 3.41.6 (frely-app, 2026-10). With `BUILD_WASM=1`, always set `FINGERPRINT_WEB_BUILD=0` and rely on immutable release directories (below).

Recommended WASM build:

```bash
fvm flutter pub get
fvm flutter build web --wasm --release --no-pub --base-href / --pwa-strategy=none
test -f build/web/main.dart.wasm   # fail the release if missing
```

`--no-pub` is only safe after an explicit `pub get`.

## Release identity

Build only from committed source:

1. Require a clean worktree (`git status --porcelain --untracked-files=all` empty) and `HEAD == --sha` (full 40-hex SHA).
2. Release id = `<prefix>-v<version with + replaced by _>-<sha first 12>`, e.g. `app-web-v0.2.0_5-45d69e5910ba`. A new commit gives a new id without bumping the version; the same version + SHA twice is a collision (bump the version or reuse the existing manifest).
3. Copy `build/web` into a staging dir, then:
   - insert `<meta name="<app>-release-id" content="<id>">` right after `<head>` in `index.html`;
   - compute a SHA-256 digest over every file (relative path + per-file hash), excluding the marker;
   - write a marker JSON at a fixed path (e.g. `/_<app>/web-release.json`) with `release_id`, `version`, `source_sha`, `artifact_digest`, `target` origin;
   - write a `manifest.json` next to the site and rename staging to the final release dir atomically.
4. Reject symlinks and oversized artifacts while walking files.

## Serving and cache rules

- **Immutable release directories**: each release id gets its own directory; the live site is a `current` pointer switched atomically; keep the previous release for rollback.
- **Unhashed names must not get long cache.** For WASM (no fingerprint), serve with `Cache-Control: no-cache` (revalidate). frely-app's Caddy block serves the whole site that way.
- **Fingerprinted JS builds**: entrypoints (`index.html`, `flutter.js`, `flutter_service_worker.js`, `assets/AssetManifest.bin`, `assets/NOTICES`) get `no-cache, no-store, must-revalidate`; hashed files get `public,max-age=31536000,immutable`.
- **SPA fallback** so deep links (e.g. `/oauth/callback?code=...`) load the app:

  ```caddy
  handle {
  	root * /var/lib/<owner>/<app>-web/current
  	header Cache-Control "no-cache"
  	try_files {path} /index.html
  	file_server
  }
  ```

  Keep any API / websocket routes the domain still needs (`reverse_proxy` handles) **before** this catch-all. GitHub Pages cannot rewrite: copying `index.html` to `404.html` works but the status code is 404.

## Target A: S3-compatible storage

Use `scripts/release_web_s3.py` as the only entry point.

Parameters: `--project-root`, `--pubspec`, `--tag-match` (default `web-v*`), `--tag-prefix` (default `web-v`), `--version`, `--bump {major|minor|patch}`, `--dry-run`, `--skip-tests`, `--no-tag`, `--no-push`, `--yes`/`-y`, `--promote <release-id>`.

Flow: preflight (git state, Flutter Web structure, `fvm`/`flutter`/`dart`, `deploy/s3.env`, S3 connectivity) -> version (commits since last tag, SemVer suggestion, write `pubspec.yaml`) -> validate (`pub get`, `build_runner`/`slang` if present, tests, upload dry-run) -> publish (build, `version.json`, optional fingerprint, upload immutable release, refresh live, tag) -> promote (copy an existing release to live without rebuilding).

`deploy/s3.env` (git-ignored; commit only `deploy/s3.env.example`):

```dotenv
S3_ENDPOINT_URL=https://s3.example.com
S3_BUCKET=my-bucket
S3_REGION=auto
S3_LIVE_PREFIX=web
S3_RELEASE_PREFIX=web/releases
BASE_HREF=/
PWA_STRATEGY=none
# AWS_PROFILE=my-profile
# BUILD_WASM=1            # then FINGERPRINT_WEB_BUILD=0
```

Optional: `BUILD_WEB_DIR`, `FLUTTER_CMD`, `DART_CMD`, `PRE_BUILD_CMD`, `BUILD_RUNNER_CMD`, `SLANG_CMD`, `TEST_CMD`, `RELEASE_CACHE_CONTROL`, `LIVE_CACHE_CONTROL`, `LIVE_STATIC_CACHE_CONTROL`, `LIVE_HASHED_CACHE_CONTROL`. AWS CLI setup: `references/awscli-setup.md`.

Known issue: when `S3_RELEASE_PREFIX` is under `S3_LIVE_PREFIX`, a naive live sync deletes old releases. The script excludes `releases/**` from live sync and warns on nested prefixes.

## Target B: self-hosted static site via host governance

When one server hosts several services, only the host-governance owner edits the web server (Caddy) and shared directories. The app repository only hands over an artifact path and digest.

1. Host governance exposes `<app>-web-assets-{inspect,plan,apply,verify,rollback}` (copy an existing static-assets controller, change constants) and a static site block like the one above.
2. Release script stages: `build` -> `plan` (returns `current_digest`: `none`, `legacy`, or a digest; must have no blockers) -> `apply --expected-current-digest <from plan> --transaction-id <unique>` (authorized) -> host `verify` -> public verify.
3. `rollback` needs `--release-digest <old>`, `--expected-current-digest <live>`, `--transaction-id`.
4. First go-live order: assets `apply` **before** switching the ingress to the static block, otherwise the domain serves 404.
5. If the governed ingress controller reports a route collision because the live config was hand-edited, adopt the live block into the controller's expected config first; the apply should then change only your site.

## Verification

Before release (local):

- Serve `build/web` with the same SPA fallback and open it in headless Chromium; fail on any 4xx/5xx in the network log or console errors (this is how the FontManifest 404 was caught). Check `main.dart.wasm` was fetched for WASM builds.
- Fingerprinted JS builds only: run `scripts/fingerprint_web_build.py build/web --manifest-out build/web_fingerprint_manifest.json` and `scripts/verify_fingerprint_web_build.py build/web --manifest build/web_fingerprint_manifest.json` after every Flutter upgrade.

After release (public):

- `GET <origin>/<marker path>` with `Cache-Control: no-cache`; every marker field must equal the manifest.
- `GET <origin>/` must contain `content="<release id>"`.
- A deep link (e.g. `/oauth/callback`) and `main.dart.wasm` return 200; routes that must still proxy (API, websocket) still answer from the backend.
- Anything stale -> report the mismatching fields; do not re-apply blindly.

## Running the release on a developer Mac through a sandboxed device agent

Observed with FrelyMCP on wyatt's Mac:

- Releases run on the Mac, not in the cloud container or CI: the build needs the pinned `fvm` SDK and host-governance runner, and cloud git cannot push tags.
- `git pull --ff-only origin main` first; the script refuses a dirty or diverged tree.
- The device sandbox blocks writes Flutter and uv need (`~/fvm/versions/<version>` cache, uv cache) and ssh. Request each path grant with the exact command; the user approves it with a passkey on the returned link. Grants expire, so request them right before use.
- The sandbox may fail to resolve Tailscale MagicDNS hosts (`Could not resolve hostname ...ts.net`), so every ssh-based host operation fails with a generic `remote_operation_failed`. Confirm by having the user run the same `inspect` in their own terminal; then the user either runs plan/deploy themselves or turns the sandbox off for the session (their choice, never suggest it as the default).
- Every production `apply`/`deploy` needs the user's explicit yes for that release; approval of other work is not deploy approval. Building is fine without it.

## Flutter output drift

Scripts depend on current Flutter Web output: `index.html`, `flutter_bootstrap.js`, `main.dart.js`, `main.dart.mjs`, `main.dart.wasm`, `manifest.json`, `assets/AssetManifest.bin.json`, `assets/FontManifest.json`, `canvaskit/`. Re-verify after any Flutter upgrade. Keep project-specific cleanup (old service workers, legacy caches) in the app repo, not in this skill.

## Resources

- `scripts/release_web_s3.py`: S3 release entry (version, validate, upload, publish, promote)
- `scripts/fingerprint_web_build.py`, `scripts/verify_fingerprint_web_build.py`: JS-build fingerprinting and its check (not for WASM)
- `scripts/prepare_web_release.py`: version/tag/notes helper
- `references/awscli-setup.md`: AWS CLI named-profile setup
- Reference self-hosted implementation: `FrelyHQ/frely-app` `tool/release_web.mjs` + `test/release_web_test.mjs`
