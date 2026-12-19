# nas-file-indexer

<img src="assets/icon.png" alt="nas-file-indexer icon" width="128">

[![Build and publish container](https://github.com/GentleFly/nas-file-indexer/actions/workflows/docker.yml/badge.svg)](https://github.com/GentleFly/nas-file-indexer/actions/workflows/docker.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

Lightweight filename indexer for mounted directory trees.

It walks one or more source directories and publishes two combined artifacts:

- **`plocate.db`** — a [plocate](https://github.com/steinar/plocate) database for Linux `locate`/`plocate`;
- **`files.efu`** — an [Everything File List](https://www.voidtools.com/support/everything/file_lists/) (EFU) for [Everything](https://www.voidtools.com/) on Windows.

No web interface, no content indexing, no database server. Only filenames, directory names, sizes and modification dates.

## Use cases

- Share one index built on a NAS/Home server with a Linux client using `locate`.
- Feed Windows Everything with a centrally-built EFU snapshot without letting every Windows client crawl an SMB share.
- Index any mounted directory: SMB, NFS, external disks, backup storage, etc.

## Quick start

Prebuilt images are published to GitHub Container Registry from the `main` branch and version tags:

```bash
docker pull ghcr.io/gentlefly/nas-file-indexer:latest
```

Build locally:

```bash
docker build -t nas-file-indexer .
```

One-shot run (the output directory must be writable by the selected user; `--user "$(id -u):$(id -g)"` matches the host directory owner):

```bash
docker run --rm \
  --read-only \
  --user "$(id -u):$(id -g)" \
  --cap-drop=ALL \
  --security-opt=no-new-privileges \
  -v /path/to/data:/data:ro \
  -v ./index:/index \
  -e SOURCE_DIR=/data \
  -e OUTPUT_DIR=/index \
  -e PLOCATE_PREFIX=/mnt/nas/data \
  -e EFU_PREFIX='\\server\share' \
  nas-file-indexer --once
```

Daemon mode (default interval `24h`):

```bash
docker run --rm \
  --read-only \
  --user "$(id -u):$(id -g)" \
  --cap-drop=ALL \
  --security-opt=no-new-privileges \
  -v /path/to/data:/data:ro \
  -v ./index:/index \
  -e PLOCATE_PREFIX=/mnt/nas/data \
  -e EFU_PREFIX='\\server\share' \
  nas-file-indexer --interval 6h
```

Incremental daemon (recommended for large trees):

```bash
docker run --rm \
  --read-only \
  --user "$(id -u):$(id -g)" \
  --cap-drop=ALL \
  --security-opt=no-new-privileges \
  -v /path/to/data:/data:ro \
  -v ./index:/index \
  -e PLOCATE_PREFIX=/mnt/nas/data \
  -e EFU_PREFIX='\\server\share' \
  -e INCREMENTAL=true \
  -e INTERVAL=24h \
  -e PUBLISH_DELAY=5s \
  nas-file-indexer
```

See [`compose.example.yml`](compose.example.yml) for a Compose example and [`config.example.toml`](config.example.toml) for a multi-source config file, for example mounted read-only at `/config/indexer.toml`:

```yaml
services:
  nas-file-indexer:
    image: ghcr.io/gentlefly/nas-file-indexer:latest
    read_only: true
    volumes:
      - ./indexer.toml:/config/indexer.toml:ro
      - /path/to/data:/data:ro
      - ./index:/index
    environment:
      CONFIG_FILE: /config/indexer.toml
```

Outputs:

```text
/index/plocate.db
/index/files.efu
/index/catalog.sqlite3   # only in incremental mode
```

## Configuration

Configuration is either a TOML file (`--config` / `CONFIG_FILE`, supports multiple sources) or the legacy single-source CLI flags/environment variables. A config file cannot be combined with legacy configuration flags/env vars; mixing them fails explicitly with exit code 2.

### TOML config and multiple sources

Use `--config FILE` or `CONFIG_FILE=FILE`. The file contains optional global settings and one or more `[[sources]]` tables. All source trees are published into the same `plocate.db` and `files.efu`, each using its own client-facing prefixes and filters:

```toml
output_dir = "/index"
efu_enabled = true
incremental = true
interval = "24h"
publish_delay = "5s"
catalog_name = "catalog.sqlite3"

[[sources]]
name = "users"
source = "/data/users"
plocate_prefix = "/mnt/nas/users"
efu_prefix = '\\server\users'
excludes = [".git", ".hg", ".svn"]
exclude_paths = ["@eaDir", "#recycle"]

[[sources]]
name = "media"
source = "/data/media"
plocate_prefix = "/mnt/nas/media"
efu_prefix = '\\server\media'
excludes = [".git"]
exclude_paths = []
```

Per-source keys:

| Key | Required | Description |
|---|---|---|
| `name` | no | Unique source name used in logs and as the catalog namespace; defaults to `source-1`, `source-2`, … |
| `source` | yes | Directory tree to index |
| `plocate_prefix` | no | Prefix written into `plocate.db` paths for this source; defaults to `source` |
| `efu_prefix` | no | Windows/UNC prefix written into EFU paths; defaults to `\\server\share` |
| `efu_relative` | no | Write this source's EFU paths relative to the EFU file location; default `false` |
| `efu_relative_prefix` | no | Relative Windows prefix such as `..` for this source; requires `efu_relative = true` |
| `excludes` | no | Array of basename `fnmatch` patterns; defaults to `[".git", ".hg", ".svn"]`; `[]` disables defaults |
| `exclude_paths` | no | Array of relative paths/subtrees under this source to skip; default `[]` |

Global keys: `output_dir` (default `/index`), `efu_enabled` (default `true`), `plocate_name` (default `plocate.db`), `efu_name` (default `files.efu`), `plocate_build` (default `plocate-build`), `catalog_name` (default `catalog.sqlite3`), `incremental` (default `false`), `interval` (default `"24h"`), `publish_delay` (default `"5s"`). Unknown keys are rejected. Relative filesystem paths are interpreted relative to the process working directory.

For ad hoc multi-root runs without a TOML file, repeat `--root KEY=VALUE,...` (using `;` inside `excludes`/`exclude_paths`):

```bash
nas-file-indexer \
  --output /index \
  --root 'name=users,source=/data/users,plocate_prefix=/mnt/nas/users,efu_prefix=\\server\users' \
  --root 'name=media,source=/data/media,plocate_prefix=/mnt/nas/media,efu_prefix=\\server\media,exclude_paths=cache;tmp' \
  --once
```

### Legacy single-source CLI/env

Everything can be configured with CLI flags or environment variables; CLI flags take precedence.

| CLI flag | Environment | Default | Description |
|---|---|---|---|
| `--config` | `CONFIG_FILE` | — | TOML config file (multi-source); mutually exclusive with legacy configuration options |
| `--root` | — | — | Repeatable ad hoc source `KEY=VALUE,...`; mutually exclusive with legacy per-source flags/env |
| `--source` | `SOURCE_DIR` | `/data` | Directory tree to index (single-source mode) |
| `--output` | `OUTPUT_DIR` | `/index` | Directory for the generated indexes |
| `--plocate-prefix` | `PLOCATE_PREFIX` | value of `--source` | Prefix written into `plocate.db` paths |
| `--efu` / `--no-efu` | `EFU_ENABLED` | `true` | Enable/disable EFU output |
| `--efu-prefix` | `EFU_PREFIX` | `\\server\share` | Windows/UNC prefix written into EFU paths |
| `--efu-relative` / `--no-efu-relative` | `EFU_RELATIVE` | `false` | Write EFU paths relative to the EFU file location; ignores `EFU_PREFIX` |
| `--efu-relative-prefix` | `EFU_RELATIVE_PREFIX` | empty | Optional relative prefix from EFU location to shared root, e.g. `..` when EFU is in a subdirectory |
| `--exclude` | `EXCLUDES` | `.git,.hg,.svn` | Comma-separated fnmatch patterns matched against basenames |
| `--exclude-path` | `EXCLUDE_PATHS` | empty | Comma-separated relative paths/subtrees under `SOURCE_DIR` to skip |
| `--once` | — | off | Run one index pass and exit |
| `--incremental` | `INCREMENTAL` | `false` | Use SQLite catalog + inotify + directory-mtime reconciliation |
| `--catalog-name` | `CATALOG_NAME` | `catalog.sqlite3` | SQLite catalog file name in `OUTPUT_DIR` |
| `--publish-delay` | `PUBLISH_DELAY` | `5s` | Debounce delay before publishing after inotify changes |
| `--interval` | `INTERVAL` | `24h` | Delay between passes/reconciliations (`s`, `m`, `h`, `d`) |
| `--plocate-name` | `PLOCATE_NAME` | `plocate.db` | Output file name for plocate DB |
| `--efu-name` | `EFU_NAME` | `files.efu` | Output file name for EFU |
| `--plocate-build` | `PLOCATE_BUILD` | `plocate-build` | Path to `plocate-build` executable |
| `--log-level` | `LOG_LEVEL` | `INFO` | Log level |

## Incremental mode

Without `--incremental`, every run performs a complete directory walk. With incremental mode enabled, the indexer keeps a SQLite catalog in `OUTPUT_DIR/catalog.sqlite3`:

1. The first run performs a full scan and stores paths and directory `mtime`/`ctime` in SQLite.
2. In daemon mode, an `inotify` watcher tracks directory namespace events (`IN_CREATE`, `IN_DELETE`, `IN_MOVED_FROM`, `IN_MOVED_TO`) and updates the catalog without rescanning unchanged files. Changes are published after `PUBLISH_DELAY`.
3. Every `INTERVAL`, directory `mtime`/`ctime` values are reconciled; only changed directories are scanned. This catches changes missed while the watcher was down, `IN_Q_OVERFLOW`, or watch setup failures.
4. `--incremental --once` performs the catalog update/reconciliation pass and exits without starting the watcher — useful for cron/systemd timers.
5. If `inotify` is unavailable or the watch limit is reached, the daemon keeps any watches already installed and uses partial watches; directories without a watch are picked up by periodic reconciliation. A warning is logged when the catalog directory count exceeds `fs.inotify.max_user_watches`.

In incremental mode, `files.efu` contains **only the `Filename` column**. Size and modification time are intentionally omitted because content-only changes do not alter a parent directory's `mtime`; keeping metadata would make it stale. Full-scan mode keeps `Filename,Size,Date Modified`.

### inotify limits

`inotify` uses one watch per directory. If the tree contains many directories, raise the Linux limit on the host:

```bash
sysctl fs.inotify.max_user_watches
# e.g. host sysctl: fs.inotify.max_user_watches = 204800
```

Each watch costs roughly 1 KB of kernel memory. The container cannot raise this limit itself. At startup the daemon compares the catalog directory count with `fs.inotify.max_user_watches` and logs a warning before installing watches when the limit is too low. If the limit is hit anyway, it keeps the already installed watches (partial-watch mode) and relies on periodic directory reconciliation for the remaining directories; raise the sysctl and restart for full live updates.

Changing `SOURCE_DIR`, `EXCLUDES`, `EXCLUDE_PATHS`, source entries, or per-source prefixes automatically triggers a full catalog rebuild on the next incremental run. Delete `catalog.sqlite3` to force a rebuild manually. One catalog database stores all configured sources under separate namespaces.

### Path prefixes

`PLOCATE_PREFIX` tells the indexer how the same tree is mounted on Linux clients:

```text
container source: /data/docs/report.pdf
PLOCATE_PREFIX:   /mnt/nas/data
plocate.db path:  /mnt/nas/data/docs/report.pdf
```

`EFU_PREFIX` tells the indexer how Windows clients access the same tree:

```text
container source:    /data/docs/report.pdf
EFU_PREFIX:          \\server\share
EFU path:            \\server\share\docs\report.pdf
```

A mapped drive prefix such as `U:` also works.

### Excluding paths

`EXCLUDES` matches basenames (`.git`, `*.tmp`). `EXCLUDE_PATHS` excludes specific paths relative to `SOURCE_DIR`, including whole subtrees:

```bash
nas-file-indexer --exclude-path alice/cache --exclude-path alice/tmp --once
```

or:

```yaml
environment:
  EXCLUDE_PATHS: alice/cache,alice/tmp
```

Rules:

- paths are relative to `SOURCE_DIR`; absolute paths and `.`/`..` components are rejected;
- excluding a directory excludes everything below it;
- `OUTPUT_DIR` may be inside `SOURCE_DIR` only when its relative path is excluded, for example:

```yaml
environment:
  SOURCE_DIR: /data
  OUTPUT_DIR: /data/index
  EXCLUDE_PATHS: index
```

- `OUTPUT_DIR` may also equal `SOURCE_DIR` (output files directly in the shared tree root, e.g. `/data/plocate.db` and `/data/files.efu`). In that case the indexer automatically excludes its own artifacts (`PLOCATE_NAME`, `EFU_NAME`, `CATALOG_NAME` and SQLite journal files, `.nas-file-indexer.lock`, `.nas-file-indexer-*`) from scanning and does not republish merely because those output files changed. `SOURCE_DIR` must be writable in this mode.

Example with outputs directly in the shared tree:

```yaml
environment:
  SOURCE_DIR: /data
  OUTPUT_DIR: /data
  PLOCATE_PREFIX: /mnt/nas/users
  EFU_RELATIVE: "true"
  INCREMENTAL: "true"
```

### Relative EFU paths

With `EFU_RELATIVE=true` (or `--efu-relative`), EFU entries are written relative to the EFU file location:

```text
EFU file:     /mnt/nas/data/files.efu
EFU entry:    alice\docs\report.pdf
```

Everything resolves such entries relative to where the EFU file is opened. Place `files.efu` in the root of the shared tree (for example on a mapped drive `U:\files.efu` or `\\server\share\files.efu`). If the EFU file is copied elsewhere, relative paths resolve to that copy's location and will not point at the original files. `EFU_PREFIX` is ignored in this mode. This option does not affect plocate paths.

If `files.efu` lives in a subdirectory of the shared tree (for example `.nas-index/files.efu`), set `EFU_RELATIVE_PREFIX=..` to prefix entries with `..`:

```yaml
environment:
  EFU_RELATIVE: "true"
  EFU_RELATIVE_PREFIX: ".."
```

Entries become `..\alice\docs\report.pdf`, which EFU resolves relative to the EFU location back to the shared root. The prefix must be a relative Windows path; absolute/UNC prefixes are rejected. `EFU_RELATIVE_PREFIX` is only valid with `EFU_RELATIVE=true`.

## Using the outputs

### Linux: `locate`

Copy the generated `plocate.db` to a local location, then query it:

```bash
plocate -d /var/lib/plocate/nas.db report
```

Search both the local and NAS indexes:

```bash
plocate -d /var/lib/plocate/plocate.db -d /var/lib/plocate/nas.db report
```

The index contains full paths that match the mount point on the Linux client. New files appear after the next index run.

### Windows: Everything 1.5+

1. Copy `files.efu` to a local path or make it available through a read-only SMB share.
2. In Everything: **Tools → Options → File Lists → Add…**, select `files.efu`.
3. Leave **Monitor changes** enabled if the file is replaced atomically.

In full-scan mode Everything can search the EFU by filename, size and modified date. In incremental mode the EFU contains filenames only. Opening a result uses the path stored in the EFU (`\\server\share\...` or a drive path), so the Windows client still needs normal SMB access to the files.

EFU is a snapshot, not a live change stream. If real-time updates are required, let Everything index the SMB share directly via **Tools → Options → Folders → Add**.

## Design

- Full-scan mode walks the source tree(s) with `os.scandir`; incremental mode reconciles a SQLite catalog and watches directories with `inotify` per source.
- Multiple sources share one combined `plocate.db`, `files.efu`, and catalog while keeping per-source path prefixes and filters.
- Symlinks are not followed.
- Files and directories whose names are not valid UTF-8, or contain newlines/NUL bytes, are skipped with a warning instead of aborting publication.
- Output files are written to a temporary directory inside `OUTPUT_DIR` and individually replaced with `os.replace` (the pair is not switched as one transaction); a persisted pending-publish marker ensures a failed or interrupted publication is retried on the next pass, and stale temporary directories are cleaned on startup.
- A `.nas-file-indexer.lock` file prevents overlapping runs.
- `OUTPUT_DIR` must not be inside a source root unless its relative path is excluded; matching source roots are allowed with automatic artifact exclusion.
- The scanner uses UTF-8 paths and CSV escaping for EFU; filenames outside UTF-8 are skipped to keep one portable index.
- The container image runs as UID/GID `568:568`; mount the output directory writable by that user or override with `--user`.
- The `inotify` watcher subscribes only to namespace events; it ignores file content changes and attributes to avoid noise from media reads/writes.
- No runtime Python dependencies beyond the standard library; `plocate-build` must be installed for database creation. TOML parsing uses `tomllib`, so Python 3.11+ is required.
- Third-party components bundled from Debian (`plocate`, Python) retain their own licenses; see [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md).

## Development

```bash
python3 -m pytest
```

Some tests require `plocate-build` and `plocate` to be installed; those tests are skipped automatically if the binaries are missing.

Build the image locally:

```bash
docker build -t nas-file-indexer .
```

A draft TrueNAS Apps catalog package (`community` train) is available in [`packaging/truenas-app/`](packaging/truenas-app/). Check it locally with `scripts/check-truenas-app.sh` (add `--full` for Docker Compose tests).

## Limitations

- Filename metadata only; file contents are not indexed.
- EFU is a point-in-time snapshot.
- In incremental mode, EFU contains filenames only and file content changes without rename are not tracked.
- `inotify` uses one kernel watch per directory; large trees may require raising `fs.inotify.max_user_watches` on the host.
- Watches do not survive a process restart; the startup reconciliation pass and periodic `mtime` checks cover missed changes.
- Filenames containing newlines, NUL bytes or invalid UTF-8 are skipped with a warning because the plaintext `plocate-build` list is line-oriented and the shared index must remain portable.
- EFU timestamps outside the supported calendar range are emitted as an empty optional field rather than aborting publication.
- The project targets Linux/Docker; it is not a native Windows service.

## License

MIT — see [LICENSE](LICENSE) and [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md) for bundled Debian components.
