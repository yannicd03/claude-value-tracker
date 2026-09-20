"""Tests for local configuration loading.

The point of this module is that nothing account-specific is ever committed, so
these tests assert the *absence* of personal defaults as much as the presence of
correct parsing.
"""

from __future__ import annotations

import textwrap
from pathlib import Path

import pytest

from cltrack import config

TEMPLATE = Path(__file__).resolve().parents[1] / "config.example.toml"


def _write(tmp_path: Path, body: str) -> Path:
    p = tmp_path / "config.toml"
    p.write_text(textwrap.dedent(body))
    return p


def test_missing_config_is_not_an_error(monkeypatch, tmp_path):
    monkeypatch.setenv("CLTRACK_CONFIG", str(tmp_path / "absent.toml"))
    cfg = config.load()
    assert cfg.has_plan_cost is False
    assert cfg.plan.amount is None
    assert cfg.min_interval_seconds == config.DEFAULT_MIN_INTERVAL_SECONDS


def test_no_personal_defaults_anywhere():
    """A fresh install must not carry anyone's plan or price."""
    cfg = config.load(Path("/nonexistent/config.toml"))
    assert (cfg.plan.name, cfg.plan.amount, cfg.plan.currency) == (None, None, None)


def test_loads_plan_and_sampling(tmp_path):
    path = _write(
        tmp_path,
        """
        [plan]
        name = "Example Tier"
        amount = 42.5
        currency = "EUR"
        effective_from = "2026-01-01"
        usd_per_unit = 1.1
        fx_as_of = "2026-09-21"

        [sampling]
        min_interval_seconds = 120
        """,
    )
    cfg = config.load(path)
    assert cfg.plan.name == "Example Tier"
    assert cfg.has_plan_cost
    assert cfg.min_interval_seconds == 120.0
    assert cfg.plan.amount_usd() == pytest.approx(46.75)


def test_usd_plan_needs_no_rate(tmp_path):
    path = _write(tmp_path, '[plan]\namount = 100.0\ncurrency = "USD"\n')
    assert config.load(path).plan.amount_usd() == pytest.approx(100.0)


def test_non_usd_without_rate_returns_none_rather_than_guessing(tmp_path):
    """A wrong FX rate silently distorts every historical value multiple, so an
    unknown rate must surface as unknown."""
    path = _write(tmp_path, '[plan]\namount = 100.0\ncurrency = "EUR"\n')
    cfg = config.load(path)
    assert cfg.has_plan_cost is True
    assert cfg.plan.amount_usd() is None


def test_path_overrides_expand_user(tmp_path):
    path = _write(
        tmp_path,
        """
        [paths]
        db = "~/somewhere/db.sqlite"
        projects_dir = "~/.claude/projects"
        """,
    )
    cfg = config.load(path)
    assert cfg.db_path == Path.home() / "somewhere" / "db.sqlite"
    assert cfg.projects_dir == Path.home() / ".claude" / "projects"


def test_malformed_toml_raises_config_error(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text("[plan\nname = ")
    with pytest.raises(config.ConfigError):
        config.load(path)


def test_bad_interval_raises_config_error(tmp_path):
    path = _write(tmp_path, '[sampling]\nmin_interval_seconds = "soon"\n')
    with pytest.raises(config.ConfigError):
        config.load(path)


def test_env_var_takes_precedence(monkeypatch, tmp_path):
    chosen = _write(tmp_path, '[plan]\nname = "Chosen"\n')
    monkeypatch.setenv("CLTRACK_CONFIG", str(chosen))
    assert config.load().plan.name == "Chosen"
    assert config.config_search_paths()[0] == chosen


def test_template_exists_and_parses():
    """The committed template must be a valid, loadable config."""
    assert TEMPLATE.is_file(), "config.example.toml must be committed"
    cfg = config.load(TEMPLATE)
    assert cfg.min_interval_seconds == 300.0
    assert cfg.plan.currency  # template demonstrates the shape


def test_template_default_interval_avoids_competing_pollers():
    """300 s, not 60 s: the usage endpoint rate-limits its callers and a
    status-line monitor on the same account may already poll it every ~60 s."""
    assert config.DEFAULT_MIN_INTERVAL_SECONDS == 300.0
