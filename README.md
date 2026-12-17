# nas-file-indexer

[![Build and publish container](https://github.com/GentleFly/nas-file-indexer/actions/workflows/docker.yml/badge.svg)](https://github.com/GentleFly/nas-file-indexer/actions/workflows/docker.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

Lightweight filename indexer for mounted directory trees.

It walks a source directory and publishes two artifacts:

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

One-shot run:

```bash
docker run --rm \
  --read-only \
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
  -v /path/to/data:/data:ro \
  -v ./index:/index \
  -e PLOCATE_PREFIX=/mnt/nas/data \
  -e EFU_PREFIX='\\server\share' \
  nas-file-indexer --interval 6h
```

See [`compose.example.yml`](compose.example.yml) for a Compose example.

Outputs:

```text
/index/plocate.db
/index/files.efu
```

## Configuration

Everything can be configured with CLI flags or environment variables; CLI flags take precedence.

| CLI flag | Environment | Default | Description |
|---|---|---|---|
| `--source` | `SOURCE_DIR` | `/data` | Directory tree to index |
| `--output` | `OUTPUT_DIR` | `/index` | Directory for the generated indexes |
| `--plocate-prefix` | `PLOCATE_PREFIX` | value of `--source` | Prefix written into `plocate.db` paths |
| `--efu` / `--no-efu` | `EFU_ENABLED` | `true` | Enable/disable EFU output |
| `--efu-prefix` | `EFU_PREFIX` | `\\server\share` | Windows/UNC prefix written into EFU paths |
| `--exclude` | `EXCLUDES` | `.git,.hg,.svn` | Comma-separated fnmatch patterns matched against basenames |
| `--once` | — | off | Run one index pass and exit |
| `--interval` | `INTERVAL` | `24h` | Delay between passes (`s`, `m`, `h`, `d`) |
| `--plocate-name` | `PLOCATE_NAME` | `plocate.db` | Output file name for plocate DB |
| `--efu-name` | `EFU_NAME` | `files.efu` | Output file name for EFU |
| `--plocate-build` | `PLOCATE_BUILD` | `plocate-build` | Path to `plocate-build` executable |
| `--log-level` | `LOG_LEVEL` | `INFO` | Log level |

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

Everything can search the list by filename, size and modified date. Opening a result uses the path stored in the EFU (`\\server\share\...` or a drive path), so the Windows client still needs normal SMB access to the files.

EFU is a snapshot, not a live change stream. If real-time updates are required, let Everything index the SMB share directly via **Tools → Options → Folders → Add**.

## Design

- The source tree is scanned once per run with `os.scandir`.
- Symlinks are not followed.
- Output is written to a temporary directory inside `OUTPUT_DIR` and published with atomic `os.replace` calls.
- A `.nas-file-indexer.lock` file prevents overlapping runs.
- `OUTPUT_DIR` must not be inside `SOURCE_DIR`.
- The scanner uses UTF-8 paths and CSV escaping for EFU.
- No runtime Python dependencies beyond the standard library; `plocate-build` must be installed for database creation.

## Development

```bash
python3 -m pytest
```

Some tests require `plocate-build` and `plocate` to be installed; those tests are skipped automatically if the binaries are missing.

Build the image locally:

```bash
docker build -t nas-file-indexer .
```

## Limitations

- Filename metadata only; file contents are not indexed.
- EFU is a point-in-time snapshot.
- Filenames containing newlines cannot be represented in the plaintext list passed to `plocate-build`.
- The project targets Linux/Docker; it is not a native Windows service.

## License

MIT — see [LICENSE](LICENSE).
