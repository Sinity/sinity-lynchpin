"""One run from each development ledger, read under one set of names."""

from __future__ import annotations

import json
from dataclasses import asdict, replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from lynchpin.analysis.machine.command_performance import (
    WORK_OBSERVATION_WINDOW_COLUMNS,
    analyze_command_performance,
    work_observation_window,
)
from lynchpin.analysis.machine.devshell import analyze_devshell_performance
from lynchpin.analysis.machine.feature_frames import analyze_machine_feature_frames
from lynchpin.analysis.machine.observational import analyze_observational_command_deltas
from lynchpin.analysis.machine.work_observations import (
    daily_work_observation_series,
    failure_taxonomy_summary,
)
from lynchpin.analysis.workflow_mechanics import analyze_workflow_mechanics
from lynchpin.sources.agentctl import AgentctlJobObservation, read_observation_snapshot
from lynchpin.sources.terminal import AtuinCommand
from lynchpin.sources.xtask_history import XtaskInvocation, XtaskTestResult
from lynchpin.substrate.connection import apply_schema, connect
from lynchpin.substrate.work_observations import (
    promote_agentctl_observations,
    promote_work_observation_test_results,
    promote_work_observations,
    run_succeeded,
    run_succeeded_sql,
)

START = datetime(2026, 3, 2, 12, tzinfo=timezone.utc)
END = START + timedelta(minutes=1)
RUN_NAMES = {
    "started_at", "ended_at", "duration_seconds", "exit_code", "project", "command",
    "machine_pressure_state", "machine_work_state", "machine_overlap_seconds",
}


def _job(job_id: int, phase: str, *, terminal: bool = True, exit_code: int | None = 0) -> dict[str, Any]:
    return {
        "job_id": job_id, "kind": "declared-operation", "project": "demo", "operation": "check",
        "group": "normal", "phase": phase, "terminal": terminal, "result": None,
        "exit_code": exit_code, "enqueued_at": START.isoformat(), "started_at": START.isoformat(),
        "ended_at": END.isoformat() if terminal else None,
    }


def _jobs(*jobs: dict[str, Any]) -> tuple[AgentctlJobObservation, ...]:
    return read_observation_snapshot(loader=lambda: list(jobs)).observations


def _xtask(number: int, status: str = "success", **readings: Any) -> XtaskInvocation:
    return XtaskInvocation(
        source_id=f"xtask:{number}", command=("check",), cwd="/work/demo", started_at=START,
        ended_at=END, duration_s=60.0, status=status, exit_code=None, host="host", project="demo",
        git_commit=None, git_dirty=None, live_stage=None, args_json="[]", **readings,
    )


def _database(tmp_path: Path, *, jobs: Any = (), runs: Any = (), tests: Any = ()) -> Path:
    db = tmp_path / "sub.duckdb"
    with connect(db) as conn:
        apply_schema(conn)
        promote_agentctl_observations(conn, refresh_id="r", rows=jobs)
        promote_work_observations(conn, refresh_id="r", rows=runs, delete_existing=False)
        promote_work_observation_test_results(conn, refresh_id="r", rows=tests)
    return db


def _windows(db: Path) -> dict[str, dict[str, Any]]:
    with connect(db, read_only=True) as conn:
        rows = conn.execute(f"SELECT {', '.join(WORK_OBSERVATION_WINDOW_COLUMNS)} FROM work_observation").fetchall()
    windows = [work_observation_window(dict(zip(WORK_OBSERVATION_WINDOW_COLUMNS, row, strict=True))) for row in rows]
    return {window["source_id"]: window for window in windows}


def _commands(tmp_path: Path, *durations: int | None) -> tuple[Any, Path]:
    states, commands = tmp_path / "states.json", tmp_path / "commands.json"
    states.write_text(json.dumps({"windows": []}))
    analysis = analyze_command_performance(
        start=date(2026, 3, 2), end=date(2026, 3, 2), state_path=states,
        commands_iterable=[AtuinCommand(START, value, 0, "/work/demo", "nix develop") for value in durations],
    )
    commands.write_text(json.dumps(analysis.to_dict(), default=str))
    return analysis, commands


def test_one_run_from_each_adapter_reads_under_the_same_names(tmp_path: Path) -> None:
    windows = _windows(_database(tmp_path, jobs=_jobs(_job(1, "succeeded")), runs=[_xtask(1)]))
    analysis, commands = _commands(tmp_path, 60_000_000_000)
    devshell = analyze_devshell_performance(command_path=commands)
    runs = {
        "agentctl": windows["agentctl:1"], "xtask": windows["xtask:1"],
        "command": asdict(analysis.windows[0]), "devshell": asdict(devshell.windows[0]),
    }

    for run in runs.values():
        assert RUN_NAMES <= run.keys()
        assert run["duration_seconds"] == 60.0
        assert run["ended_at"] - run["started_at"] == timedelta(minutes=1)
    assert runs["agentctl"]["succeeded"] is runs["xtask"]["succeeded"] is True
    for run in (runs["agentctl"], runs["xtask"]):
        # Neither ledger samples the machine: absent, not zero and not "quiet".
        readings = {name: value for name, value in run.items() if name.startswith(("host_", "shared_", "shm_"))}
        assert len(readings) == 13 and set(readings.values()) == {None}
        assert run["machine_pressure_state"] is None
        assert run["machine_overlap_seconds"] is None


def test_overlapping_runs_repeat_shared_readings_without_a_total(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from lynchpin.mcp.tools.machine_observations import machine_command_performance

    shared = {
        "host_cpu_pressure_some_avg10_max": 12.0, "host_io_pressure_some_avg10_max": 0.0,
        "host_memory_pressure_some_avg10_max": 0.0, "shared_nix_daemon_cpu_usage_avg": 40.0,
        "shared_background_slice_cpu_usage_avg": 0.0,
    }
    db = _database(tmp_path, runs=[
        _xtask(1, **shared), _xtask(2, "failed", **shared),
        replace(_xtask(3), host_cpu_pressure_some_avg10_max=1.0),
        _xtask(4, **{**shared, "host_cpu_pressure_some_avg10_max": 0.0}),
    ])
    monkeypatch.setattr("lynchpin.substrate.connection.substrate_path", lambda: db)

    result = machine_command_performance(tool="xtask", refresh_id="r")

    windows = {row["source_id"]: row for row in result["windows"]}
    for source_id in ("xtask:1", "xtask:2"):
        assert windows[source_id]["machine_pressure_state"] == "cpu_pressure"
        assert windows[source_id]["shared_nix_daemon_cpu_usage_avg"] == 40.0
        assert windows[source_id]["shared_background_slice_cpu_usage_avg"] == 0.0
        assert windows[source_id]["shared_nix_build_slice_cpu_usage_avg"] is None
    # One low reading does not make unread resources quiet; three zeros do.
    assert windows["xtask:3"]["machine_pressure_state"] is None
    assert windows["xtask:4"]["machine_pressure_state"] == "quiet"
    [summary] = result["summary"]["tool_summaries"]
    assert not [name for name in summary if name.startswith(("host_", "shared_", "shm_"))]
    assert (summary["command_count"], summary["error_count"], summary["pressure_overlap_count"]) == (4, 1, 2)


def test_outcomes_compare_across_ledger_vocabularies(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from lynchpin.mcp.tools.machine_observations import machine_work_failures

    db = _database(
        tmp_path,
        jobs=_jobs(
            _job(1, "succeeded"), _job(2, "failed", exit_code=1), _job(3, "running", terminal=False),
            _job(4, "outcome-unknown", exit_code=None), _job(5, "out-of-memory", exit_code=None),
        ),
        runs=[_xtask(1), _xtask(2, "failed"), _xtask(3, "running")],
        tests=[
            XtaskTestResult(f"test:{status}", "xtask:1", f"suite::{status}", "suite", status, 1.0)
            for status in ("passed", "skipped", "failed", "flaky")
        ],
    )
    monkeypatch.setattr("lynchpin.substrate.connection.substrate_path", lambda: db)
    failed = {"agentctl:2", "agentctl:5", "xtask:2"}

    with connect(db, read_only=True) as conn:
        daily = {row.work_kind: row for row in daily_work_observation_series(conn, refresh_id="r")}
        taxonomy = failure_taxonomy_summary(conn, refresh_id="r")
    counts = {kind: (row.observation_count, row.success_count, row.failed_count) for kind, row in daily.items()}
    assert counts == {"agentctl_job": (5, 1, 2), "xtask_invocation": (3, 1, 1)}
    assert sum(row.failure_count for row in taxonomy if row.failure_kind == "invocation") == 3
    assert {row.status for row in taxonomy if row.failure_kind == "test"} == {"failed", "flaky"}

    rows = machine_work_failures(refresh_id="r")["rows"]
    assert {row["source_id"] for row in rows} == failed | {"test:failed", "test:flaky"}

    mechanics = {row.command_key: row for row in analyze_workflow_mechanics(path=str(db), refresh_id="r").command_summaries}
    assert (mechanics["agentctl_job"].success_count, mechanics["agentctl_job"].failure_count) == (1, 2)
    assert (mechanics["check"].success_count, mechanics["check"].failure_count) == (1, 1)

    frame = analyze_machine_feature_frames(path=db, refresh_id="r", unit_type="work_observation")
    censoring = {row.unit_id: row.censoring_status for row in frame.rows}
    assert {unit for unit, status in censoring.items() if status == "failed_or_cancelled"} == failed
    assert {unit for unit, status in censoring.items() if status == "observed"} == {"agentctl:1", "xtask:1"}


@pytest.mark.parametrize(
    ("status", "exit_code", "expected"),
    [
        ("succeeded", 0, True), ("success", None, True), ("Passed", None, True), ("failed", None, False),
        ("cancelled", None, False), ("interrupted", None, False), ("success", 1, False),
        ("running", None, None), ("skipped", None, None), ("outcome-unknown", None, None),
        ("a-later-phase", None, None), (None, None, None), (None, 2, False),
    ],
)
def test_sql_and_python_outcomes_agree(status: str | None, exit_code: int | None, expected: bool | None) -> None:
    import duckdb

    sql = f"SELECT {run_succeeded_sql()} FROM (SELECT ?::VARCHAR AS status, ?::INTEGER AS exit_code)"
    assert run_succeeded(status, exit_code) is expected
    assert duckdb.connect().execute(sql, [status, exit_code]).fetchone() == (expected,)


def test_missing_command_duration_is_not_a_zero_second_run(tmp_path: Path) -> None:
    analysis, commands = _commands(tmp_path, None, -1, 0, 10_000_000_000)
    devshell = analyze_devshell_performance(command_path=commands)
    cohorts = analyze_observational_command_deltas(command_path=commands).cohorts

    for windows in (analysis.windows, devshell.windows):
        # The run is kept with no duration or end; a measured zero stays zero.
        assert sorted((row.duration_seconds is None, row.duration_seconds or 0.0) for row in windows) == [
            (False, 0.0), (False, 10.0), (True, 0.0), (True, 0.0),
        ]
        assert all((row.ended_at is None) == (row.duration_seconds is None) for row in windows)
    for summary in (analysis.tools[0], devshell.summaries[0], cohorts[0]):
        assert (summary.command_count, summary.median_duration_seconds) == (4, 5.0)
