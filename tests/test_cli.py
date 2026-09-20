from __future__ import annotations

import json
import sys
import types

import cltrack
from cltrack import cli, model


def _fake_dashboard() -> model.Dashboard:
    return model.Dashboard(generated_at=1_790_000_000.0)


def _install_fake_analysis(monkeypatch):
    module = types.ModuleType("cltrack.analysis")
    module.build_dashboard = lambda conn, cfg: _fake_dashboard()
    monkeypatch.setitem(sys.modules, "cltrack.analysis", module)
    monkeypatch.setattr(cltrack, "analysis", module, raising=False)


def _set_test_env(monkeypatch, tmp_path):
    monkeypatch.setenv("CLTRACK_DB", str(tmp_path / "db.sqlite"))
    monkeypatch.setenv("CLTRACK_PROJECTS_DIR", str(tmp_path / "projects"))
    monkeypatch.setenv("CLTRACK_CONFIG", str(tmp_path / "missing-config.toml"))


def test_value_empty_store_exits_zero_and_is_honest(monkeypatch, tmp_path, capsys):
    _set_test_env(monkeypatch, tmp_path)
    _install_fake_analysis(monkeypatch)

    assert cli.main(["value"]) == 0
    output = capsys.readouterr().out
    assert "no current utilization samples" in output
    assert "no capacity estimate yet" in output


def test_value_json_is_parseable(monkeypatch, tmp_path, capsys):
    _set_test_env(monkeypatch, tmp_path)
    _install_fake_analysis(monkeypatch)

    assert cli.main(["value", "--json", "--no-ingest"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["generated_at"] == 1_790_000_000.0
    assert payload["now"] == []


def test_value_html_writes_path(monkeypatch, tmp_path, capsys):
    _set_test_env(monkeypatch, tmp_path)
    _install_fake_analysis(monkeypatch)
    target = tmp_path / "nested" / "value.html"

    assert cli.main(["value", "--html", str(target), "--no-ingest"]) == 0
    output = capsys.readouterr().out
    assert str(target) in output
    assert target.is_file()
    assert "<html" in target.read_text()


def test_open_failure_is_best_effort(monkeypatch, tmp_path, capsys):
    _set_test_env(monkeypatch, tmp_path)
    _install_fake_analysis(monkeypatch)

    def fail_open(_url):
        raise RuntimeError("headless")

    monkeypatch.setattr(cli.webbrowser, "open", fail_open)
    target = tmp_path / "value.html"
    assert cli.main(["value", "--html", str(target), "--open", "--no-ingest"]) == 0
    assert str(target) in capsys.readouterr().out
