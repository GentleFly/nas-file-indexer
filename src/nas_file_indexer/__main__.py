from __future__ import annotations

import argparse
import logging
import os
import signal
import sys
import threading
from pathlib import Path
from typing import Sequence

from . import __version__
from .config import (
    DEFAULT_EFU_PREFIX,
    DEFAULT_EXCLUDES,
    Config,
    ConfigError,
    normalize_exclude_paths,
    parse_duration,
)
from .incremental import run_incremental_daemon, run_incremental_once
from .indexer import AlreadyRunningError, run_once


def _env_bool(name: str, default: bool) -> bool:
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() not in {"0", "false", "no", "off", ""}


def _split_excludes(value: str) -> tuple[str, ...]:
    return tuple(part.strip() for part in value.split(",") if part.strip())


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="nas-file-indexer",
        description="Build plocate and Everything EFU filename indexes from a directory tree.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("--source", default=os.environ.get("SOURCE_DIR", "/data"), help="directory to index (env SOURCE_DIR)")
    parser.add_argument("--output", default=os.environ.get("OUTPUT_DIR", "/index"), help="directory for output files (env OUTPUT_DIR)")
    parser.add_argument(
        "--plocate-prefix",
        default=os.environ.get("PLOCATE_PREFIX"),
        help="path prefix written to plocate.db (env PLOCATE_PREFIX; default: --source)",
    )
    parser.add_argument(
        "--efu-prefix",
        default=os.environ.get("EFU_PREFIX", DEFAULT_EFU_PREFIX),
        help="Windows/UNC path prefix written to files.efu (env EFU_PREFIX)",
    )
    efu_relative_group = parser.add_mutually_exclusive_group()
    efu_relative_group.add_argument(
        "--efu-relative",
        dest="efu_relative",
        action="store_true",
        help="write paths relative to files.efu location instead of EFU_PREFIX",
    )
    efu_relative_group.add_argument(
        "--no-efu-relative",
        dest="efu_relative",
        action="store_false",
        help="write paths with EFU_PREFIX (default)",
    )
    parser.set_defaults(efu_relative=_env_bool("EFU_RELATIVE", False))
    parser.add_argument(
        "--efu-relative-prefix",
        default=os.environ.get("EFU_RELATIVE_PREFIX", ""),
        help="optional relative prefix from files.efu to shared root, e.g. .. (env EFU_RELATIVE_PREFIX)",
    )
    efu_group = parser.add_mutually_exclusive_group()
    efu_group.add_argument("--efu", dest="efu_enabled", action="store_true", help="generate EFU output")
    efu_group.add_argument("--no-efu", dest="efu_enabled", action="store_false", help="do not generate EFU output")
    parser.set_defaults(efu_enabled=_env_bool("EFU_ENABLED", True))
    parser.add_argument(
        "--exclude",
        action="append",
        default=None,
        help="basename pattern to skip (repeatable; env EXCLUDES is comma-separated)",
    )
    parser.add_argument(
        "--exclude-path",
        action="append",
        default=None,
        help="relative path/subtree under SOURCE_DIR to skip (repeatable; env EXCLUDE_PATHS is comma-separated)",
    )
    parser.add_argument("--once", action="store_true", help="run one index pass and exit")
    parser.add_argument(
        "--incremental",
        action="store_true",
        default=_env_bool("INCREMENTAL", False),
        help="use SQLite catalog + inotify/directory-mtime reconciliation (env INCREMENTAL)",
    )
    parser.add_argument(
        "--catalog-name",
        default=os.environ.get("CATALOG_NAME", "catalog.sqlite3"),
        help="incremental SQLite catalog file name (env CATALOG_NAME)",
    )
    parser.add_argument(
        "--publish-delay",
        default=os.environ.get("PUBLISH_DELAY", "5s"),
        help="debounce delay before publishing after inotify changes (env PUBLISH_DELAY)",
    )
    parser.add_argument(
        "--interval",
        default=os.environ.get("INTERVAL", "24h"),
        help="delay between passes/reconciliations (env INTERVAL; e.g. 30m, 6h, 24h)",
    )
    parser.add_argument("--plocate-name", default=os.environ.get("PLOCATE_NAME", "plocate.db"), help="plocate database file name")
    parser.add_argument("--efu-name", default=os.environ.get("EFU_NAME", "files.efu"), help="EFU file name")
    parser.add_argument("--plocate-build", default=os.environ.get("PLOCATE_BUILD", "plocate-build"), help="path to plocate-build")
    parser.add_argument("--log-level", default=os.environ.get("LOG_LEVEL", "INFO"), help="logging level")
    return parser


def _make_config(args: argparse.Namespace) -> Config:
    excludes = tuple(args.exclude) if args.exclude else _split_excludes(os.environ.get("EXCLUDES", ",".join(DEFAULT_EXCLUDES)))
    raw_exclude_paths = args.exclude_path or _split_excludes(os.environ.get("EXCLUDE_PATHS", ""))
    exclude_paths = normalize_exclude_paths(raw_exclude_paths)
    plocate_prefix = args.plocate_prefix or args.source
    config = Config(
        source_dir=Path(args.source),
        output_dir=Path(args.output),
        plocate_prefix=plocate_prefix,
        efu_enabled=args.efu_enabled,
        efu_prefix=args.efu_prefix,
        efu_relative=args.efu_relative,
        efu_relative_prefix=args.efu_relative_prefix,
        excludes=excludes,
        exclude_paths=exclude_paths,
        interval_seconds=parse_duration(args.interval),
        plocate_name=args.plocate_name,
        efu_name=args.efu_name,
        plocate_build=args.plocate_build,
        incremental=args.incremental,
        catalog_name=args.catalog_name,
        publish_delay_seconds=parse_duration(args.publish_delay),
    )
    config.validate()
    return config


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=getattr(logging, str(args.log_level).upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(message)s",
    )
    log = logging.getLogger("nas_file_indexer")

    try:
        config = _make_config(args)
    except ConfigError as exc:
        log.error("configuration error: %s", exc)
        return 2

    if args.once:
        try:
            if config.incremental:
                run_incremental_once(config, log)
            else:
                run_once(config, log)
        except AlreadyRunningError as exc:
            log.warning("%s", exc)
            return 1
        except Exception:
            log.exception("indexing failed")
            return 1
        return 0

    stop = threading.Event()

    def handle_signal(signum: int, _frame: object) -> None:
        log.info("received signal %s, stopping", signum)
        stop.set()

    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)

    if config.incremental:
        try:
            run_incremental_daemon(config, log, stop)
        except AlreadyRunningError as exc:
            log.warning("%s", exc)
            return 1
        except Exception:
            log.exception("incremental indexing failed")
            return 1
        return 0

    while not stop.is_set():
        try:
            run_once(config, log)
        except AlreadyRunningError as exc:
            log.warning("%s", exc)
        except Exception:
            log.exception("indexing failed; will retry after interval")
        stop.wait(config.interval_seconds)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
