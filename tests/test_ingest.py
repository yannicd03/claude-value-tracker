import json
import pytest

from cltrack import store
from cltrack.ingest import scan


@pytest.fixture
def conn(tmp_path):
    connection = store.connect(tmp_path / "db.sqlite")
    yield connection
    connection.close()


def assistant_record(
    request_id="req-1",
    message_id="msg-1",
    *,
    timestamp="2026-09-20T21:12:53.507Z",
    model="claude-sonnet-5",
    usage=None,
    cwd="/home/user/code",
    session_id="session-1",
    **extra,
):
    if usage is None:
        usage = {
            "input_tokens": 2,
            "cache_creation_input_tokens": 8,
            "cache_read_input_tokens": 3,
            "output_tokens": 4,
            "service_tier": "standard",
            "speed": "standard",
        }
    record = {
        "type": "assistant",
        "timestamp": timestamp,
        "sessionId": session_id,
        "cwd": cwd,
        "version": "2.1.278",
        "requestId": request_id,
        "uuid": f"uuid-{request_id}",
        "isSidechain": False,
        "effort": "high",
        "message": {
            "id": message_id,
            "role": "assistant",
            "model": model,
            "usage": usage,
            "content": [{"type": "text", "text": "PRIVATE MESSAGE CONTENT"}],
        },
    }
    record.update(extra)
    return record


def write_jsonl(path, records):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(record) + "\n" for record in records))


def test_basic_extraction_and_field_mapping(conn, tmp_path):
    root = tmp_path / "projects"
    transcript = root / "project-slug" / "session.jsonl"
    usage = {
        "input_tokens": 2,
        "cache_creation_input_tokens": 8,
        "cache_creation": {
            "ephemeral_5m_input_tokens": 6,
            "ephemeral_1h_input_tokens": 2,
        },
        "cache_read_input_tokens": 3,
        "output_tokens": 4,
        "service_tier": "standard",
        "speed": "standard",
    }
    record = assistant_record(
        request_id=None,
        message_id="msg-basic",
        usage=usage,
        cwd="/home/user/code",
        uuid="uuid-fallback",
        isSidechain=True,
    )
    write_jsonl(transcript, [record])

    stats = scan(conn, roots=root)

    assert stats.files_seen == 1
    assert stats.files_changed == 1
    assert stats.lines_read == 1
    assert stats.requests_inserted == 1
    assert stats.requests_duplicate == 0
    row = conn.execute("SELECT * FROM requests").fetchone()
    assert row is not None
    assert dict(row) == {
        "request_id": "uuid-fallback",
        "message_id": "msg-basic",
        "ts": store.parse_ts("2026-09-20T21:12:53.507Z"),
        "model": "claude-sonnet-5",
        "session_id": "session-1",
        "project": "code",
        "is_sidechain": 1,
        "is_subagent": 0,
        "input": 2,
        "cache_write_5m": 6,
        "cache_write_1h": 2,
        "cache_read": 3,
        "output": 4,
        "service_tier": "standard",
        "speed": "standard",
        "effort": "high",
        "cc_version": "2.1.278",
        "src_file": str(transcript.resolve()),
    }


def test_cache_breakdown_mismatch_and_fallback(conn, tmp_path):
    root = tmp_path / "projects"
    transcript = root / "slug" / "session.jsonl"
    mismatch = assistant_record(
        request_id="req-mismatch",
        message_id="msg-mismatch",
        usage={
            "input_tokens": 1,
            "cache_creation_input_tokens": 10,
            "cache_creation": {
                "ephemeral_5m_input_tokens": 3,
                "ephemeral_1h_input_tokens": 4,
            },
            "cache_read_input_tokens": 0,
            "output_tokens": 1,
        },
    )
    fallback = assistant_record(
        request_id="req-fallback",
        message_id="msg-fallback",
        usage={
            "input_tokens": 1,
            "cache_creation_input_tokens": 9,
            "cache_read_input_tokens": 0,
            "output_tokens": 1,
        },
    )
    write_jsonl(transcript, [mismatch, fallback])

    stats = scan(conn, roots=root)

    assert stats.requests_inserted == 2
    assert stats.cache_breakdown_mismatches == 1
    rows = conn.execute(
        "SELECT request_id, cache_write_5m, cache_write_1h "
        "FROM requests ORDER BY request_id"
    ).fetchall()
    assert [tuple(row) for row in rows] == [
        ("req-fallback", 9, 0),
        ("req-mismatch", 3, 4),
    ]


def test_unknown_model_is_stored_and_reported(conn, tmp_path):
    root = tmp_path / "projects"
    transcript = root / "slug" / "session.jsonl"
    write_jsonl(
        transcript,
        [
            assistant_record(
                request_id="req-unknown",
                message_id="msg-unknown",
                model="claude-brand-new-99",
            )
        ],
    )

    stats = scan(conn, roots=root)

    assert stats.unknown_models == {"claude-brand-new-99"}
    assert conn.execute("SELECT model FROM requests").fetchone()[0] == (
        "claude-brand-new-99"
    )


def test_deduplicates_same_request_across_files(conn, tmp_path):
    root = tmp_path / "projects"
    record = assistant_record(request_id="req-duplicate", message_id="msg-duplicate")
    write_jsonl(root / "slug-a" / "one.jsonl", [record])
    write_jsonl(root / "slug-b" / "two.jsonl", [record])

    stats = scan(conn, roots=root)

    assert stats.requests_inserted == 1
    assert stats.requests_duplicate == 1
    assert conn.execute("SELECT COUNT(*) FROM requests").fetchone()[0] == 1


def test_incremental_resume_reads_only_appended_lines(conn, tmp_path):
    root = tmp_path / "projects"
    transcript = root / "slug" / "session.jsonl"
    write_jsonl(
        transcript,
        [
            assistant_record(request_id="req-1", message_id="msg-1"),
            assistant_record(request_id="req-2", message_id="msg-2"),
        ],
    )

    first = scan(conn, roots=root)
    with transcript.open("a") as handle:
        handle.write(
            json.dumps(
                assistant_record(request_id="req-3", message_id="msg-3")
            )
            + "\n"
        )
    second = scan(conn, roots=root)
    third = scan(conn, roots=root)

    assert first.lines_read == 2
    assert second.files_seen == 1
    assert second.files_changed == 1
    assert second.lines_read == 1
    assert second.requests_inserted == 1
    assert third.files_seen == 1
    assert third.files_changed == 0
    assert third.lines_read == 0
    assert conn.execute("SELECT COUNT(*) FROM requests").fetchone()[0] == 3
    state = conn.execute(
        "SELECT size, byte_offset FROM ingest_state WHERE path = ?",
        (str(transcript.resolve()),),
    ).fetchone()
    assert tuple(state) == (transcript.stat().st_size, transcript.stat().st_size)


def test_file_truncation_is_re_read_from_zero(conn, tmp_path):
    root = tmp_path / "projects"
    transcript = root / "slug" / "session.jsonl"
    write_jsonl(
        transcript,
        [
            assistant_record(request_id="req-old-1", message_id="msg-old-1"),
            assistant_record(request_id="req-old-2", message_id="msg-old-2"),
        ],
    )
    scan(conn, roots=root)

    write_jsonl(
        transcript,
        [assistant_record(request_id="req-new", message_id="msg-new")],
    )
    stats = scan(conn, roots=root)

    assert stats.files_changed == 1
    assert stats.lines_read == 1
    assert stats.requests_inserted == 1
    assert conn.execute("SELECT COUNT(*) FROM requests").fetchone()[0] == 3


def test_malformed_lines_and_user_tool_results_are_skipped(conn, tmp_path):
    root = tmp_path / "projects"
    transcript = root / "slug" / "session.jsonl"
    user_tool_result = {
        "type": "user",
        "timestamp": "2026-09-20T21:12:54Z",
        "message": {
            "usage": {
                "input_tokens": 999,
                "output_tokens": 999,
            },
            "content": "TOOL RESULT MUST NOT COUNT",
        },
        "requestId": "req-user-tool",
    }
    transcript.parent.mkdir(parents=True, exist_ok=True)
    transcript.write_text(
        json.dumps(user_tool_result)
        + "\nnot valid json\n"
        + json.dumps(assistant_record(request_id="req-real", message_id="msg-real"))
        + "\n"
    )

    stats = scan(conn, roots=root)

    assert stats.lines_read == 3
    assert stats.malformed_lines == 1
    assert stats.requests_inserted == 1
    assert conn.execute("SELECT COUNT(*) FROM requests").fetchone()[0] == 1


def test_rejections_populate_both_tables_and_are_idempotent(conn, tmp_path):
    root = tmp_path / "projects"
    transcript = root / "slug" / "session.jsonl"
    top_level = {
        "type": "assistant",
        "timestamp": "2026-09-20T00:04:41.997Z",
        "quotaLimits": {
            "status": "rejected",
            "resetsAt": 1789869000,
            "rateLimitType": "five_hour",
            "overageStatus": "rejected",
        },
    }
    nested = {
        "type": "user",
        "timestamp": "2026-09-20T01:04:41.997Z",
        "message": {
            "quotaLimits": {
                "status": "rejected",
                "resetsAt": 1789872600,
                "rateLimitType": "seven_day",
            }
        },
    }
    write_jsonl(transcript, [top_level, nested])

    first = scan(conn, roots=root)
    second = scan(conn, roots=root)

    assert first.rejections_inserted == 2
    assert second.rejections_inserted == 0
    assert conn.execute("SELECT COUNT(*) FROM rejections").fetchone()[0] == 2
    gauges = conn.execute(
        "SELECT ts, kind, percent, resets_at, source, raw_json "
        "FROM gauge_samples WHERE source = 'rejection' ORDER BY ts"
    ).fetchall()
    assert len(gauges) == 2
    assert [row[1] for row in gauges] == ["five_hour", "seven_day"]
    assert all(row[2] == 100.0 and row[4] == "rejection" for row in gauges)
    assert json.loads(gauges[0][5])["status"] == "rejected"


def test_subagent_flag_and_slug_project_fallback(conn, tmp_path):
    root = tmp_path / "projects"
    transcript = root / "project-slug" / "session-id" / "subagents" / "agent-a.jsonl"
    write_jsonl(
        transcript,
        [
            assistant_record(
                request_id="req-subagent",
                message_id="msg-subagent",
                cwd=None,
            )
        ],
    )

    stats = scan(conn, roots=root)
    row = conn.execute(
        "SELECT project, is_subagent FROM requests"
    ).fetchone()

    assert stats.requests_inserted == 1
    assert tuple(row) == ("project-slug", 1)


def test_projects_dir_environment_override(conn, tmp_path, monkeypatch):
    root = tmp_path / "projects-from-env"
    transcript = root / "slug" / "session.jsonl"
    write_jsonl(
        transcript,
        [assistant_record(request_id="req-env", message_id="msg-env")],
    )
    monkeypatch.setenv("CLTRACK_PROJECTS_DIR", str(root))

    stats = scan(conn)

    assert stats.files_seen == 1
    assert stats.requests_inserted == 1


def test_message_content_never_reaches_database(conn, tmp_path):
    root = tmp_path / "projects"
    transcript = root / "slug" / "session.jsonl"
    secret = "PRIVATE_CONTENT_SENTINEL_7f1e"
    record = assistant_record(request_id="req-private", message_id="msg-private")
    record["message"]["content"] = [{"type": "text", "text": secret}]
    record["topLevelContent"] = secret
    write_jsonl(transcript, [record])

    scan(conn, roots=root)
    dump = "\n".join(conn.iterdump())

    assert secret not in dump


def test_unterminated_partial_line_is_retried_at_same_boundary(conn, tmp_path):
    root = tmp_path / "projects"
    transcript = root / "slug" / "session.jsonl"
    first = assistant_record(request_id="req-partial", message_id="msg-partial")
    encoded = json.dumps(first)
    transcript.parent.mkdir(parents=True, exist_ok=True)
    transcript.write_text(encoded[: len(encoded) // 2])

    initial = scan(conn, roots=root)
    assert initial.lines_read == 0
    assert initial.requests_inserted == 0

    transcript.write_text(encoded + "\n")
    resumed = scan(conn, roots=root)

    assert resumed.lines_read == 1
    assert resumed.requests_inserted == 1
