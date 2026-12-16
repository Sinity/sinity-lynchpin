from __future__ import annotations

import os
import sqlite3
from compression import zstd
from datetime import datetime, timezone
from pathlib import Path

import pytest

STARTED_MS = 1780257600000  # 2026-05-31T20:00:00Z

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT, project TEXT NOT NULL, checkout TEXT NOT NULL,
    command TEXT NOT NULL, args TEXT NOT NULL, head TEXT, dirty TEXT, toolchain TEXT,
    host TEXT, pid INTEGER NOT NULL, job_id TEXT, started_ms INTEGER NOT NULL,
    duration_ms INTEGER, status TEXT NOT NULL, failure TEXT, git_tree TEXT,
    observation_error TEXT, boot_id TEXT, process_start INTEGER);
CREATE TABLE IF NOT EXISTS stages (
    run INTEGER NOT NULL, position INTEGER NOT NULL, name TEXT NOT NULL,
    duration_ms INTEGER NOT NULL, ok INTEGER NOT NULL, PRIMARY KEY (run, position));
CREATE TABLE IF NOT EXISTS test_binaries (id INTEGER PRIMARY KEY, binary TEXT NOT NULL UNIQUE);
CREATE TABLE IF NOT EXISTS test_names (id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE);
CREATE TABLE IF NOT EXISTS test_sets (run INTEGER PRIMARY KEY, tests BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS test_results (
    run INTEGER NOT NULL, binary INTEGER NOT NULL, name INTEGER NOT NULL,
    status TEXT NOT NULL, duration_ms INTEGER NOT NULL, output BLOB);
"""


def _write_devkit_db(
    path: Path,
    *,
    run_id: int,
    project: str = "sinex",
    status: str = "passed",
    dirty: str | None = "src/lib.rs",
    observation_error: str | None = None,
    pid: int = 1,
    boot_id: str | None = None,
    process_start: int | None = None,
) -> Path:
    with sqlite3.connect(path) as conn:
        conn.executescript(SCHEMA)
        conn.execute(
            "INSERT INTO runs (id, project, checkout, command, args, head, dirty, host, pid,"
            " started_ms, duration_ms, status, observation_error, boot_id, process_start)"
            " VALUES (?, ?, '/realm/worktree/sinex-q102', 'check', '[\"--workspace\"]',"
            " 'abc123', ?, 'host-a', ?, ?, 25000, ?, ?, ?, ?)",
            (run_id, project, dirty, pid, STARTED_MS, status, observation_error, boot_id, process_start),
        )
    return path


def _varint(value: int) -> bytes:
    out = bytearray()
    while True:
        low = value & 0x7F
        value >>= 7
        if value:
            out.append(low | 0x80)
        else:
            out.append(low)
            return bytes(out)


def _test_set(entries: list[tuple[int, int, int, int]]) -> bytes:
    """Devkit's documented `test_sets` frame, built from (binary, name, status, ms)."""
    raw = bytearray()
    prev_binary = prev_name = 0
    for binary, name, status, duration_ms in sorted(entries):
        raw += _varint(binary - prev_binary)
        raw += _varint(name - prev_name if binary == prev_binary else name)
        raw.append(status)
        raw += _varint(duration_ms)
        prev_binary, prev_name = binary, name
    return zstd.compress(bytes(raw))


def test_runs_become_invocations(tmp_path: Path) -> None:
    from lynchpin.sources.xtask_history import iter_invocations

    db = _write_devkit_db(tmp_path / "runs.db", run_id=1)

    rows = list(iter_invocations(path=db))

    assert len(rows) == 1
    row = rows[0]
    assert row.source_id == "xtask:1"
    assert row.command == ("check", "--workspace")
    assert row.args_json == '["--workspace"]'
    assert row.project == "sinex"
    assert row.status == "success"
    assert row.outcome_known is True
    assert row.started_at == datetime(2026, 5, 31, 20, 0, tzinfo=timezone.utc)
    assert row.duration_s == 25.0
    assert row.git_commit == "abc123" and row.git_dirty is True
    assert row.workspace_root == "/realm/worktree/sinex-q102"
    assert row.workspace_name == "sinex-q102"
    # Devkit records no resource samples.
    assert row.process_count_max is None and row.cpu_usage_avg is None


def test_dirty_state_is_unknown_when_the_checkout_was_unreadable(tmp_path: Path) -> None:
    from lynchpin.sources.xtask_history import iter_invocations

    clean = _write_devkit_db(tmp_path / "clean.db", run_id=1, dirty=None)
    unread = _write_devkit_db(tmp_path / "unread.db", run_id=1, dirty=None, observation_error="no git")

    assert next(iter_invocations(path=clean)).git_dirty is False
    assert next(iter_invocations(path=unread)).git_dirty is None


def _own_process_start() -> int:
    stat = Path(f"/proc/{os.getpid()}/stat").read_text()
    return int(stat[stat.rindex(")") + 1 :].split()[19])


@pytest.mark.skipif(not Path("/proc/self/stat").exists(), reason="needs Linux /proc")
def test_running_rows_whose_process_is_gone_read_as_interrupted(tmp_path: Path) -> None:
    from lynchpin.sources.xtask_history import iter_invocations

    boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    live = _write_devkit_db(
        tmp_path / "live.db",
        run_id=1,
        status="running",
        pid=os.getpid(),
        boot_id=boot,
        process_start=_own_process_start(),
    )
    rebooted = _write_devkit_db(
        tmp_path / "rebooted.db",
        run_id=1,
        status="running",
        pid=os.getpid(),
        boot_id="an-earlier-boot",
        process_start=_own_process_start(),
    )
    reused_pid = _write_devkit_db(
        tmp_path / "reused.db",
        run_id=1,
        status="running",
        pid=os.getpid(),
        boot_id=boot,
        process_start=_own_process_start() - 1,
    )

    running = next(iter_invocations(path=live))
    assert running.status == "running" and running.outcome_known is None
    for db in (rebooted, reused_pid):
        row = next(iter_invocations(path=db))
        assert row.status == "interrupted" and row.outcome_known is True


def test_the_configured_store_is_the_only_one_read(tmp_path: Path, monkeypatch) -> None:
    from lynchpin.core import config as config_mod
    from lynchpin.sources.xtask_history import iter_all_invocations

    store = _write_devkit_db(tmp_path / "runs.db", run_id=1)
    _write_devkit_db(tmp_path / "other.db", run_id=2)
    monkeypatch.setenv("LYNCHPIN_XTASK_HISTORY_DB", str(store))
    monkeypatch.setattr(config_mod, "_CONFIG", None)

    assert [row.source_id for row in iter_all_invocations()] == ["xtask:1"]


def test_default_store_is_devkit_runs_db(tmp_path: Path, monkeypatch) -> None:
    from lynchpin.core.config import _resolve_xtask_history_db

    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))

    assert _resolve_xtask_history_db(None) == tmp_path / "devkit" / "runs.db"


def test_time_window_filters_runs(tmp_path: Path) -> None:
    from lynchpin.sources.xtask_history import iter_invocations

    db = _write_devkit_db(tmp_path / "runs.db", run_id=1)
    after = datetime(2026, 6, 1, tzinfo=timezone.utc)

    assert list(iter_invocations(path=db, start=after)) == []
    assert len(list(iter_invocations(path=db, end=after))) == 1


def test_stages_start_where_the_previous_stage_ended(tmp_path: Path) -> None:
    from lynchpin.sources.xtask_history import iter_stage_timings

    db = _write_devkit_db(tmp_path / "runs.db", run_id=9)
    with sqlite3.connect(db) as conn:
        conn.execute("INSERT INTO stages VALUES (9, 0, 'fmt', 1000, 1)")
        conn.execute("INSERT INTO stages VALUES (9, 1, 'clippy', 2500, 1)")

    stages = list(iter_stage_timings(path=db, source_prefix="xtask:live"))

    assert [stage.stage_name for stage in stages] == ["fmt", "clippy"]
    assert stages[1].source_id == "xtask:live:stage:9:1"
    assert stages[1].invocation_source_id == "xtask:live:9"
    assert stages[1].started_at == datetime(2026, 5, 31, 20, 0, 1, tzinfo=timezone.utc)
    assert stages[1].duration_s == 2.5 and stages[1].success is True


def test_decoding_matches_the_documented_test_set_encoding() -> None:
    from lynchpin.sources.xtask_history import decode_test_set

    # Name IDs restart absolutely on a new binary; numbers past 127 span bytes.
    entries = [(1, 5, 0, 3), (1, 300, 1, 0), (4, 2, 2, 70000), (4, 9, 0, 128), (200, 1, 0, 1)]

    assert decode_test_set(_test_set(entries)) == sorted(entries)
    # The same frame assembled byte by byte: binary step, name, status, duration.
    raw = bytes([1, 5, 0, 3, 0, 0xA7, 0x02, 1, 0, 3, 2, 2, 0xF0, 0xA2, 0x04])
    assert decode_test_set(zstd.compress(raw)) == entries[:3]


def test_truncated_test_sets_are_rejected() -> None:
    from lynchpin.sources.xtask_history import decode_test_set

    with pytest.raises(ValueError):
        decode_test_set(zstd.compress(bytes([1, 5, 0, 0x80])))
    with pytest.raises(ValueError):
        decode_test_set(zstd.compress(bytes([1, 5, 7, 1])))


def test_test_results_join_the_set_and_the_rows(tmp_path: Path) -> None:
    from lynchpin.sources.xtask_history import iter_test_results

    db = _write_devkit_db(tmp_path / "runs.db", run_id=9)
    with sqlite3.connect(db) as conn:
        conn.executemany(
            "INSERT INTO test_binaries VALUES (?, ?)", [(1, "pkg-a"), (2, "pkg-b::it")]
        )
        conn.executemany(
            "INSERT INTO test_names VALUES (?, ?)",
            [(1, "mod::passes"), (2, "mod::ignored"), (3, "mod::filtered"), (4, "mod::breaks")],
        )
        conn.execute(
            "INSERT INTO test_sets VALUES (9, ?)",
            (_test_set([(1, 1, 0, 120), (1, 2, 1, 0), (2, 3, 2, 0), (2, 1, 0, 4500)]),),
        )
        conn.execute(
            "INSERT INTO test_results VALUES (9, 2, 4, 'failed', 800, ?)",
            (zstd.compress(b"assertion failed"),),
        )
        conn.execute("INSERT INTO test_results VALUES (9, 1, 4, 'flaky', 900, NULL)")

    tests = list(iter_test_results(path=db, source_prefix="xtask:live"))

    assert [(t.package, t.test_name, t.status, t.duration_s) for t in tests] == [
        ("pkg-a", "mod::passes", "passed", 0.12),
        ("pkg-a", "mod::ignored", "skipped", 0.0),
        ("pkg-b::it", "mod::passes", "passed", 4.5),
        ("pkg-b::it", "mod::breaks", "failed", 0.8),
        ("pkg-a", "mod::breaks", "flaky", 0.9),
    ]
    assert {t.invocation_source_id for t in tests} == {"xtask:live:9"}
    ids = [t.source_id for t in tests]
    assert len(set(ids)) == len(ids)
    assert ids[0] == "xtask:live:test:9:set:1:1"
    assert ids[3] == "xtask:live:test:9:row:1"


def test_repeated_executions_of_one_test_in_a_run_stay_distinct(tmp_path: Path) -> None:
    from lynchpin.sources.xtask_history import iter_test_results

    db = _write_devkit_db(tmp_path / "runs.db", run_id=4)
    with sqlite3.connect(db) as conn:
        conn.execute("INSERT INTO test_binaries VALUES (1, 'pkg')")
        conn.execute("INSERT INTO test_names VALUES (1, 'mod::twice')")
        # The same test executed twice in one run: two entries, two durations.
        conn.execute("INSERT INTO test_sets VALUES (4, ?)", (_test_set([(1, 1, 0, 100), (1, 1, 0, 160)]),))

    tests = list(iter_test_results(path=db))

    assert [t.duration_s for t in tests] == [0.1, 0.16]
    assert [t.source_id for t in tests] == ["xtask:test:4:set:1:1", "xtask:test:4:set:1:1:1"]
