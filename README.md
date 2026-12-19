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

Configuration is a TOML file. Start from [`config.example.toml`](config.example.toml), mount it read-only into the container, and pass its path with `CONFIG_FILE` (or `--config`):

```bash
docker run --rm \
  --read-only \
  --user "$(id -u):$(id -g)" \
  --cap-drop=ALL \
  --security-opt=no-new-privileges \
  -v ./indexer.toml:/config/indexer.toml:ro \
  -v /path/to/data:/data:ro \
  -v ./index:/index \
  -e CONFIG_FILE=/config/indexer.toml \
  nas-file-indexer --once
```

Daemon mode (default interval `24h`):

```bash
docker run --rm \
  --read-only \
  --user "$(id -u):$(id -g)" \
  --cap-drop=ALL \
  --security-opt=no-new-privileges \
  -v ./indexer.toml:/config/indexer.toml:ro \
  -v /path/to/data:/data:ro \
  -v ./index:/index \
  -e CONFIG_FILE=/config/indexer.toml \
  nas-file-indexer
```

Incremental daemon (recommended for large trees) uses the same TOML file with `incremental = true` and `output_dir = "/index"`.

See [`compose.example.yml`](compose.example.yml) for a Compose example and [`config.example.toml`](config.example.toml) for a multi-source configuration. The container image runs as UID/GID `568:568`; the output directory must be writable by that user or override it with `--user`.

Outputs:

```text
/index/plocate.db
/index/files.efu
/index/catalog.sqlite3   # only in incremental mode
```

## Configuration

Configuration is TOML-only. Use `--config FILE` or set `CONFIG_FILE=FILE`. A configuration file must contain at least one `[[sources]]` table. If neither `--config` nor `CONFIG_FILE` is provided, the process exits with code 2.

### TOML config and multiple sources

The file contains optional global settings and one or more `[[sources]]` tables. All source trees are published into the same `plocate.db` and `files.efu`, each using its own client-facing prefixes and filters:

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

Global keys:

| Key | Default | Description |
|---|---|---|
| `output_dir` | `/index` | Directory for the generated indexes and catalog |
| `efu_enabled` | `true` | Enable/disable EFU output |
| `incremental` | `false` | Use SQLite catalog + inotify + directory-mtime reconciliation |
| `interval` | `"24h"` | Delay between passes/reconciliations (`s`, `m`, `h`, `d`) |
| `publish_delay` | `"5s"` | Debounce delay before publishing after inotify changes |
| `plocate_name` | `"plocate.db"` | Output file name for plocate DB |
| `efu_name` | `"files.efu"` | Output file name for EFU |
| `catalog_name` | `"catalog.sqlite3"` | SQLite catalog file name for incremental mode |
| `plocate_build` | `"plocate-build"` | Path to `plocate-build` executable |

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

Unknown keys are rejected. Relative filesystem paths are interpreted relative to the process working directory.

### CLI options

| Option | Environment | Description |
|---|---|---|
| `--config FILE` | `CONFIG_FILE` | TOML configuration file (required) |
| `--once` | — | Run one index/reconciliation pass and exit |
| `--log-level LEVEL` | `LOG_LEVEL` | Logging level (default `INFO`) |
| `--version` | — | Print version and exit |

### Upgrading to 1.0.0

Version 1.0.0 removes the legacy single-source CLI flags and environment variables (`--source`, `--output`, `--plocate-prefix`, `--efu-prefix`, `--efu-relative`, `--exclude`, `--incremental`, `--interval`, `SOURCE_DIR`, `OUTPUT_DIR`, `PLOCATE_PREFIX`, `EFU_PREFIX`, etc.) and the ad hoc `--root` option. Convert those settings into a TOML file and pass it with `--config` or `CONFIG_FILE`.

## Incremental mode

Incremental mode is enabled with `incremental = true` in the TOML config. The indexer keeps a SQLite catalog in `output_dir/catalog.sqlite3`:

1. The first run performs a full scan and stores paths and directory `mtime`/`ctime` in SQLite.
2. In daemon mode, an `inotify` watcher tracks directory namespace events (`IN_CREATE`, `IN_DELETE`, `IN_MOVED_FROM`, `IN_MOVED_TO`) and updates the catalog without rescanning unchanged files. Changes are published after `publish_delay`.
3. Every `interval`, directory `mtime`/`ctime` values are reconciled; only changed directories are scanned. This catches changes missed while the watcher was down, `IN_Q_OVERFLOW`, or watch setup failures.
4. `--once` with `incremental = true` performs the catalog update/reconciliation pass and exits without starting the watcher — useful for cron/systemd timers.
5. If `inotify` is unavailable or the watch limit is reached, the daemon keeps any watches already installed and uses partial watches; directories without a watch are picked up by periodic reconciliation. A warning is logged when the catalog directory count exceeds `fs.inotify.max_user_watches`.

In incremental mode, `files.efu` contains **only the `Filename` column**. Size and modification time are intentionally omitted because content-only changes do not alter a parent directory's `mtime`; keeping metadata would make it stale. Full-scan mode keeps `Filename,Size,Date Modified`.

### inotify limits

`inotify` uses one watch per directory. If the tree contains many directories, raise the Linux limit on the host:

```bash
sysctl fs.inotify.max_user_watches
# e.g. host sysctl: fs.inotify.max_user_watches = 204800
```

Each watch costs roughly 1 KB of kernel memory. The container cannot raise this limit itself. At startup the daemon compares the catalog directory count with `fs.inotify.max_user_watches` and logs a warning before installing watches when the limit is too low. If the limit is hit anyway, it keeps the already installed watches (partial-watch mode) and relies on periodic directory reconciliation for the remaining directories; raise the sysctl and restart for full live updates.

Changing `sources`, `output_dir`, `excludes`, `exclude_paths`, or per-source prefixes automatically triggers a full catalog rebuild on the next incremental run. Delete `catalog.sqlite3` to force a rebuild manually. One catalog database stores all configured sources under separate namespaces.

### Path prefixes

`plocate_prefix` tells the indexer how the same tree is mounted on Linux clients:

```text
container source:   /data/docs/report.pdf
plocate_prefix:     /mnt/nas/users
plocate.db path:    /mnt/nas/users/docs/report.pdf
```

`efu_prefix` tells the indexer how Windows clients access the same tree:

```text
container source:   /data/docs/report.pdf
efu_prefix:         \\server\users
EFU path:           \\server\users\docs\report.pdf
```

A mapped drive prefix such as `U:` also works.

### Excluding paths

`excludes` matches basenames (`.git`, `*.tmp`). `exclude_paths` excludes specific paths relative to the source root, including whole subtrees:

```toml
[[sources]]
source = "/data"
plocate_prefix = "/mnt/nas/data"
excludes = [".git", ".hg", ".svn", "*.tmp"]
exclude_paths = ["alice/cache", "alice/tmp"]
```

Rules:

- paths are relative to that source's `source`; absolute paths and `.`/`..` components are rejected;
- excluding a directory excludes everything below it;
- `output_dir` may be inside a source only when its relative path is listed in `exclude_paths`, for example:

```toml
output_dir = "/data/index"

[[sources]]
source = "/data"
plocate_prefix = "/mnt/nas/data"
exclude_paths = ["index"]
```

- `output_dir` may also equal a source root (output files directly in the shared tree root, e.g. `/data/plocate.db` and `/data/files.efu`). In that case the indexer automatically excludes its own artifacts (`plocate_name`, `efu_name`, `catalog_name` and SQLite journal files, `.nas-file-indexer.lock`, `.nas-file-indexer-*`) from scanning and does not republish merely because those output files changed. The source directory must be writable in this mode.

Example with outputs directly in the shared tree:

```toml
output_dir = "/data"
incremental = true

[[sources]]
source = "/data"
plocate_prefix = "/mnt/nas/users"
efu_relative = true
```

### Relative EFU paths

With `efu_relative = true`, EFU entries are written relative to the EFU file location:

```text
EFU file:     /mnt/nas/data/files.efu
EFU entry:    alice\docs\report.pdf
```

Everything resolves such entries relative to where the EFU file is opened. Place `files.efu` in the root of the shared tree (for example on a mapped drive `U:\files.efu` or `\\server\share\files.efu`). If the EFU file is copied elsewhere, relative paths resolve to that copy's location and will not point at the original files. `efu_prefix` is ignored in this mode. This option does not affect plocate paths.

If `files.efu` lives in a subdirectory of the shared tree (for example `.nas-index/files.efu`), set `efu_relative_prefix = ".."` to prefix entries with `..`:

```toml
output_dir = "/data/.nas-index"

[[sources]]
source = "/data"
plocate_prefix = "/mnt/nas/users"
efu_relative = true
efu_relative_prefix = ".."
exclude_paths = [".nas-index"]
```

Entries become `..\alice\docs\report.pdf`, which EFU resolves relative to the EFU location back to the shared root. The prefix must be a relative Windows path; absolute/UNC prefixes are rejected. `efu_relative_prefix` is only valid with `efu_relative = true`.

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
- Output files are written to a temporary directory inside `output_dir` and individually replaced with `os.replace` (the pair is not switched as one transaction); a persisted pending-publish marker ensures a failed or interrupted publication is retried on the next pass, and stale temporary directories are cleaned on startup.
- A `.nas-file-indexer.lock` file prevents overlapping runs.
- `output_dir` must not be inside a source root unless its relative path is excluded; matching source roots are allowed with automatic artifact exclusion.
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
