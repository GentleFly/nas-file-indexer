from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_EXCLUDES = (".git", ".hg", ".svn")
DEFAULT_EFU_PREFIX = r"\\server\share"


class ConfigError(ValueError):
    """Invalid indexer configuration."""


def normalize_exclude_paths(paths: tuple[str, ...] | list[str]) -> tuple[str, ...]:
    """Validate and normalize paths relative to SOURCE_DIR."""
    result: list[str] = []
    seen: set[str] = set()
    for raw in paths:
        if raw is None:
            continue
        text = str(raw).strip()
        if not text:
            continue
        if text.startswith("/"):
            raise ConfigError(f"exclude path must be relative to SOURCE_DIR, got {text!r}")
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


def is_path_excluded(rel_path: str, exclude_paths: tuple[str, ...]) -> bool:
    """Return True when rel_path equals or lies below an excluded relative path."""
    for raw in exclude_paths:
        pattern = str(raw).strip("/")
        if pattern and (rel_path == pattern or rel_path.startswith(pattern + "/")):
            return True
    return False


def parse_duration(value: str) -> float:
    """Parse a duration such as 30m, 6h, 24h or 1d into seconds."""
    text = str(value).strip().lower()
    match = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([smhd]?)", text)
    if not match:
        raise ConfigError(
            f"invalid interval {value!r}; expected a number with optional s/m/h/d suffix"
        )
    amount = float(match.group(1))
    unit = match.group(2) or "s"
    multiplier = {"s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0}[unit]
    seconds = amount * multiplier
    if seconds <= 0:
        raise ConfigError("interval must be greater than zero")
    return seconds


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

    def validate(self) -> None:
        source = self.source_dir.resolve()
        if not source.is_dir():
            raise ConfigError(f"source directory does not exist or is not a directory: {self.source_dir}")

        normalized_exclude_paths = normalize_exclude_paths(self.exclude_paths)

        output = self.output_dir.resolve()
        if output.is_relative_to(source) and output != source:
            rel_output = output.relative_to(source).as_posix()
            if not is_path_excluded(rel_output, normalized_exclude_paths):
                raise ConfigError(
                    f"output directory {self.output_dir} is inside source directory "
                    f"{self.source_dir}; add {rel_output!r} to EXCLUDE_PATHS to allow it"
                )
        if self.output_dir.exists() and not self.output_dir.is_dir():
            raise ConfigError(f"output path exists and is not a directory: {self.output_dir}")

        if not self.plocate_prefix.strip():
            raise ConfigError("PLOCATE_PREFIX must not be empty")
        if self.efu_enabled and not self.efu_relative and not self.efu_prefix.strip():
            raise ConfigError("EFU_PREFIX must not be empty when EFU output is enabled and EFU_RELATIVE is false")
        relative_prefix = self.efu_relative_prefix.strip()
        if relative_prefix:
            if not self.efu_relative:
                raise ConfigError("EFU_RELATIVE_PREFIX requires EFU_RELATIVE=true")
            if relative_prefix.startswith(("/", "\\")) or ":" in relative_prefix:
                raise ConfigError(
                    f"EFU_RELATIVE_PREFIX must be a relative Windows path, got {self.efu_relative_prefix!r}"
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
            if not name or name in {".", ".."} or "/" in name or "\\" in name:
                raise ConfigError(f"{label} must be a plain file name, got {name!r}")

        if self.efu_enabled and self.efu_name == self.plocate_name:
            raise ConfigError("EFU_NAME and PLOCATE_NAME must be different")
        if self.catalog_name in {self.plocate_name, self.efu_name}:
            raise ConfigError("CATALOG_NAME must differ from output file names")

    def output_is_source_root(self) -> bool:
        """Return True when SOURCE_DIR and OUTPUT_DIR point to the same directory."""
        try:
            if self.source_dir.resolve() == self.output_dir.resolve():
                return True
            if self.source_dir.exists() and self.output_dir.exists():
                return os.path.samefile(self.source_dir, self.output_dir)
        except OSError:
            return False
        return False

    def effective_exclude_paths(self) -> tuple[str, ...]:
        """Return configured exclude paths plus tool artifacts when outputs live in source root."""
        paths = list(normalize_exclude_paths(self.exclude_paths))
        if self.output_is_source_root():
            artifacts = [
                self.plocate_name,
                self.catalog_name,
                self.catalog_name + "-journal",
                self.catalog_name + "-wal",
                self.catalog_name + "-shm",
                ".nas-file-indexer.lock",
            ]
            if self.efu_enabled:
                artifacts.append(self.efu_name)
            for name in artifacts:
                if name not in paths:
                    paths.append(name)
        return tuple(paths)

    def effective_excludes(self) -> tuple[str, ...]:
        if self.output_is_source_root():
            return tuple(self.excludes) + (".nas-file-indexer-*",)
        return tuple(self.excludes)
