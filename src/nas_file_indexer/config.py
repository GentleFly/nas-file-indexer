from __future__ import annotations

import math
import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping

DEFAULT_EXCLUDES = (".git", ".hg", ".svn")
DEFAULT_EFU_PREFIX = r"\\server\share"
DEFAULT_OUTPUT_DIR = "/index"


class ConfigError(ValueError):
    """Invalid indexer configuration."""


def normalize_exclude_paths(paths: Iterable[str]) -> tuple[str, ...]:
    """Validate and normalize paths relative to a source root."""
    result: list[str] = []
    seen: set[str] = set()
    for raw in paths:
        if raw is None:
            continue
        text = str(raw).strip()
        if not text:
            continue
        if text.startswith("/") or text.startswith("\\") or "\\" in text or re.match(r"^[A-Za-z]:", text):
            raise ConfigError(f"exclude path must be a relative POSIX path, got {text!r}")
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
            raise ConfigError(f"exclude path must not contain control characters: {text!r}")
        parts = text.split("/")
        if any(part in {".", ".."} for part in parts):
            raise ConfigError(f"exclude path must not contain '.' or '..': {text!r}")
        normalized = "/".join(part for part in parts if part)
        if not normalized:
            raise ConfigError(f"exclude path must not be empty: {text!r}")
        if normalized not in seen:
            seen.add(normalized)
            result.append(normalized)
    return tuple(result)


def is_safe_relative_path(rel_path: str, *, allow_root: bool = True) -> bool:
    """Return True for a plain relative POSIX path with no traversal components."""
    if rel_path == "":
        return allow_root
    if rel_path.startswith("/"):
        return False
    return all(part not in {"", ".", ".."} for part in rel_path.split("/"))


def is_path_excluded(rel_path: str, exclude_paths: tuple[str, ...]) -> bool:
    """Return True when rel_path equals or lies below an excluded relative path."""
    for raw in exclude_paths:
        pattern = str(raw).strip("/")
        if pattern and (rel_path == pattern or rel_path.startswith(pattern + "/")):
            return True
    return False


def parse_duration(value: object) -> float:
    """Parse a duration such as 30m, 6h, 24h or 1d into seconds."""
    text = str(value).strip().lower()
    match = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([smhd]?)", text)
    if not match:
        raise ConfigError(
            f"invalid interval {value!r}; expected a number with optional s/m/h/d suffix"
        )
    try:
        amount = float(match.group(1))
        unit = match.group(2) or "s"
        multiplier = {"s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0}[unit]
        seconds = amount * multiplier
    except (OverflowError, ValueError) as exc:
        raise ConfigError(f"invalid interval {value!r}") from exc
    if not math.isfinite(seconds) or seconds <= 0:
        raise ConfigError("interval must be greater than zero")
    return seconds


@dataclass(frozen=True)
class Source:
    """One directory tree with its own client-facing path prefixes and filters."""

    source_dir: Path
    plocate_prefix: str
    efu_prefix: str = DEFAULT_EFU_PREFIX
    efu_relative: bool = False
    efu_relative_prefix: str = ""
    excludes: tuple[str, ...] = DEFAULT_EXCLUDES
    exclude_paths: tuple[str, ...] = ()
    name: str = ""


def _normalize_source_excludes(values: Iterable[str] | None, label: str) -> tuple[str, ...]:
    if values is None:
        return DEFAULT_EXCLUDES
    result: list[str] = []
    for raw in values:
        if not isinstance(raw, str):
            raise ConfigError(f"{label} must contain only strings")
        text = raw.strip()
        if not text:
            raise ConfigError(f"{label} must not contain empty patterns")
        result.append(text)
    return tuple(result)


@dataclass(frozen=True)
class Config:
    source_dir: Path
    output_dir: Path
    plocate_prefix: str
    efu_enabled: bool = True
    efu_prefix: str = DEFAULT_EFU_PREFIX
    efu_relative: bool = False
    efu_relative_prefix: str = ""
    excludes: tuple[str, ...] = field(default_factory=lambda: DEFAULT_EXCLUDES)
    exclude_paths: tuple[str, ...] = ()
    interval_seconds: float = 24 * 3600
    plocate_name: str = "plocate.db"
    efu_name: str = "files.efu"
    plocate_build: str = "plocate-build"
    incremental: bool = False
    catalog_name: str = "catalog.sqlite3"
    publish_delay_seconds: float = 5.0
    sources: tuple[Source, ...] = ()

    def get_sources(self) -> tuple[Source, ...]:
        """Return configured sources, deriving one source from legacy fields."""
        if self.sources:
            return tuple(self.sources)
        return (
            Source(
                source_dir=self.source_dir,
                plocate_prefix=self.plocate_prefix,
                efu_prefix=self.efu_prefix,
                efu_relative=self.efu_relative,
                efu_relative_prefix=self.efu_relative_prefix,
                excludes=tuple(self.excludes),
                exclude_paths=tuple(self.exclude_paths),
            ),
        )

    def iter_sources(self) -> tuple[tuple[str, Source], ...]:
        """Return (stable catalog key, source) pairs."""
        result: list[tuple[str, Source]] = []
        if self.sources:
            for index, source in enumerate(self.sources, 1):
                name = source.name.strip()
                key = name or f"source-{index}"
                result.append((key, source))
        else:
            result.append(("default", self.get_sources()[0]))
        return tuple(result)

    def validate(self) -> None:
        sources = self.get_sources()
        if not sources:
            raise ConfigError("at least one source must be configured")

        keys: list[str] = []
        if self.sources:
            for index, source in enumerate(sources, 1):
                if source.name and source.name != source.name.strip():
                    raise ConfigError(f"source name must not have surrounding whitespace: {source.name!r}")
                if source.name and not source.name.strip():
                    raise ConfigError("source name must not be empty")
                key = source.name.strip() or f"source-{index}"
                if key in keys:
                    raise ConfigError(f"duplicate source name: {key!r}")
                keys.append(key)
        else:
            keys.append("default")

        validated_exclude_paths: dict[str, tuple[str, ...]] = {}
        for source, key in zip(sources, keys):
            label = f"source {key!r}"
            if source.name and any(ord(ch) < 32 or ord(ch) == 127 for ch in source.name):
                raise ConfigError(f"source name must not contain control characters: {source.name!r}")
            source_root = source.source_dir.resolve()
            if not source_root.is_dir():
                raise ConfigError(
                    f"source directory for {label} does not exist or is not a directory: "
                    f"{source.source_dir}"
                )

            prefixes = (
                ("PLOCATE_PREFIX", source.plocate_prefix),
                ("EFU_PREFIX", source.efu_prefix),
                ("EFU_RELATIVE_PREFIX", source.efu_relative_prefix),
            )
            for prefix_label, value in prefixes:
                if value != value.strip():
                    raise ConfigError(f"{prefix_label} must not have leading or trailing whitespace for {label}")
                if any(ch in value for ch in ("\n", "\r", "\0")):
                    raise ConfigError(f"{prefix_label} must not contain control characters for {label}")

            if not source.plocate_prefix.strip():
                raise ConfigError(f"PLOCATE_PREFIX must not be empty for {label}")
            if self.efu_enabled and not source.efu_relative and not source.efu_prefix.strip():
                raise ConfigError(
                    f"EFU_PREFIX must not be empty for {label} when EFU output is enabled "
                    "and EFU_RELATIVE is false"
                )

            relative_prefix = source.efu_relative_prefix.strip()
            if relative_prefix:
                if not source.efu_relative:
                    raise ConfigError(
                        f"EFU_RELATIVE_PREFIX requires EFU_RELATIVE=true for {label}"
                    )
                if relative_prefix.startswith(("/", "\\")) or ":" in relative_prefix:
                    raise ConfigError(
                        f"EFU_RELATIVE_PREFIX must be a relative Windows path for {label}, "
                        f"got {source.efu_relative_prefix!r}"
                    )

            normalized_exclude_paths = normalize_exclude_paths(source.exclude_paths)
            validated_exclude_paths[key] = normalized_exclude_paths

        output = self.output_dir.resolve()
        if self.output_dir.exists() and not self.output_dir.is_dir():
            raise ConfigError(f"output path exists and is not a directory: {self.output_dir}")
        for source, key in zip(sources, keys):
            source_root = source.source_dir.resolve()
            if output.is_relative_to(source_root) and output != source_root:
                rel_output = output.relative_to(source_root).as_posix()
                if not is_path_excluded(rel_output, validated_exclude_paths[key]):
                    raise ConfigError(
                        f"output directory {self.output_dir} is inside source directory "
                        f"{source.source_dir}; add {rel_output!r} to EXCLUDE_PATHS to allow it"
                    )

        if self.interval_seconds <= 0:
            raise ConfigError("interval must be greater than zero")
        if self.publish_delay_seconds <= 0:
            raise ConfigError("publish delay must be greater than zero")

        names = [
            ("PLOCATE_NAME", self.plocate_name),
            ("EFU_NAME", self.efu_name),
            ("CATALOG_NAME", self.catalog_name),
        ]
        for label, name in names:
            if not name or not name.strip() or name != name.strip() or name in {".", ".."} or "/" in name or "\\" in name:
                raise ConfigError(f"{label} must be a plain file name, got {name!r}")
            if name == ".nas-file-indexer.lock" or name.startswith(".nas-file-indexer-"):
                raise ConfigError(f"{label} conflicts with an internal indexer artifact: {name!r}")
            if any(ord(ch) < 32 or ord(ch) == 127 for ch in name):
                raise ConfigError(f"{label} must not contain control characters, got {name!r}")

        if self.efu_enabled and self.efu_name == self.plocate_name:
            raise ConfigError("EFU_NAME and PLOCATE_NAME must be different")
        if self.catalog_name in {self.plocate_name, self.efu_name}:
            raise ConfigError("CATALOG_NAME must differ from output file names")
        if not self.plocate_build or not self.plocate_build.strip():
            raise ConfigError("PLOCATE_BUILD must not be empty")

    def output_is_source_root(self, source: Source | None = None) -> bool:
        """Return True when a source root and OUTPUT_DIR point to the same directory."""
        selected = source or self.get_sources()[0]
        try:
            if selected.source_dir.resolve() == self.output_dir.resolve():
                return True
            if selected.source_dir.exists() and self.output_dir.exists():
                return os.path.samefile(selected.source_dir, self.output_dir)
        except OSError:
            return False
        return False

    def effective_exclude_paths(self, source: Source | None = None) -> tuple[str, ...]:
        """Return configured exclude paths plus tool artifacts when output is in source root."""
        selected = source or self.get_sources()[0]
        paths = list(normalize_exclude_paths(selected.exclude_paths))
        if self.output_is_source_root(selected):
            artifacts = [
                self.plocate_name,
                self.efu_name,
                self.catalog_name,
                self.catalog_name + "-journal",
                self.catalog_name + "-wal",
                self.catalog_name + "-shm",
                ".nas-file-indexer.lock",
            ]
            for name in artifacts:
                if name not in paths:
                    paths.append(name)
        return tuple(paths)

    def effective_excludes(self, source: Source | None = None) -> tuple[str, ...]:
        selected = source or self.get_sources()[0]
        if self.output_is_source_root(selected):
            return tuple(selected.excludes) + (".nas-file-indexer-*",)
        return tuple(selected.excludes)


_TOML_TOP_LEVEL_KEYS = {
    "output_dir",
    "efu_enabled",
    "plocate_name",
    "efu_name",
    "plocate_build",
    "incremental",
    "interval",
    "publish_delay",
    "catalog_name",
    "sources",
}
_TOML_SOURCE_KEYS = {
    "name",
    "source",
    "plocate_prefix",
    "efu_prefix",
    "efu_relative",
    "efu_relative_prefix",
    "excludes",
    "exclude_paths",
}


def _toml_string(value: Any, label: str) -> str:
    if not isinstance(value, str):
        raise ConfigError(f"{label} must be a string")
    return value


def _toml_bool(value: Any, label: str) -> bool:
    if not isinstance(value, bool):
        raise ConfigError(f"{label} must be true or false")
    return value


def _toml_string_list(value: Any, label: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ConfigError(f"{label} must be an array of strings")
    return tuple(value)


def _toml_duration(value: Any, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise ConfigError(f"{label} must be a duration string (e.g. \"30m\", \"24h\") or number of seconds")
    try:
        return parse_duration(value)
    except ConfigError as exc:
        raise ConfigError(f"{label}: {exc}") from exc


def _check_unknown_keys(mapping: Mapping[str, Any], allowed: set[str], label: str) -> None:
    unknown = sorted(set(mapping) - allowed)
    if unknown:
        raise ConfigError(f"unknown key(s) in {label}: {', '.join(unknown)}")


def load_config_file(path: str | os.PathLike[str]) -> Config:
    """Load a TOML configuration file with one or more ``[[sources]]`` tables."""
    config_path = Path(path)
    try:
        with config_path.open("rb") as stream:
            data = tomllib.load(stream)
    except OSError as exc:
        raise ConfigError(f"cannot read config file {config_path}: {exc}") from exc
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
        raise ConfigError(f"invalid TOML in {config_path}: {exc}") from exc

    _check_unknown_keys(data, _TOML_TOP_LEVEL_KEYS, "config file")

    raw_sources = data.get("sources")
    if not isinstance(raw_sources, list) or not raw_sources:
        raise ConfigError(
            "config file must contain at least one [[sources]] table"
        )

    output_text = _toml_string(data.get("output_dir", DEFAULT_OUTPUT_DIR), "output_dir")
    if not output_text.strip():
        raise ConfigError("output_dir must not be empty")
    if output_text != output_text.strip():
        raise ConfigError("output_dir must not have leading or trailing whitespace")
    output_dir = Path(output_text)
    efu_enabled = _toml_bool(data.get("efu_enabled", True), "efu_enabled")
    plocate_name = _toml_string(data.get("plocate_name", "plocate.db"), "plocate_name")
    efu_name = _toml_string(data.get("efu_name", "files.efu"), "efu_name")
    catalog_name = _toml_string(data.get("catalog_name", "catalog.sqlite3"), "catalog_name")
    plocate_build = _toml_string(data.get("plocate_build", "plocate-build"), "plocate_build")
    incremental = _toml_bool(data.get("incremental", False), "incremental")
    interval_seconds = _toml_duration(data.get("interval", "24h"), "interval")
    publish_delay_seconds = _toml_duration(data.get("publish_delay", "5s"), "publish_delay")

    sources: list[Source] = []
    for index, raw in enumerate(raw_sources, 1):
        label = f"[[sources]] #{index}"
        if not isinstance(raw, dict):
            raise ConfigError(f"{label} must be a TOML table")
        _check_unknown_keys(raw, _TOML_SOURCE_KEYS, label)
        if "source" not in raw:
            raise ConfigError(f"{label} is missing required key 'source'")
        source_text = _toml_string(raw["source"], f"{label}.source")
        if not source_text.strip():
            raise ConfigError(f"{label}.source must not be empty")
        if source_text != source_text.strip():
            raise ConfigError(f"{label}.source must not have leading or trailing whitespace")
        name = _toml_string(raw.get("name", ""), f"{label}.name")
        plocate_prefix = _toml_string(
            raw.get("plocate_prefix", source_text),
            f"{label}.plocate_prefix",
        )
        efu_prefix = _toml_string(
            raw.get("efu_prefix", DEFAULT_EFU_PREFIX),
            f"{label}.efu_prefix",
        )
        efu_relative = _toml_bool(raw.get("efu_relative", False), f"{label}.efu_relative")
        efu_relative_prefix = _toml_string(
            raw.get("efu_relative_prefix", ""),
            f"{label}.efu_relative_prefix",
        )
        excludes = _normalize_source_excludes(
            _toml_string_list(raw.get("excludes", list(DEFAULT_EXCLUDES)), f"{label}.excludes"),
            f"{label}.excludes",
        )
        exclude_paths = _toml_string_list(
            raw.get("exclude_paths", []),
            f"{label}.exclude_paths",
        )
        sources.append(
            Source(
                source_dir=Path(source_text),
                plocate_prefix=plocate_prefix,
                efu_prefix=efu_prefix,
                efu_relative=efu_relative,
                efu_relative_prefix=efu_relative_prefix,
                excludes=excludes,
                exclude_paths=exclude_paths,
                name=name,
            )
        )

    first = sources[0]
    config = Config(
        source_dir=first.source_dir,
        output_dir=output_dir,
        plocate_prefix=first.plocate_prefix,
        efu_enabled=efu_enabled,
        efu_prefix=first.efu_prefix,
        efu_relative=first.efu_relative,
        efu_relative_prefix=first.efu_relative_prefix,
        excludes=first.excludes,
        exclude_paths=first.exclude_paths,
        interval_seconds=interval_seconds,
        plocate_name=plocate_name,
        efu_name=efu_name,
        plocate_build=plocate_build,
        incremental=incremental,
        catalog_name=catalog_name,
        publish_delay_seconds=publish_delay_seconds,
        sources=tuple(sources),
    )
    config.validate()
    return config


def _parse_cli_bool(value: str, label: str) -> bool:
    text = value.strip().lower()
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off"}:
        return False
    raise ConfigError(f"{label} must be true or false, got {value!r}")


def _split_cli_list(value: str) -> tuple[str, ...]:
    return tuple(part.strip() for part in value.split(";") if part.strip())


def parse_root_specs(specs: list[str] | tuple[str, ...]) -> tuple[Source, ...]:
    """Parse repeated ``--root KEY=VALUE,...`` options into sources.

    List values for ``excludes`` and ``exclude_paths`` use ``;`` as separator.
    """
    if not specs:
        raise ConfigError("at least one --root must be provided")
    allowed = {
        "name",
        "source",
        "plocate_prefix",
        "efu_prefix",
        "efu_relative",
        "efu_relative_prefix",
        "excludes",
        "exclude_paths",
    }
    sources: list[Source] = []
    for index, spec in enumerate(specs, 1):
        label = f"--root #{index}"
        if not spec.strip():
            raise ConfigError(f"{label} must not be empty")
        values: dict[str, str] = {}
        for item in spec.split(","):
            if not item.strip():
                raise ConfigError(f"{label} contains an empty component")
            if "=" not in item:
                raise ConfigError(f"{label} component must be KEY=VALUE, got {item!r}")
            raw_key, raw_value = item.split("=", 1)
            key = raw_key.strip()
            if not key:
                raise ConfigError(f"{label} contains an empty key")
            if key not in allowed:
                raise ConfigError(
                    f"{label} has unknown key {key!r}; allowed keys: {', '.join(sorted(allowed))}"
                )
            if key in values:
                raise ConfigError(f"{label} repeats key {key!r}")
            values[key] = raw_value.strip()

        if "source" not in values or not values["source"] or not values["source"].strip():
            raise ConfigError(f"{label} requires source=...")
        source_text = values["source"]
        name = values.get("name", "")
        plocate_prefix = values.get("plocate_prefix", source_text)
        efu_prefix = values.get("efu_prefix", DEFAULT_EFU_PREFIX)
        efu_relative = (
            _parse_cli_bool(values["efu_relative"], f"{label} efu_relative")
            if "efu_relative" in values
            else False
        )
        efu_relative_prefix = values.get("efu_relative_prefix", "")
        if "excludes" in values:
            excludes = _normalize_source_excludes(
                _split_cli_list(values["excludes"]),
                f"{label} excludes",
            )
        else:
            excludes = DEFAULT_EXCLUDES
        exclude_paths = (
            _split_cli_list(values["exclude_paths"])
            if "exclude_paths" in values
            else ()
        )
        sources.append(
            Source(
                source_dir=Path(source_text),
                plocate_prefix=plocate_prefix,
                efu_prefix=efu_prefix,
                efu_relative=efu_relative,
                efu_relative_prefix=efu_relative_prefix,
                excludes=excludes,
                exclude_paths=exclude_paths,
                name=name,
            )
        )
    return tuple(sources)
