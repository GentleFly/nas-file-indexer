from __future__ import annotations

import argparse
import logging
import os
import signal
import threading
from typing import Sequence

from . import __version__
from .config import Config, ConfigError, load_config_file
from .incremental import run_incremental_daemon, run_incremental_once
from .indexer import AlreadyRunningError, run_once


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="nas-file-indexer",
        description="Build plocate and Everything EFU filename indexes from TOML-configured directory trees.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument(
        "--config",
        default=None,
        help="TOML configuration file with one or more [[sources]] tables (env CONFIG_FILE)",
    )
    parser.add_argument("--once", action="store_true", help="run one index pass and exit")
    parser.add_argument("--log-level", default=None, help="logging level (env LOG_LEVEL; default INFO)")
    return parser


def _make_config(args: argparse.Namespace) -> Config:
    if args.config is not None:
        if not str(args.config).strip():
            raise ConfigError("--config must not be empty")
        config_ref = str(args.config)
    else:
        config_ref = os.environ.get("CONFIG_FILE")
        if config_ref is None:
            raise ConfigError(
                "configuration file is required: use --config FILE or set CONFIG_FILE"
            )
        if not config_ref.strip():
            raise ConfigError("CONFIG_FILE must not be empty")
    return load_config_file(config_ref)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    log_level = args.log_level if args.log_level is not None else os.environ.get("LOG_LEVEL", "INFO")
    logging.basicConfig(
        level=getattr(logging, str(log_level).upper(), logging.INFO),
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
