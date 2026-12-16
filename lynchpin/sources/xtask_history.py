"""Development run history: xtask checks and tests recorded by devkit.

Devkit writes every project's runs (`cargo xtask check`, `test`, `compile` ...)
into one store, `$XDG_STATE_HOME/devkit/runs.db`. Its tables are its interface:

- `runs`: one row per run with its project, checkout, command, JSON `args`,
  Git observation and status (`running`, `passed`, `failed`). A `running` row
  whose process is gone, or whose machine has booted since, was interrupted.
- `stages`: each run's stage durations, in order.
- `test_sets`: each run's passed, ignored and filtered tests as one zstd frame
  of LEB128-encoded entries over interned `test_binaries` / `test_names` IDs.
- `test_results`: each run's failed, flaky and skipped tests as rows.

Filtered tests were not executed and are not reported as results; ignored
tests are reported as ``skipped``. Devkit records no per-run resource or
pressure samples, so those fields are always None here.
"""

from __future__ import annotations

import json
import sqlite3
from compression import zstd
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from lynchpin.core.config import get_config

_SETTLED_STATUSES = frozenset({"success", "failed", "cancelled", "interrupted"})
#: devkit status -> the status vocabulary Lynchpin consumers use.
_STATUS = {"passed": "success", "failed": "failed", "running": "running"}
#: `test_sets` status byte -> reported test status; filtered tests (2) did not run.
_SET_STATUS = {0: "passed", 1: "skipped"}
_SET_STATUS_COUNT = 3


@dataclass(frozen=True)
class XtaskInvocation:
    source_id: str
    command: tuple[str, ...]
    cwd: str
    started_at: datetime
    ended_at: datetime | None
    duration_s: float | None
    status: str
    exit_code: int | None
    host: str
    project: str | None
    git_commit: str | None
    git_dirty: bool | None
    live_stage: str | None
    args_json: str
    cpu_usage_avg: float | None = None
    memory_usage_max_mb: float | None = None
    process_cpu_usage_avg: float | None = None
    process_memory_usage_max_mb: float | None = None
    root_process_cpu_usage_avg: float | None = None
    root_process_memory_usage_max_mb: float | None = None
    shared_nix_daemon_cpu_usage_avg: float | None = None
    shared_nix_daemon_memory_usage_max_mb: float | None = None
    shared_nix_build_slice_cpu_usage_avg: float | None = None
    shared_nix_build_slice_memory_usage_max_mb: float | None = None
    shared_background_slice_cpu_usage_avg: float | None = None
    shared_background_slice_memory_usage_max_mb: float | None = None
    host_cpu_pressure_some_avg10_max: float | None = None
    host_io_pressure_some_avg10_max: float | None = None
    host_io_pressure_full_avg10_max: float | None = None
    host_memory_pressure_some_avg10_max: float | None = None
    host_memory_pressure_full_avg10_max: float | None = None
    shm_free_min_mb: float | None = None
    shm_used_max_mb: float | None = None
    process_count_max: int | None = None
    resource_sample_count: int | None = None
    host_block_read_mib_delta: float | None = None
    host_block_write_mib_delta: float | None = None
    host_block_read_iops_avg: float | None = None
    host_block_write_iops_avg: float | None = None
    host_block_busiest_device: str | None = None
    host_block_busiest_device_total_mib_delta: float | None = None
    host_block_busiest_device_read_iops_avg: float | None = None
    host_block_busiest_device_write_iops_avg: float | None = None
    host_block_busiest_device_weighted_io_ms_per_s: float | None = None
    #: Absolute root of the checkout or worktree that ran the command, and its
    #: directory name. None on rows recorded before the ledger was unified whose
    #: cwd matched no known workspace root.
    workspace_root: str | None = None
    workspace_name: str | None = None
    #: Branch checked out in that workspace, or None on a detached HEAD.
    git_branch: str | None = None

    @property
    def operation(self) -> str | None:
        """The xtask verb (``check``, ``test nextest ci``), the tier of the run."""
        return " ".join(self.command) or None

    @property
    def outcome_known(self) -> bool | None:
        """True once the invocation settled; a running row has no outcome yet."""
        return True if self.status in _SETTLED_STATUSES else None


@dataclass(frozen=True)
class XtaskStageTiming:
    source_id: str
    invocation_source_id: str
    stage_name: str
    started_at: datetime
    duration_s: float | None
    success: bool | None
    # End-of-stage PSI (pressure-stall) snapshot, avg10 (10s decaying average).
    # None when /proc/pressure was unavailable or the DB predates PSI columns.
    io_full_avg10: float | None = None
    cpu_some_avg10: float | None = None
    memory_some_avg10: float | None = None


@dataclass(frozen=True)
class XtaskTestResult:
    source_id: str
    invocation_source_id: str
    test_name: str
    package: str | None
    status: str
    duration_s: float | None
    attempt: int | None = None
    slot_name: str | None = None
    slot_wait_ms: int | None = None
    cleanup_ms: int | None = None
    failure_type: str | None = None
    test_mode: str | None = None
    nats_context: str | None = None


def xtask_history_path(path: Path | None = None) -> Path:
    return path or get_config().xtask_history_db


def iter_all_invocations(
    *,
    start: datetime | None = None,
    end: datetime | None = None,
) -> Iterator[XtaskInvocation]:
    path = xtask_history_path()
    if not path.exists():
        return
    yield from iter_invocations(path=path, start=start, end=end)


def iter_all_stage_timings(
    *,
    start: datetime | None = None,
    end: datetime | None = None,
) -> Iterator[XtaskStageTiming]:
    path = xtask_history_path()
    if not path.exists():
        return
    yield from iter_stage_timings(path=path, start=start, end=end)


def iter_all_test_results(
    *,
    start: datetime | None = None,
    end: datetime | None = None,
) -> Iterator[XtaskTestResult]:
    path = xtask_history_path()
    if not path.exists():
        return
    yield from iter_test_results(path=path, start=start, end=end)


def _window(column: str, start: datetime | None, end: datetime | None) -> tuple[str, list[Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if start is not None:
        clauses.append(f"{column} >= ?")
        params.append(_ms(start))
    if end is not None:
        clauses.append(f"{column} < ?")
        params.append(_ms(end))
    return (f"WHERE {' AND '.join(clauses)}" if clauses else ""), params


def _connect(path: Path | None) -> sqlite3.Connection:
    target = xtask_history_path(path)
    if not target.exists():
        raise FileNotFoundError(f"devkit run history not found: {target}")
    conn = sqlite3.connect(f"file:{target}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def iter_invocations(
    *,
    path: Path | None = None,
    start: datetime | None = None,
    end: datetime | None = None,
    source_prefix: str = "xtask",
) -> Iterator[XtaskInvocation]:
    where, params = _window("started_ms", start, end)
    conn = _connect(path)
    try:
        sql = f"""
            SELECT id, project, checkout, command, args, head, dirty, host,
                   started_ms, duration_ms, status, observation_error,
                   pid, boot_id, process_start
            FROM runs {where}
            ORDER BY started_ms, id
        """
        for row in conn.execute(sql, params):
            yield _row_to_invocation(row, source_prefix=source_prefix)
    finally:
        conn.close()


def iter_stage_timings(
    *,
    path: Path | None = None,
    start: datetime | None = None,
    end: datetime | None = None,
    source_prefix: str = "xtask",
) -> Iterator[XtaskStageTiming]:
    where, params = _window("r.started_ms", start, end)
    conn = _connect(path)
    try:
        # Stages record durations only; each starts where the previous one ended.
        sql = f"""
            SELECT s.run, s.position, s.name, s.duration_ms, s.ok, r.started_ms,
                   SUM(s.duration_ms) OVER (
                     PARTITION BY s.run ORDER BY s.position
                     ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING
                   ) AS offset_ms
            FROM stages s JOIN runs r ON r.id = s.run
            {where}
            ORDER BY r.started_ms, s.run, s.position
        """
        for row in conn.execute(sql, params):
            yield XtaskStageTiming(
                source_id=f"{source_prefix}:stage:{row['run']}:{row['position']}",
                invocation_source_id=f"{source_prefix}:{row['run']}",
                stage_name=str(row["name"]),
                started_at=_from_ms(row["started_ms"] + (row["offset_ms"] or 0)),
                duration_s=row["duration_ms"] / 1000.0,
                success=bool(row["ok"]),
            )
    finally:
        conn.close()


def iter_test_results(
    *,
    path: Path | None = None,
    start: datetime | None = None,
    end: datetime | None = None,
    source_prefix: str = "xtask",
) -> Iterator[XtaskTestResult]:
    """Each run's executed tests: its decoded test set, then its result rows.

    Runs are read one at a time; binary and test names are looked up per run
    and kept, since each is interned once in the store.
    """
    where, params = _window("r.started_ms", start, end)
    conn = _connect(path)
    names = _Names(conn)
    try:
        sql = f"""
            SELECT r.id, s.tests
            FROM runs r LEFT JOIN test_sets s ON s.run = r.id
            {where}
            ORDER BY r.started_ms, r.id
        """
        for run_id, blob in conn.execute(sql, params):
            invocation = f"{source_prefix}:{run_id}"
            if blob is not None:
                entries = [entry for entry in decode_test_set(blob) if entry[2] in _SET_STATUS]
                names.load(binaries={e[0] for e in entries}, tests={e[1] for e in entries})
                # A run can execute one test more than once (each execution
                # is its own entry); later executions carry their ordinal.
                seen: dict[tuple[int, int], int] = {}
                for binary, name, status, duration_ms in entries:
                    occurrence = seen.get((binary, name), 0)
                    seen[(binary, name)] = occurrence + 1
                    suffix = f":{occurrence}" if occurrence else ""
                    yield XtaskTestResult(
                        source_id=f"{source_prefix}:test:{run_id}:set:{binary}:{name}{suffix}",
                        invocation_source_id=invocation,
                        test_name=names.test(name),
                        package=names.binary(binary),
                        status=_SET_STATUS[status],
                        duration_s=duration_ms / 1000.0,
                    )
            rows = conn.execute(
                """
                SELECT t.rowid AS id, b.binary, n.name, t.status, t.duration_ms
                FROM test_results t
                JOIN test_binaries b ON b.id = t.binary
                JOIN test_names n ON n.id = t.name
                WHERE t.run = ?
                ORDER BY t.rowid
                """,
                (run_id,),
            ).fetchall()
            for row in rows:
                yield XtaskTestResult(
                    source_id=f"{source_prefix}:test:{run_id}:row:{row['id']}",
                    invocation_source_id=invocation,
                    test_name=str(row["name"]),
                    package=str(row["binary"]),
                    status=str(row["status"]),
                    duration_s=row["duration_ms"] / 1000.0,
                )
    finally:
        conn.close()


def decode_test_set(blob: bytes) -> list[tuple[int, int, int, int]]:
    """Decode one `test_sets.tests` frame into (binary ID, name ID, status, ms).

    Each entry is the binary ID's increase over the previous entry, the name
    ID (its increase when the binary is unchanged, otherwise absolute), a
    status byte and the duration, the numbers as LEB128 unsigned varints.
    """
    raw = zstd.decompress(blob)
    out: list[tuple[int, int, int, int]] = []
    at = 0
    binary = name = 0
    while at < len(raw):
        binary_step, at = _read_varint(raw, at)
        name_step, at = _read_varint(raw, at)
        if at >= len(raw) or raw[at] >= _SET_STATUS_COUNT:
            raise ValueError("devkit test set has a truncated entry or unknown status")
        status = raw[at]
        duration_ms, at = _read_varint(raw, at + 1)
        if binary_step:
            name = 0
        binary += binary_step
        name += name_step
        out.append((binary, name, status, duration_ms))
    return out


def _read_varint(raw: bytes, at: int) -> tuple[int, int]:
    value = shift = 0
    while at < len(raw) and shift < 64:
        byte = raw[at]
        at += 1
        value |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return value, at
        shift += 7
    raise ValueError("devkit test set has a truncated varint")


class _Names:
    """Interned binary and test names, fetched as runs need them."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn
        self._binaries: dict[int, str] = {}
        self._tests: dict[int, str] = {}

    def load(self, *, binaries: set[int], tests: set[int]) -> None:
        self._fetch("test_binaries", "binary", binaries - self._binaries.keys(), self._binaries)
        self._fetch("test_names", "name", tests - self._tests.keys(), self._tests)

    def _fetch(self, table: str, column: str, ids: set[int], into: dict[int, str]) -> None:
        if not ids:
            return
        sql = f"SELECT id, {column} FROM {table} WHERE id IN (SELECT value FROM json_each(?))"
        for row_id, value in self._conn.execute(sql, (json.dumps(sorted(ids)),)):
            into[row_id] = str(value)
        missing = ids - into.keys()
        if missing:
            raise ValueError(f"devkit test set names unknown {table} IDs {sorted(missing)[:5]}")

    def binary(self, binary_id: int) -> str:
        return self._binaries[binary_id]

    def test(self, name_id: int) -> str:
        return self._tests[name_id]


def _row_to_invocation(row: sqlite3.Row, *, source_prefix: str) -> XtaskInvocation:
    started = _from_ms(row["started_ms"])
    duration = row["duration_ms"] / 1000.0 if row["duration_ms"] is not None else None
    args_json = str(row["args"] or "[]")
    args = [str(arg) for arg in json.loads(args_json)]
    checkout = str(row["checkout"])
    status = str(row["status"])
    if status == "running" and _interrupted(row["boot_id"], row["pid"], row["process_start"]):
        status = "interrupted"
    # A missing dirty marker says nothing when the checkout could not be read.
    observed = row["observation_error"] is None
    return XtaskInvocation(
        source_id=f"{source_prefix}:{row['id']}",
        command=(str(row["command"]), *args),
        cwd=checkout,
        started_at=started,
        ended_at=_from_ms(row["started_ms"] + row["duration_ms"]) if duration is not None else None,
        duration_s=duration,
        exit_code=None,
        status=_STATUS.get(status, status),
        host=str(row["host"] or ""),
        project=str(row["project"]),
        git_commit=str(row["head"]) if row["head"] else None,
        git_dirty=(row["dirty"] is not None) if observed else None,
        live_stage=None,
        args_json=args_json,
        workspace_root=checkout,
        workspace_name=Path(checkout).name,
    )


def _interrupted(boot: str | None, pid: int | None, started: int | None) -> bool:
    """Devkit's reading of a `running` row: its machine has booted since, its
    process is gone, or its pid now names a process that started later."""
    current_boot = _boot_id()
    if boot is not None and current_boot is not None and boot != current_boot:
        return True
    start = _process_start(pid)
    if start is None:
        return True
    return started is not None and started != start


def _boot_id() -> str | None:
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except OSError:
        return None


def _process_start(pid: int | None) -> int | None:
    """Field 22 of `/proc/<pid>/stat`; the command name before it may hold spaces."""
    if not pid or pid <= 0:
        return None
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
        return int(stat[stat.rindex(")") + 1 :].split()[19])
    except (OSError, ValueError, IndexError):
        return None


def _ms(value: datetime) -> int:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return int(value.timestamp() * 1000)


def _from_ms(value: int) -> datetime:
    return datetime.fromtimestamp(value / 1000, timezone.utc)


__all__ = [
    "XtaskInvocation",
    "XtaskStageTiming",
    "XtaskTestResult",
    "decode_test_set",
    "iter_all_invocations",
    "iter_all_stage_timings",
    "iter_all_test_results",
    "iter_invocations",
    "iter_stage_timings",
    "iter_test_results",
    "xtask_history_path",
]
