"""Local configuration.

Everything account-specific lives in a config file that is **never committed**:
the plan name, what it costs, the currency, and any path overrides. The repo
ships `config.example.toml` as a template; a real config is created by copying
it. Nothing in this module has a personal default.

Resolution order (first hit wins):

1. ``$CLTRACK_CONFIG`` - explicit path.
2. ``$XDG_CONFIG_HOME/claude-value-tracker/config.toml``
   (default ``~/.config/claude-value-tracker/config.toml``).
3. ``./config.toml`` next to the repo, for a self-contained checkout.

A missing config is not an error: everything except the value report works off
defaults. The value report needs a plan cost, and says so plainly rather than
inventing one.
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass
from pathlib import Path

CONFIG_FILENAME = "config.toml"
APP_DIR = "claude-value-tracker"

DEFAULT_MIN_INTERVAL_SECONDS = 300.0


class ConfigError(Exception):
    """Raised when a config file exists but cannot be used."""


@dataclass(frozen=True)
class PlanCost:
    """What the subscription costs. No endpoint exposes this."""

    name: str | None = None
    amount: float | None = None
    currency: str | None = None
    effective_from: str | None = None
    usd_per_unit: float | None = None
    fx_as_of: str | None = None

    @property
    def is_complete(self) -> bool:
        return self.amount is not None and bool(self.currency)

    def amount_usd(self) -> float | None:
        """Cost in USD, since list prices are USD.

        Returns None when the rate is unknown - the caller reports the gap
        rather than guessing, because a wrong rate silently distorts every
        historical value multiple.
        """
        if self.amount is None:
            return None
        if (self.currency or "").upper() == "USD":
            return self.amount
        if self.usd_per_unit is None:
            return None
        return self.amount * self.usd_per_unit


@dataclass(frozen=True)
class Config:
    plan: PlanCost
    min_interval_seconds: float = DEFAULT_MIN_INTERVAL_SECONDS
    db_path: Path | None = None
    projects_dir: Path | None = None
    source: Path | None = None

    @property
    def has_plan_cost(self) -> bool:
        return self.plan.is_complete


def config_search_paths() -> list[Path]:
    paths: list[Path] = []
    explicit = os.environ.get("CLTRACK_CONFIG")
    if explicit:
        paths.append(Path(explicit).expanduser())
    base = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    paths.append(base / APP_DIR / CONFIG_FILENAME)
    paths.append(Path(__file__).resolve().parents[2] / CONFIG_FILENAME)
    return paths


def find_config() -> Path | None:
    """Locate the config file, or None.

    An explicit ``$CLTRACK_CONFIG`` is **authoritative**: if it is set and the
    file is absent, the result is None rather than a silent fall-through to
    another config. Pointing at a missing file and quietly getting somebody
    else's settings is worse than getting defaults.
    """
    explicit = os.environ.get("CLTRACK_CONFIG")
    if explicit:
        candidate = Path(explicit).expanduser()
        return candidate if candidate.is_file() else None

    for candidate in config_search_paths():
        if candidate.is_file():
            return candidate
    return None


def _as_path(value: object) -> Path | None:
    if isinstance(value, str) and value.strip():
        return Path(value).expanduser()
    return None


def load(path: Path | str | None = None) -> Config:
    """Load config, falling back to impersonal defaults when absent."""
    source = Path(path).expanduser() if path is not None else find_config()
    if source is None or not source.is_file():
        return Config(plan=PlanCost())

    try:
        with source.open("rb") as handle:
            data = tomllib.load(handle)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"could not read config at {source}: {exc}") from exc

    plan_table = data.get("plan") or {}
    sampling = data.get("sampling") or {}
    paths = data.get("paths") or {}

    interval = sampling.get("min_interval_seconds", DEFAULT_MIN_INTERVAL_SECONDS)
    try:
        interval = float(interval)
    except (TypeError, ValueError) as exc:
        raise ConfigError(
            f"sampling.min_interval_seconds must be a number, got {interval!r}"
        ) from exc

    return Config(
        plan=PlanCost(
            name=plan_table.get("name"),
            amount=plan_table.get("amount"),
            currency=plan_table.get("currency"),
            effective_from=plan_table.get("effective_from"),
            usd_per_unit=plan_table.get("usd_per_unit"),
            fx_as_of=plan_table.get("fx_as_of"),
        ),
        min_interval_seconds=interval,
        db_path=_as_path(paths.get("db")),
        projects_dir=_as_path(paths.get("projects_dir")),
        source=source,
    )
