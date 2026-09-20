#!/usr/bin/env python3
"""Claude Code hook entry point for low-overhead utilization sampling."""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path


def _add_src_to_path() -> None:
    if __package__ in (None, ""):
        src = Path(__file__).resolve().parents[1] / "src"
        if str(src) not in sys.path:
            sys.path.insert(0, str(src))


def _lock_path(db_path: Path) -> Path:
    return Path(f"{db_path}.lock")


def _warn_unknown(prefix: str, unknown_keys: list[str]) -> None:
    if unknown_keys:
        print(f"cltrack: unknown {prefix} key(s): {', '.join(unknown_keys)}", file=sys.stderr)


def main() -> int:
    """Run the hook and turn every failure into a successful hook exit."""

    try:
        if "--diagnose" in sys.argv[1:]:
            _add_src_to_path()
            from cltrack import gauge

            print(gauge.diagnose(), file=sys.stderr)
            return 0

        raw_stdin = sys.stdin.read()
        payload = json.loads(raw_stdin)
        if not isinstance(payload, dict):
            return 0

        _add_src_to_path()
        from cltrack import gauge, store

        db_path = store.default_db_path()
        lock_path = _lock_path(db_path)
        lock_path.parent.mkdir(parents=True, exist_ok=True)

        import fcntl

        with lock_path.open("a+") as lock_handle:
            try:
                fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                return 0

            conn = None
            try:
                conn = store.connect()
                now = time.time()

                rate_limits = payload.get("rate_limits")
                if isinstance(rate_limits, dict):
                    parsed_statusline = gauge.parse_statusline_stdin(rate_limits)
                    gauge.record(
                        conn,
                        parsed_statusline.readings,
                        raw_payload=rate_limits,
                        ts=now,
                        source="statusline",
                    )
                    _warn_unknown("statusline", parsed_statusline.unknown_keys)

                oauth_result = gauge.sample(conn, now=now)
                if oauth_result is not None:
                    _warn_unknown("usage", oauth_result.unknown_keys)
            finally:
                if conn is not None:
                    conn.close()
    except BaseException:
        # A hook is an observer.  Credential, network, parse, SQLite, and
        # unexpected runtime failures must never affect the Claude session.
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
