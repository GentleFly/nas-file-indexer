# Agent Instructions

## Commands

| Task | Command |
|---|---|
| Tests | `python3 -m pytest -q` |
| TrueNAS app draft check | `scripts/check-truenas-app.sh` (`--full` for Docker Compose tests) |
| Build image | `docker build -t nas-file-indexer .` |
| One-shot incremental index | `PYTHONPATH=src python3 -m nas_file_indexer --config /path/to/indexer.toml --once` |

## Key Conventions

- Runtime code uses only the Python standard library (Python 3.11+ for `tomllib`); `plocate-build` is the only external binary requirement.
- Configuration is TOML-only: `--config` or `CONFIG_FILE` is required; there are no legacy single-source CLI flags/env vars and no `--root` ad hoc option. Ignore/log nothing for removed env vars; missing config must fail clearly.
- TOML config has one or more `[[sources]]` tables; each source has its own `source`, `plocate_prefix`, `efu_prefix`/relative settings, `excludes`, and `exclude_paths`. Global keys are `output_dir`, `efu_enabled`, `interval`, `publish_delay`, `incremental`, `plocate_name`, `efu_name`, `catalog_name`, and `plocate_build`.
- Multi-source runs publish one combined `plocate.db` and `files.efu`; the SQLite catalog namespaces rows by source key.
- Keep `config.example.toml`, `README.md`, and `compose.example.yml` in sync with configuration options.
- The TrueNAS Apps draft under `packaging/truenas-app/` is validated with `scripts/check-truenas-app.sh` against the official `truenas/apps` tooling; keep generated `app.yaml`/`item.yaml`/`README.md` in sync with the draft.
- Full-scan and incremental modes share `publish_indexes()` in `src/nas_file_indexer/indexer.py`; keep output publication atomic via temporary files and `os.replace`.
- Incremental mode stores state in `output_dir/catalog.sqlite3`; catalog changes must be tested with `pytest` using `tmp_path`, never real NAS paths.
- In incremental mode EFU contains only `Filename`; full-scan mode keeps `Filename,Size,Date Modified`.
- With `efu_relative = true`, EFU entries are relative to the EFU file location and `efu_prefix` is ignored; `efu_relative_prefix = ".."` supports EFU files in a subdirectory; plocate paths stay absolute via `plocate_prefix`.
- Watch only namespace events (`IN_CREATE`, `IN_DELETE`, `IN_MOVED_FROM`, `IN_MOVED_TO`, self moves/deletes); do not add `IN_MODIFY`/`IN_ACCESS` watchers.
- Periodic reconciliation must stat directories and rescan only changed directories; do not fall back to a full file scan except on first run or catalog rebuild.
- `exclude_paths` entries are relative to `source` and exclude a path plus its subtree; `output_dir` inside `source` needs its relative path excluded, while `output_dir == source` auto-excludes tool artifacts and must not republish on output-only directory changes.
- Keep the repository generic: no private hostnames, IP addresses, usernames, dataset names, or wiki links.
- Add or update tests before/with behavior changes; `tests/test_incremental.py` covers one-shot reconciliation, inotify adapter events, daemon live publishing, restart reconciliation, and CLI wiring through public seams.
- Keep README configuration tables and `compose.example.yml` in sync with `Config` fields in `src/nas_file_indexer/config.py`.
