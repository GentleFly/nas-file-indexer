from __future__ import annotations

import argparse
import logging
import os
import signal
import threading
from pathlib import Path
from typing import Sequence

from . import __version__
from .config import (
    DEFAULT_EFU_PREFIX,
    DEFAULT_EXCLUDES,
    Config,
    ConfigError,
    load_config_file,
    normalize_exclude_paths,
    parse_duration,
    parse_root_specs,
)
from .incremental import run_incremental_daemon, run_incremental_once
from .indexer import AlreadyRunningError, run_once

LEGACY_CONFIG_ENV_VARS = (
    "SOURCE_DIR",
    "OUTPUT_DIR",
    "PLOCATE_PREFIX",
    "EFU_PREFIX",
    "EFU_RELATIVE",
    "EFU_RELATIVE_PREFIX",
    "EFU_ENABLED",
    "EXCLUDES",
    "EXCLUDE_PATHS",
    "INCREMENTAL",
    "CATALOG_NAME",
    "PUBLISH_DELAY",
    "INTERVAL",
    "PLOCATE_NAME",
    "EFU_NAME",
    "PLOCATE_BUILD",
)
LEGACY_PER_ROOT_ENV_VARS = (
    "SOURCE_DIR",
    "PLOCATE_PREFIX",
    "EFU_PREFIX",
    "EFU_RELATIVE",
    "EFU_RELATIVE_PREFIX",
    "EXCLUDES",
    "EXCLUDE_PATHS",
)
LEGACY_CLI_OPTIONS = {
    "source": "--source",
    "output": "--output",
    "plocate_prefix": "--plocate-prefix",
    "efu_prefix": "--efu-prefix",
    "efu_relative": "--efu-relative/--no-efu-relative",
    "efu_relative_prefix": "--efu-relative-prefix",
    "efu_enabled": "--efu/--no-efu",
    "exclude": "--exclude",
    "exclude_path": "--exclude-path",
    "incremental": "--incremental",
    "catalog_name": "--catalog-name",
    "publish_delay": "--publish-delay",
    "interval": "--interval",
    "plocate_name": "--plocate-name",
    "efu_name": "--efu-name",
    "plocate_build": "--plocate-build",
}
LEGACY_PER_ROOT_CLI_ATTRS = {
    "source",
    "plocate_prefix",
    "efu_prefix",
    "efu_relative",
    "efu_relative_prefix",
    "exclude",
    "exclude_path",
}


def _env_bool(name: str, default: bool) -> bool:
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() not in {"0", "false", "no", "off", ""}


def _split_excludes(value: str) -> tuple[str, ...]:
    return tuple(part.strip() for part in value.split(",") if part.strip())


def _env_or_option(value: object, env_name: str, default: object) -> object:
    if value is not None:
        return value
    if env_name in os.environ:
        return os.environ[env_name]
    return default


def _path_option(value: object, label: str) -> Path:
    text = str(value)
    if not text.strip():
        raise ConfigError(f"{label} must not be empty")
    if text != text.strip():
        raise ConfigError(f"{label} must not have leading or trailing whitespace")
    return Path(text)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="nas-file-indexer",
        description="Build plocate and Everything EFU filename indexes from one or more directory trees.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument(
        "--config",
        default=None,
        help="TOML configuration file; supports multiple [[sources]] (env CONFIG_FILE)",
    )
    parser.add_argument("--source", default=None, help="directory to index (env SOURCE_DIR; default /data)")
    parser.add_argument("--output", default=None, help="directory for output files (env OUTPUT_DIR; default /index)")
    parser.add_argument(
        "--plocate-prefix",
        default=None,
        help="path prefix written to plocate.db (env PLOCATE_PREFIX; default: --source)",
    )
    parser.add_argument(
        "--efu-prefix",
        default=None,
        help=f"Windows/UNC path prefix written to files.efu (env EFU_PREFIX; default: {DEFAULT_EFU_PREFIX})",
    )
    efu_relative_group = parser.add_mutually_exclusive_group()
    efu_relative_group.add_argument(
        "--efu-relative",
        dest="efu_relative",
        action="store_const",
        const=True,
        help="write paths relative to files.efu location instead of EFU_PREFIX",
    )
    efu_relative_group.add_argument(
        "--no-efu-relative",
        dest="efu_relative",
        action="store_const",
        const=False,
        help="write paths with EFU_PREFIX (default)",
    )
    parser.add_argument(
        "--efu-relative-prefix",
        default=None,
        help="optional relative prefix from files.efu to shared root, e.g. .. (env EFU_RELATIVE_PREFIX)",
    )
    efu_group = parser.add_mutually_exclusive_group()
    efu_group.add_argument("--efu", dest="efu_enabled", action="store_const", const=True, help="generate EFU output")
    efu_group.add_argument(
        "--no-efu",
        dest="efu_enabled",
        action="store_const",
        const=False,
        help="do not generate EFU output",
    )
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
        help="relative path/subtree under a source to skip (repeatable; env EXCLUDE_PATHS is comma-separated)",
    )
    parser.add_argument(
        "--root",
        action="append",
        default=None,
        metavar="KEY=VALUE,...",
        help=(
            "ad hoc multi-root source (repeatable): name=,source=,plocate_prefix=,efu_prefix=,"
            "efu_relative=,efu_relative_prefix=,excludes=,exclude_paths=; use ';' inside lists"
        ),
    )
    parser.add_argument("--once", action="store_true", help="run one index pass and exit")
    parser.add_argument(
        "--incremental",
        action="store_const",
        const=True,
        default=None,
        help="use SQLite catalog + inotify/directory-mtime reconciliation (env INCREMENTAL)",
    )
    parser.add_argument(
        "--catalog-name",
        default=None,
        help="incremental SQLite catalog file name (env CATALOG_NAME; default catalog.sqlite3)",
    )
    parser.add_argument(
        "--publish-delay",
        default=None,
        help="debounce delay before publishing after inotify changes (env PUBLISH_DELAY; default 5s)",
    )
    parser.add_argument(
        "--interval",
        default=None,
        help="delay between passes/reconciliations (env INTERVAL; default 24h; e.g. 30m, 6h, 24h)",
    )
    parser.add_argument(
        "--plocate-name",
        default=None,
        help="plocate database file name (env PLOCATE_NAME; default plocate.db)",
    )
    parser.add_argument("--efu-name", default=None, help="EFU file name (env EFU_NAME; default files.efu)")
    parser.add_argument(
        "--plocate-build",
        default=None,
        help="path to plocate-build (env PLOCATE_BUILD; default plocate-build)",
    )
    parser.add_argument("--log-level", default=None, help="logging level (env LOG_LEVEL; default INFO)")
    parser.set_defaults(efu_relative=None, efu_enabled=None)
    return parser


def _global_settings(args: argparse.Namespace) -> dict[str, object]:
    output = _path_option(_env_or_option(args.output, "OUTPUT_DIR", "/index"), "OUTPUT_DIR")
    efu_enabled_arg = args.efu_enabled
    efu_enabled = (
        efu_enabled_arg if efu_enabled_arg is not None else _env_bool("EFU_ENABLED", True)
    )
    incremental_arg = args.incremental
    incremental = (
        incremental_arg if incremental_arg is not None else _env_bool("INCREMENTAL", False)
    )
    interval_value = _env_or_option(args.interval, "INTERVAL", "24h")
    publish_delay_value = _env_or_option(args.publish_delay, "PUBLISH_DELAY", "5s")
    plocate_name = _env_or_option(args.plocate_name, "PLOCATE_NAME", "plocate.db")
    efu_name = _env_or_option(args.efu_name, "EFU_NAME", "files.efu")
    catalog_name = _env_or_option(args.catalog_name, "CATALOG_NAME", "catalog.sqlite3")
    plocate_build = _env_or_option(args.plocate_build, "PLOCATE_BUILD", "plocate-build")
    return {
        "output_dir": output,
        "efu_enabled": efu_enabled,
        "interval_seconds": parse_duration(interval_value),
        "publish_delay_seconds": parse_duration(publish_delay_value),
        "plocate_name": str(plocate_name),
        "efu_name": str(efu_name),
        "catalog_name": str(catalog_name),
        "plocate_build": str(plocate_build),
        "incremental": incremental,
    }


def _legacy_single_root_config(args: argparse.Namespace) -> Config:
    source_value = _env_or_option(args.source, "SOURCE_DIR", "/data")
    source_path = _path_option(source_value, "SOURCE_DIR")
    source = str(source_path)

    plocate_prefix_value = args.plocate_prefix
    if plocate_prefix_value is None:
        plocate_prefix_value = os.environ.get("PLOCATE_PREFIX")
    plocate_prefix = str(plocate_prefix_value or source)

    efu_prefix_value = args.efu_prefix
    if efu_prefix_value is None:
        efu_prefix_value = os.environ.get("EFU_PREFIX", DEFAULT_EFU_PREFIX)
    efu_prefix = str(efu_prefix_value)

    efu_relative = args.efu_relative
    if efu_relative is None:
        efu_relative = _env_bool("EFU_RELATIVE", False)

    efu_relative_prefix_value = args.efu_relative_prefix
    if efu_relative_prefix_value is None:
        efu_relative_prefix_value = os.environ.get("EFU_RELATIVE_PREFIX", "")

    excludes = (
        tuple(args.exclude)
        if args.exclude
        else _split_excludes(os.environ.get("EXCLUDES", ",".join(DEFAULT_EXCLUDES)))
    )
    raw_exclude_paths = (
        args.exclude_path
        if args.exclude_path
        else _split_excludes(os.environ.get("EXCLUDE_PATHS", ""))
    )
    exclude_paths = normalize_exclude_paths(raw_exclude_paths)

    config = Config(
        source_dir=source_path,
        output_dir=_path_option(_env_or_option(args.output, "OUTPUT_DIR", "/index"), "OUTPUT_DIR"),
        plocate_prefix=plocate_prefix,
        efu_enabled=(
            args.efu_enabled
            if args.efu_enabled is not None
            else _env_bool("EFU_ENABLED", True)
        ),
        efu_prefix=efu_prefix,
        efu_relative=efu_relative,
        efu_relative_prefix=str(efu_relative_prefix_value),
        excludes=excludes,
        exclude_paths=exclude_paths,
        interval_seconds=parse_duration(_env_or_option(args.interval, "INTERVAL", "24h")),
        plocate_name=str(_env_or_option(args.plocate_name, "PLOCATE_NAME", "plocate.db")),
        efu_name=str(_env_or_option(args.efu_name, "EFU_NAME", "files.efu")),
        plocate_build=str(_env_or_option(args.plocate_build, "PLOCATE_BUILD", "plocate-build")),
        incremental=(
            args.incremental
            if args.incremental is not None
            else _env_bool("INCREMENTAL", False)
        ),
        catalog_name=str(_env_or_option(args.catalog_name, "CATALOG_NAME", "catalog.sqlite3")),
        publish_delay_seconds=parse_duration(_env_or_option(args.publish_delay, "PUBLISH_DELAY", "5s")),
    )
    config.validate()
    return config


def _make_config(args: argparse.Namespace) -> Config:
    if args.config is not None:
        if not str(args.config).strip():
            raise ConfigError("--config must not be empty")
        config_ref: str | None = str(args.config)
    else:
        config_ref = os.environ.get("CONFIG_FILE")
        if config_ref is not None and not config_ref.strip():
            raise ConfigError("CONFIG_FILE must not be empty")
    if config_ref is not None:
        if args.root:
            raise ConfigError("cannot combine a config file with --root")
        explicit = [
            label
            for attr, label in LEGACY_CLI_OPTIONS.items()
            if getattr(args, attr, None) is not None
        ]
        if explicit:
            raise ConfigError(
                "cannot combine config file with single-root CLI option(s): " + ", ".join(explicit)
            )
        env_hits = [name for name in LEGACY_CONFIG_ENV_VARS if name in os.environ]
        if env_hits:
            raise ConfigError(
                "cannot combine config file with legacy environment variable(s): "
                + ", ".join(env_hits)
            )
        return load_config_file(config_ref)

    if args.root:
        explicit = [
            LEGACY_CLI_OPTIONS[attr]
            for attr in sorted(LEGACY_PER_ROOT_CLI_ATTRS)
            if getattr(args, attr, None) is not None
        ]
        if explicit:
            raise ConfigError(
                "cannot combine --root with single-root CLI option(s): " + ", ".join(explicit)
            )
        env_hits = [name for name in LEGACY_PER_ROOT_ENV_VARS if name in os.environ]
        if env_hits:
            raise ConfigError(
                "cannot combine --root with single-root environment variable(s): "
                + ", ".join(env_hits)
            )
        sources = parse_root_specs(args.root)
        globals_ = _global_settings(args)
        first = sources[0]
        config = Config(
            source_dir=first.source_dir,
            output_dir=globals_["output_dir"],  # type: ignore[arg-type]
            plocate_prefix=first.plocate_prefix,
            efu_enabled=globals_["efu_enabled"],  # type: ignore[arg-type]
            efu_prefix=first.efu_prefix,
            efu_relative=first.efu_relative,
            efu_relative_prefix=first.efu_relative_prefix,
            excludes=first.excludes,
            exclude_paths=first.exclude_paths,
            interval_seconds=globals_["interval_seconds"],  # type: ignore[arg-type]
            plocate_name=globals_["plocate_name"],  # type: ignore[arg-type]
            efu_name=globals_["efu_name"],  # type: ignore[arg-type]
            plocate_build=globals_["plocate_build"],  # type: ignore[arg-type]
            incremental=globals_["incremental"],  # type: ignore[arg-type]
            catalog_name=globals_["catalog_name"],  # type: ignore[arg-type]
            publish_delay_seconds=globals_["publish_delay_seconds"],  # type: ignore[arg-type]
            sources=sources,
        )
        config.validate()
        return config

    return _legacy_single_root_config(args)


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
