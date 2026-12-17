from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_EXCLUDES = (".git", ".hg", ".svn")
DEFAULT_EFU_PREFIX = r"\\server\share"


class ConfigError(ValueError):
    """Invalid indexer configuration."""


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
    excludes: tuple[str, ...] = field(default_factory=lambda: DEFAULT_EXCLUDES)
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

        output = self.output_dir.resolve()
        if output == source or output.is_relative_to(source):
            raise ConfigError(
                f"output directory {self.output_dir} must not be inside source directory {self.source_dir}"
            )
        if self.output_dir.exists() and not self.output_dir.is_dir():
            raise ConfigError(f"output path exists and is not a directory: {self.output_dir}")

        if not self.plocate_prefix.strip():
            raise ConfigError("PLOCATE_PREFIX must not be empty")
        if self.efu_enabled and not self.efu_relative and not self.efu_prefix.strip():
            raise ConfigError("EFU_PREFIX must not be empty when EFU output is enabled and EFU_RELATIVE is false")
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
