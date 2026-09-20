"""Incrementally ingest Claude Code transcript JSONL files into SQLite."""

from __future__ import annotations

import json
import os
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Iterator

from . import store
from .pricing import PRICES, normalise_model


@dataclass
class IngestStats:
    """Counters and observations produced by :func:`scan`."""

    files_seen: int = 0
    files_changed: int = 0
    lines_read: int = 0
    malformed_lines: int = 0
    requests_inserted: int = 0
    requests_duplicate: int = 0
    rejections_inserted: int = 0
    cache_breakdown_mismatches: int = 0
    unknown_models: set[str] = field(default_factory=set)


def scan(
    conn: sqlite3.Connection,
    roots: str | os.PathLike[str] | Iterable[str | os.PathLike[str]] | None = None,
    *,
    now: float | None = None,
) -> IngestStats:
    """Scan transcript files and append their observations to ``conn``.

    Transcript files are append-only.  Each file has a bookmark in
    ``ingest_state``; only complete JSONL records after that bookmark are read
    on subsequent scans.  ``now`` is accepted for callers that use a common
    scan interface; ingest itself has no time-based filtering.
    """

    del now
    stats = IngestStats()
    state = _load_ingest_state(conn)

    try:
        for root, path in _iter_transcript_files(roots):
            stats.files_seen += 1
            path_key = str(path)

            try:
                file_stat = path.stat()
            except OSError:
                continue

            prior = state.get(path_key)
            offset, needs_scan = _scan_plan(file_stat, prior)
            if not needs_scan:
                continue

            stats.files_changed += 1
            boundary = _read_file(
                conn,
                path,
                root,
                offset,
                stats,
            )
            if boundary is None:
                continue

            try:
                final_stat = path.stat()
            except OSError:
                continue

            # A replacement during the read must be revisited from the start
            # on the next pass.  Likewise, never store an offset beyond a
            # concurrent truncation.
            if final_stat.st_ino != file_stat.st_ino or final_stat.st_size < boundary:
                boundary = 0

            conn.execute(
                """
                INSERT INTO ingest_state (path, inode, size, mtime, byte_offset)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(path) DO UPDATE SET
                    inode = excluded.inode,
                    size = excluded.size,
                    mtime = excluded.mtime,
                    byte_offset = excluded.byte_offset
                """,
                (
                    path_key,
                    final_stat.st_ino,
                    final_stat.st_size,
                    final_stat.st_mtime,
                    boundary,
                ),
            )

        conn.commit()
    except Exception:
        conn.rollback()
        raise

    return stats


def _normalise_roots(
    roots: str | os.PathLike[str] | Iterable[str | os.PathLike[str]] | None,
) -> list[Path]:
    if roots is None:
        configured = os.environ.get("CLTRACK_PROJECTS_DIR")
        roots = configured if configured else Path.home() / ".claude" / "projects"

    if isinstance(roots, (str, os.PathLike)):
        values: Iterable[str | os.PathLike[str]] = (roots,)
    else:
        values = roots

    result: list[Path] = []
    for value in values:
        result.append(Path(value).expanduser().resolve())
    return result


def _iter_transcript_files(
    roots: str | os.PathLike[str] | Iterable[str | os.PathLike[str]] | None,
) -> Iterator[tuple[Path, Path]]:
    seen: set[Path] = set()
    for root in _normalise_roots(roots):
        if root.is_file():
            if root.suffix == ".jsonl" and root not in seen:
                seen.add(root)
                yield root.parent, root
            continue
        if not root.is_dir():
            continue

        for directory, dirnames, filenames in os.walk(root):
            dirnames.sort()
            for filename in sorted(filenames):
                if not filename.endswith(".jsonl"):
                    continue
                path = (Path(directory) / filename).resolve()
                if path in seen:
                    continue
                seen.add(path)
                yield root, path


def _load_ingest_state(conn: sqlite3.Connection) -> dict[str, tuple[Any, ...]]:
    rows = conn.execute(
        "SELECT path, inode, size, mtime, byte_offset FROM ingest_state"
    ).fetchall()
    return {str(row[0]): tuple(row[1:]) for row in rows}


def _scan_plan(
    file_stat: os.stat_result,
    prior: tuple[Any, ...] | None,
) -> tuple[int, bool]:
    if prior is None:
        return 0, True

    prior_inode, prior_size, prior_mtime, prior_offset = prior
    current_size = int(file_stat.st_size)
    current_mtime = float(file_stat.st_mtime)

    replaced = (
        prior_inode != file_stat.st_ino
        or current_size < int(prior_size)
        or (current_size == int(prior_size) and current_mtime != float(prior_mtime))
    )
    if replaced:
        return 0, True

    offset = int(prior_offset)
    if offset < 0 or offset > current_size:
        return 0, True

    # An unterminated line leaves the bookmark before the current EOF.  It
    # needs to be revisited even when the file's stat information is unchanged.
    changed = (
        current_size != int(prior_size)
        or current_mtime != float(prior_mtime)
        or offset < current_size
    )
    return offset, changed


def _read_file(
    conn: sqlite3.Connection,
    path: Path,
    root: Path,
    offset: int,
    stats: IngestStats,
) -> int | None:
    boundary = offset
    position = offset

    try:
        with path.open("rb") as handle:
            handle.seek(offset)
            while True:
                raw_line = handle.readline()
                if not raw_line:
                    break

                position += len(raw_line)
                complete_line = raw_line.endswith(b"\n")
                try:
                    record = json.loads(raw_line)
                except (json.JSONDecodeError, UnicodeDecodeError):
                    # A final line without a newline may be a record that is
                    # still being written.  Keep the bookmark before it so a
                    # later append can complete and ingest it.
                    if not complete_line:
                        break
                    stats.lines_read += 1
                    stats.malformed_lines += 1
                    boundary = position
                    continue

                stats.lines_read += 1
                _process_record(conn, record, path, root, stats)
                boundary = position
    except OSError:
        return None

    return boundary


def _process_record(
    conn: sqlite3.Connection,
    record: Any,
    path: Path,
    root: Path,
    stats: IngestStats,
) -> None:
    if not isinstance(record, dict):
        return

    timestamp = _parse_timestamp(record.get("timestamp"))
    if timestamp is not None:
        for quota_limits in _rejected_quota_limits(record):
            _insert_rejection(
                conn,
                timestamp,
                quota_limits,
                str(path),
                stats,
            )

    if record.get("type") != "assistant":
        return

    message = record.get("message")
    if not isinstance(message, dict):
        return
    usage = message.get("usage")
    if not isinstance(usage, dict):
        return

    request_id = record.get("requestId")
    if request_id is None or request_id == "":
        request_id = record.get("uuid")
    if request_id is None or request_id == "":
        return
    if not isinstance(request_id, str):
        request_id = str(request_id)

    if timestamp is None:
        return

    # Empty string, never None: a NULL here would defeat the (request_id,
    # message_id) dedup key, because NULL != NULL in SQLite.  See store.py.
    message_id = message.get("id")
    if message_id is None:
        message_id = ""
    elif not isinstance(message_id, str):
        message_id = str(message_id)

    model = message.get("model")
    if model is None:
        model = ""
    elif not isinstance(model, str):
        model = str(model)
    if model and _is_unknown_model(model):
        stats.unknown_models.add(model)

    cache_creation = usage.get("cache_creation")
    total_cache_write = _token_count(usage.get("cache_creation_input_tokens"))
    if isinstance(cache_creation, dict):
        cache_write_5m = _token_count(
            cache_creation.get("ephemeral_5m_input_tokens")
        )
        cache_write_1h = _token_count(
            cache_creation.get("ephemeral_1h_input_tokens")
        )
        if cache_write_5m + cache_write_1h != total_cache_write:
            stats.cache_breakdown_mismatches += 1
    else:
        cache_write_5m = total_cache_write
        cache_write_1h = 0

    values = (
        request_id,
        message_id,
        timestamp,
        model,
        record.get("sessionId"),
        _project_name(path, root, record.get("cwd")),
        int(bool(record.get("isSidechain"))),
        int(_is_subagent(path, root)),
        _token_count(usage.get("input_tokens")),
        cache_write_5m,
        cache_write_1h,
        _token_count(usage.get("cache_read_input_tokens")),
        _token_count(usage.get("output_tokens")),
        usage.get("service_tier"),
        usage.get("speed"),
        record.get("effort"),
        record.get("version"),
        str(path),
    )
    cursor = conn.execute(
        """
        INSERT OR IGNORE INTO requests (
            request_id, message_id, ts, model, session_id, project,
            is_sidechain, is_subagent, input, cache_write_5m, cache_write_1h,
            cache_read, output, service_tier, speed, effort, cc_version, src_file
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        values,
    )
    if cursor.rowcount == 1:
        stats.requests_inserted += 1
    else:
        stats.requests_duplicate += 1


def _rejected_quota_limits(record: dict[str, Any]) -> Iterator[dict[str, Any]]:
    candidates: list[Any] = [record.get("quotaLimits")]
    message = record.get("message")
    if isinstance(message, dict):
        candidates.append(message.get("quotaLimits"))

    for candidate in candidates:
        if isinstance(candidate, dict) and candidate.get("status") == "rejected":
            yield candidate


def _insert_rejection(
    conn: sqlite3.Connection,
    timestamp: float,
    quota_limits: dict[str, Any],
    src_file: str,
    stats: IngestStats,
) -> None:
    kind = quota_limits.get("rateLimitType")
    if kind is None or kind == "":
        return
    if not isinstance(kind, str):
        kind = str(kind)

    resets_at = _parse_timestamp(quota_limits.get("resetsAt"))
    cursor = conn.execute(
        """
        INSERT OR IGNORE INTO rejections (ts, kind, resets_at, src_file)
        VALUES (?, ?, ?, ?)
        """,
        (timestamp, kind, resets_at, src_file),
    )
    if cursor.rowcount == 1:
        stats.rejections_inserted += 1

    raw_json = json.dumps(quota_limits, sort_keys=True, separators=(",", ":"))
    conn.execute(
        """
        INSERT INTO gauge_samples (
            ts, kind, scope_model, percent, resets_at, source, raw_json
        )
        SELECT ?, ?, NULL, 100.0, ?, 'rejection', ?
        WHERE NOT EXISTS (
            SELECT 1
            FROM gauge_samples
            WHERE ts = ? AND kind = ? AND source = 'rejection'
        )
        """,
        (timestamp, kind, resets_at, raw_json, timestamp, kind),
    )


def _parse_timestamp(value: Any) -> float | None:
    try:
        return store.parse_ts(value)
    except (TypeError, ValueError, OverflowError):
        return None


def _token_count(value: Any) -> int:
    if value is None:
        return 0
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return 0


def _is_unknown_model(model: str) -> bool:
    try:
        return normalise_model(model) not in PRICES
    except (AttributeError, TypeError):
        return True


def _project_name(path: Path, root: Path, cwd: Any) -> str:
    if isinstance(cwd, str) and cwd:
        name = Path(cwd).name
        if name:
            return name

    try:
        relative = path.relative_to(root)
    except ValueError:
        return path.parent.name
    return relative.parts[0] if relative.parts else path.parent.name


def _is_subagent(path: Path, root: Path) -> bool:
    try:
        parts = path.relative_to(root).parts[:-1]
    except ValueError:
        parts = path.parts[:-1]
    return "subagents" in parts
