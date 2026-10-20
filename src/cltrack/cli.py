"""Command-line entry point for ``cltrack``."""

from __future__ import annotations

import argparse
import json
import os
import sys
import webbrowser
from dataclasses import asdict
from pathlib import Path
from typing import Any, Sequence

from . import config, ingest, report, store


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="cltrack",
        description="Track Claude usage value and undisclosed limit capacity.",
    )
    subparsers = parser.add_subparsers(dest="command")
    parser.set_defaults(command="value")

    value = subparsers.add_parser(
        "value",
        help="render the dedicated value dashboard (the default)",
    )
    value.add_argument(
        "--html",
        nargs="?",
        const="",
        metavar="PATH",
        help="write a standalone HTML dashboard (default: the user cache dir)",
    )
    value.add_argument(
        "--open",
        action="store_true",
        help="open the generated HTML dashboard in the default browser",
    )
    value.add_argument(
        "--period",
        choices=("7d", "30d", "all"),
        default="7d",
        help="value-report window",
    )
    value.add_argument(
        "--json",
        action="store_true",
        help="write the dashboard as JSON",
    )
    value.add_argument(
        "--no-ingest",
        action="store_true",
        help="skip the incremental transcript scan before rendering",
    )

    forecast = subparsers.add_parser(
        "forecast",
        help="project live limit windows to their reset (no scan unless --ingest)",
    )
    forecast.add_argument(
        "--json",
        action="store_true",
        help="write the forecast as JSON",
    )
    forecast.add_argument(
        "--capacity",
        action="store_true",
        help="include the capacity estimate per window (slower)",
    )
    forecast.add_argument(
        "--history",
        type=int,
        default=6,
        metavar="N",
        help="completed windows to include as ghosts (default: 6)",
    )
    forecast.add_argument(
        "--ingest",
        action="store_true",
        help="run the incremental transcript scan before forecasting",
    )

    subparsers.add_parser("ingest", help="scan transcripts into the ledger")
    subparsers.add_parser("sample", help="take one utilization gauge sample")
    subparsers.add_parser("diagnose", help="show sampler health and configuration")
    return parser


def _normalise_argv(argv: Sequence[str] | None) -> list[str]:
    values = list(sys.argv[1:] if argv is None else argv)
    if not values or values[0].startswith("-"):
        return ["value", *values]
    return values


def _load_config() -> config.Config:
    return config.load()


def _connect(cfg: config.Config):
    return store.connect(cfg.db_path)


def _projects_root(cfg: config.Config) -> Path | None:
    if cfg.projects_dir is not None:
        return cfg.projects_dir
    configured = os.environ.get("CLTRACK_PROJECTS_DIR")
    return Path(configured).expanduser() if configured else None


def _default_html_path() -> Path:
    cache_home = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache"))
    return cache_home / "claude-value-tracker" / "value.html"


def _html_path(value: str | None) -> Path:
    if value is None or value == "":
        return _default_html_path()
    return Path(value).expanduser()


def _set_period_environment(period: str) -> tuple[str | None, bool]:
    """Expose the CLI window to the analysis worker without changing its API."""

    prior = os.environ.get("CLTRACK_PERIOD")
    os.environ["CLTRACK_PERIOD"] = period
    return prior, prior is not None


def _restore_period_environment(prior: str | None, was_set: bool) -> None:
    if was_set:
        assert prior is not None
        os.environ["CLTRACK_PERIOD"] = prior
    else:
        os.environ.pop("CLTRACK_PERIOD", None)


def _build_dashboard(conn: Any, cfg: config.Config, period: str):
    """Build a dashboard while keeping analysis out of module import time."""

    # Another worker owns analysis.py.  Keep this import local so report and
    # CLI tests can run while that module is being edited.
    from . import analysis

    prior, was_set = _set_period_environment(period)
    try:
        return analysis.build_dashboard(conn, cfg)
    finally:
        _restore_period_environment(prior, was_set)


def _run_value(args: argparse.Namespace) -> int:
    cfg = _load_config()
    conn = _connect(cfg)
    try:
        if not args.no_ingest:
            ingest.scan(conn, roots=_projects_root(cfg))
        dashboard = _build_dashboard(conn, cfg, args.period)

        if args.json:
            sys.stdout.write(
                json.dumps(
                    report.dashboard_to_dict(dashboard),
                    ensure_ascii=False,
                    sort_keys=True,
                )
                + "\n"
            )
            return 0

        if args.html is not None or args.open:
            path = _html_path(args.html)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(report.render_html(dashboard), encoding="utf-8")
            sys.stdout.write(f"{path}\n")
            if args.open:
                try:
                    webbrowser.open(path.resolve().as_uri())
                except Exception:
                    # Opening a browser is an optional convenience.  A
                    # headless environment must not turn a successful render
                    # into a failed command.
                    pass
            return 0

        sys.stdout.write(report.render_terminal(dashboard))
        return 0
    finally:
        conn.close()


def _run_forecast(args: argparse.Namespace) -> int:
    from . import forecast

    cfg = _load_config()
    conn = _connect(cfg)
    try:
        if args.ingest:
            ingest.scan(conn, roots=_projects_root(cfg))
        result = forecast.build_forecast(
            conn,
            cfg,
            history=args.history,
            with_capacity=args.capacity,
        )
        if args.json:
            sys.stdout.write(
                json.dumps(
                    forecast.forecast_to_dict(result),
                    ensure_ascii=False,
                    sort_keys=True,
                )
                + "\n"
            )
            return 0
        sys.stdout.write(forecast.render_lines(result))
        return 0
    finally:
        conn.close()


def _run_ingest() -> int:
    cfg = _load_config()
    conn = _connect(cfg)
    try:
        stats = ingest.scan(conn, roots=_projects_root(cfg))
        values = asdict(stats)
        unknown = values.get("unknown_models")
        if isinstance(unknown, set):
            values["unknown_models"] = sorted(unknown)
        rendered = ", ".join(f"{key}={values[key]}" for key in values)
        sys.stdout.write(f"ingest: {rendered}\n")
        return 0
    finally:
        conn.close()


def _run_sample() -> int:
    # gauge imports credentials and network helpers, so keep it off the common
    # value/report import path.
    from . import gauge

    cfg = _load_config()
    conn = _connect(cfg)
    try:
        result = gauge.sample(conn, min_interval=cfg.min_interval_seconds)
        if result is None:
            sys.stdout.write("sample skipped (interval or backoff gate)\n")
        else:
            sys.stdout.write(
                f"sampled {len(result.readings)} readings at {result.ts:.3f}"
            )
            if result.unknown_keys:
                sys.stdout.write(f"; unknown keys={','.join(result.unknown_keys)}")
            sys.stdout.write("\n")
        return 0
    finally:
        conn.close()


def _run_diagnose() -> int:
    cfg = _load_config()
    db_path = cfg.db_path or store.default_db_path()
    projects = _projects_root(cfg) or (Path.home() / ".claude" / "projects")
    plan = cfg.plan.name or "not configured"
    source = str(cfg.source) if cfg.source is not None else "defaults (no config file)"
    sys.stdout.write(f"config: {source}\n")
    sys.stdout.write(f"db: {db_path}\n")
    sys.stdout.write(f"projects: {projects}\n")
    sys.stdout.write(f"plan: {plan}\n")

    conn = _connect(cfg)
    try:
        total = conn.execute("SELECT COUNT(*) FROM sampler_health").fetchone()[0]
        success = conn.execute(
            "SELECT ts FROM sampler_health WHERE ok = 1 ORDER BY ts DESC LIMIT 1"
        ).fetchone()
        failure = conn.execute(
            """
            SELECT ts, error_kind, detail
            FROM sampler_health
            WHERE ok = 0
            ORDER BY ts DESC
            LIMIT 1
            """
        ).fetchone()
        consecutive = 0
        for row in conn.execute("SELECT ok FROM sampler_health ORDER BY ts DESC"):
            if int(row[0]):
                break
            consecutive += 1
        if success is None:
            last_success = "never"
        else:
            last_success = report._timestamp(success[0])
        health = (
            f"samples={total}; consecutive_failures={consecutive}; "
            f"last_success={last_success}"
        )
        if failure is not None:
            detail = failure[2] or ""
            health += f"; last_error={failure[1] or 'error'}"
            if detail:
                health += f": {detail}"
        sys.stdout.write(f"sampler: {health}\n")
        return 0
    finally:
        conn.close()


def main(argv: Sequence[str] | None = None) -> int:
    """Run the CLI and return a process exit code."""

    args = _parser().parse_args(_normalise_argv(argv))
    try:
        if args.command == "value":
            return _run_value(args)
        if args.command == "forecast":
            return _run_forecast(args)
        if args.command == "ingest":
            return _run_ingest()
        if args.command == "sample":
            return _run_sample()
        if args.command == "diagnose":
            return _run_diagnose()
        raise RuntimeError(f"unknown command: {args.command}")
    except Exception as exc:
        sys.stderr.write(f"cltrack: {exc}\n")
        return 1


__all__ = ["main"]


if __name__ == "__main__":  # pragma: no cover - exercised via `python -m cltrack.cli`
    # Without this, `python -m cltrack.cli value` imports the module, defines
    # main(), and exits 0 having printed nothing - a silent no-op, and exactly
    # the fallback path commands/value.md tells Claude to use when uv is absent.
    sys.exit(main())
