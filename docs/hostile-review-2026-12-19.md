# Adversarial review — 2026-12-19

Six independent hostile reviews covered configuration/CLI/TOML, core indexing/catalog, incremental/daemon behavior, TrueNAS Apps packaging, security/licensing/public hygiene, and performance/tests.

Status legend: `[ ]` open, `[~]` deferred/low priority, `[x]` fixed and covered by tests.

Working branch: `fix/adversarial-review`.

## Step 1 — Catalog queries, path containment, safe file opening

- [x] Parent/child catalog queries must use `(root, parent)` indexes instead of scanning the whole root via `ORDER BY path`.
- [x] `delete_subtree()` must be case-sensitive and index-friendly (`Foo` must not delete `foo/...`).
- [x] Reject absolute/`..`/out-of-root paths read from the catalog before filesystem access or watching.
- [x] Do not follow symlinks for catalog/lock files (`O_NOFOLLOW`/`lstat` checks), reserve internal artifact names, and protect output-in-source mode.
- [x] Add regression tests for query plans, case-variant siblings, crafted catalog paths, and symlink outputs.

## Step 2 — Publication durability and recovery

- [x] Persist a pending-publish marker in the catalog so failed/crashed publication is retried instead of leaving stale outputs.
- [x] Make startup publish retryable and catch failures instead of killing the daemon.
- [x] Clean stale temporary output directories; `fsync` outputs/directory around replacement; ensure lock fd is `O_CLOEXEC`.
- [x] Verify `plocate-build` produced a non-empty database; handle disabled/renamed EFU without stale artifacts.
- [x] Publish generation/config fingerprint includes output-affecting settings, so toggling `efu_enabled`/names republishes.
- [x] Add failure-injection tests for failed DB/EFU replace, failed `plocate-build`, and restart after interrupted publish.

## Step 3 — Filenames, timestamps, and configuration validation

- [x] Handle non-UTF-8 filenames without aborting full or incremental indexing; add explicit encoding policy.
- [x] Reject/skip newline-containing names instead of letting them inject entries into `plocate.db`.
- [x] Make EFU timestamp conversion integer-based, bounded, and non-fatal.
- [x] Catch invalid UTF-8 TOML as `ConfigError`; reject empty/whitespace-only paths, config paths, names, and `plocate_build`.
- [x] Reject Windows-style absolute exclude paths/drive prefixes and normalize/validate prefixes.
- [x] Always auto-exclude EFU artifact when `OUTPUT_DIR == SOURCE_DIR` regardless of `efu_enabled`; prevent stale EFU after toggles.
- [x] Redact/sanitize any remaining private fixture names in public examples/tests (Step 6).

## Step 4 — Incremental daemon correctness and performance

- [x] Reconcile/startup must avoid double full tree walk and repeated path/config resolution; cache per-source config.
- [x] Track directory inode/device or replacement so recreated/replaced directories rescan new contents and refresh watches; `IN_MOVE_SELF` invalidates stale mappings.
- [x] Preserve catalog/outputs on transient source-root/stat/scandir failures; only clear on genuine deletion; failed scanned directories must be retried.
- [x] Do not treat transient per-entry stat failures as deletions.
- [x] Ignore excluded paths/events and metadata-only changes for dirty/publish decisions; add capped debounce deadline.
- [x] Catch per-iteration daemon errors, retry reconcile sooner after failure, close watchers in `finally`, handle `select` errors, and avoid stale watch fallback surprises.
- [x] Replace recursive full/incremental tree traversal with iterative stacks and cover deep trees in tests; very large flat directories still sort one directory at a time as a deliberate deterministic-order memory trade-off.
- [x] Precheck `fs.inotify.max_user_watches` and keep partial watches instead of dropping all watches for a source on watch-limit errors; unwatched directories rely on periodic reconciliation.

## Step 5 — TrueNAS Apps packaging

- [x] Provide a usable default/gated `efu_prefix` and validate inputs in the template (duration, exclude paths, relative prefix, source names, newlines).
- [x] Replace Jinja `tojson` TOML escaping with a Unicode-scalar-safe encoder (non-BMP/emoji).
- [x] Detect/forbid host-path output nested inside a source host path.
- [x] Harden healthcheck, guard legacy env vars in `additional_envs`, improve test values and metadata/icon placeholder handling.
- [x] Strengthen `scripts/check-truenas-app.sh` (official validator, full tree diff, dependency checks, injection-safe args, pinning/clean checkout).

## Step 6 — CI, supply chain, licensing, documentation, repo hygiene

- [x] Pin/limit GitHub Actions permissions and action versions; run tests on pull requests.
- [x] Copy `LICENSE` into the image, document `plocate`/third-party notices, add image provenance/digest/version checks.
- [x] Harden Dockerfile/examples (`--read-only`, non-root/user, cap-drop, no-new-privileges) and `.gitignore`/`.dockerignore`.
- [x] Replace personal names/usernames/hostnames in public examples and tests with generic fixtures; fix author spelling consistency.
- [x] Correct README claims (per-file atomicity, limitations) and document icon provenance/CDN placeholder.
- [x] Run full test suite and packaging check after each step; commit each step separately.
- [~] Rewrite git history to remove the historical personal email/name — requires an explicit decision and force-push; not done here.
- [ ] After merging this branch and publishing a new image tag, update `packaging/truenas-app/.../ix_values.yaml` digest (the draft currently pins the already-published 0.7.0 image, which predates these fixes).
