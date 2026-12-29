"""Machine table readers and promoters for the DuckDB substrate."""

from __future__ import annotations

import json
import logging
import sqlite3
from functools import partial
from collections.abc import Iterable
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from lynchpin.substrate._filters import add_in_filter, build_where
from lynchpin.substrate._helpers import promote_rows
from lynchpin.substrate.machine_lineage import machine_relation, validate_machine_keys

if TYPE_CHECKING:
    import duckdb

log = logging.getLogger(__name__)


def _add_observed_at_filter(
    clauses: list[str],
    params: list[Any],
    *,
    start: date | datetime | None = None,
    end: date | datetime | None = None,
) -> None:
    """Append canonical UTC-day filters, preserving exact datetime windows."""
    if isinstance(start, datetime):
        clauses.append("observed_at >= ?")
        params.append(start)
    elif start is not None:
        clauses.append("observed_at >= ?")
        params.append(datetime.combine(start, datetime.min.time(), tzinfo=timezone.utc))
    if isinstance(end, datetime):
        clauses.append("observed_at <= ?")
        params.append(end)
    elif end is not None:
        clauses.append("observed_at < ?")
        params.append(datetime.combine(end + timedelta(days=1), datetime.min.time(), tzinfo=timezone.utc))


def load_machine_metric_samples(
    conn: "duckdb.DuckDBPyConnection",
    *,
    start: date | None = None,
    end: date | None = None,
    hosts: tuple[str, ...] | None = None,
    refresh_id: str | None = None,
) -> list[Any]:
    """SELECT and hydrate machine telemetry rows from ``machine_metric_sample``."""
    from lynchpin.sources.machine import MachineMetricSample

    clauses: list[str] = []
    params: list[Any] = []

    _add_observed_at_filter(clauses, params, start=start, end=end)
    add_in_filter("host", hosts, clauses, params)
    if refresh_id is not None:
        clauses.append("refresh_id = ?")
        params.append(refresh_id)

    where = build_where(clauses, params)
    rows = conn.execute(
        f"""
        SELECT
            observed_at, host, boot_id, source, source_schema_version,
            cpu_package_w, cpu_core_w, cpu_pkg_c, cpu_max_core_c,
            gpu_power_w, gpu_fan_pct, gpu_temp_c, gpu_util_pct,
            gpu_pstate, gpu_pcie_gen, gpu_pcie_width,
            load_1m,
            mem_total_mb, mem_used_mb, mem_avail_mb, mem_anon_mb,
            mem_file_cache_mb, mem_slab_reclaimable_mb,
            mem_slab_unreclaimable_mb, mem_dirty_mb, mem_writeback_mb,
            mem_shmem_mb, swap_used_mb,
            io_psi_some_avg10, io_psi_full_avg10,
            io_psi_some_avg60, io_psi_some_avg300, io_psi_some_total_us,
            io_psi_full_avg60, io_psi_full_avg300, io_psi_full_total_us,
            cpu_psi_some_avg60, cpu_psi_some_avg300, cpu_psi_some_total_us,
            memory_psi_some_avg60, memory_psi_some_avg300, memory_psi_some_total_us,
            memory_psi_full_avg60, memory_psi_full_avg300, memory_psi_full_total_us,
            latency_oversleep_ms, dstate_task_count, gap_codes,
            vmstat_workingset_refault_file, vmstat_workingset_refault_anon,
            vmstat_workingset_activate_file, vmstat_workingset_activate_anon,
            vmstat_pgscan_kswapd, vmstat_pgscan_direct,
            vmstat_pgsteal_kswapd, vmstat_pgsteal_direct,
            vmstat_pswpin, vmstat_pswpout,
            vmstat_allocstall_normal, vmstat_allocstall_movable,
            vmstat_oom_kill,
            memory_psi_some_avg10, memory_psi_full_avg10
        FROM {machine_relation(conn, 'machine_metric_sample', refresh_id)}
        {where}
        ORDER BY observed_at
        """,
        params,
    ).fetchall()

    return [
        MachineMetricSample(
            observed_at=row[0],
            host=row[1],
            boot_id=row[2],
            source=row[3],
            source_schema_version=int(row[4]),
            cpu_package_w=row[5],
            cpu_core_w=row[6],
            cpu_pkg_c=row[7],
            cpu_max_core_c=row[8],
            gpu_power_w=row[9],
            gpu_fan_pct=row[10],
            gpu_temp_c=row[11],
            gpu_util_pct=row[12],
            gpu_pstate=row[13],
            gpu_pcie_gen=row[14],
            gpu_pcie_width=row[15],
            load_1m=row[16],
            mem_total_mb=row[17],
            mem_used_mb=row[18],
            mem_avail_mb=row[19],
            mem_anon_mb=row[20],
            mem_file_cache_mb=row[21],
            mem_slab_reclaimable_mb=row[22],
            mem_slab_unreclaimable_mb=row[23],
            mem_dirty_mb=row[24],
            mem_writeback_mb=row[25],
            mem_shmem_mb=row[26],
            swap_used_mb=row[27],
            io_psi_some_avg10=row[28],
            io_psi_full_avg10=row[29],
            io_psi_some_avg60=row[30],
            io_psi_some_avg300=row[31],
            io_psi_some_total_us=row[32],
            io_psi_full_avg60=row[33],
            io_psi_full_avg300=row[34],
            io_psi_full_total_us=row[35],
            cpu_psi_some_avg60=row[36],
            cpu_psi_some_avg300=row[37],
            cpu_psi_some_total_us=row[38],
            memory_psi_some_avg60=row[39],
            memory_psi_some_avg300=row[40],
            memory_psi_some_total_us=row[41],
            memory_psi_full_avg60=row[42],
            memory_psi_full_avg300=row[43],
            memory_psi_full_total_us=row[44],
            latency_oversleep_ms=row[45],
            dstate_task_count=row[46],
            gap_codes=tuple(row[47] or []),
            vmstat_workingset_refault_file=row[48],
            vmstat_workingset_refault_anon=row[49],
            vmstat_workingset_activate_file=row[50],
            vmstat_workingset_activate_anon=row[51],
            vmstat_pgscan_kswapd=row[52],
            vmstat_pgscan_direct=row[53],
            vmstat_pgsteal_kswapd=row[54],
            vmstat_pgsteal_direct=row[55],
            vmstat_pswpin=row[56],
            vmstat_pswpout=row[57],
            vmstat_allocstall_normal=row[58],
            vmstat_allocstall_movable=row[59],
            vmstat_oom_kill=row[60],
            memory_psi_some_avg10=row[61],
            memory_psi_full_avg10=row[62],
        )
        for row in rows
    ]


def load_machine_gpu_samples(
    conn: "duckdb.DuckDBPyConnection",
    *,
    start: date | None = None,
    end: date | None = None,
    hosts: tuple[str, ...] | None = None,
    refresh_id: str | None = None,
) -> list[Any]:
    """SELECT and hydrate 1 Hz GPU telemetry from ``machine_gpu_sample``."""
    from lynchpin.sources.machine import MachineGpuSample

    clauses: list[str] = []
    params: list[Any] = []

    _add_observed_at_filter(clauses, params, start=start, end=end)
    add_in_filter("host", hosts, clauses, params)
    if refresh_id is not None:
        clauses.append("refresh_id = ?")
        params.append(refresh_id)

    where = build_where(clauses, params)
    fields = {row[0] for row in conn.execute("DESCRIBE machine_gpu_sample").fetchall()}
    identity = "source_row_id" if "source_row_id" in fields else "NULL"
    rows = conn.execute(
        f"""
        SELECT
            observed_at, host, boot_id, source,
            gpu_power_w, gpu_power_limit_w, gpu_temp_c, gpu_fan_pct,
            gpu_util_pct, gpu_mem_util_pct, gpu_clock_mhz, gpu_mem_clock_mhz,
            gpu_pstate, gpu_pcie_gen, gpu_pcie_width, {identity} AS source_row_id
        FROM {machine_relation(conn, 'machine_gpu_sample', refresh_id)}
        {where}
        ORDER BY observed_at
        """,
        params,
    ).fetchall()

    return [
        MachineGpuSample(
            observed_at=row[0],
            host=row[1],
            boot_id=row[2],
            source=row[3],
            gpu_power_w=row[4],
            gpu_power_limit_w=row[5],
            gpu_temp_c=row[6],
            gpu_fan_pct=row[7],
            gpu_util_pct=row[8],
            gpu_mem_util_pct=row[9],
            gpu_clock_mhz=row[10],
            gpu_mem_clock_mhz=row[11],
            gpu_pstate=row[12],
            gpu_pcie_gen=row[13],
            gpu_pcie_width=row[14],
            source_row_id=row[15],
        )
        for row in rows
    ]


def load_machine_network_samples(
    conn: "duckdb.DuckDBPyConnection",
    *,
    start: date | None = None,
    end: date | None = None,
    hosts: tuple[str, ...] | None = None,
    refresh_id: str | None = None,
) -> list[Any]:
    """SELECT and hydrate integrated network probes from ``machine_network_sample``."""
    from lynchpin.sources.machine import MachineNetworkSample

    clauses: list[str] = []
    params: list[Any] = []

    _add_observed_at_filter(clauses, params, start=start, end=end)
    add_in_filter("host", hosts, clauses, params)
    if refresh_id is not None:
        clauses.append("refresh_id = ?")
        params.append(refresh_id)

    where = build_where(clauses, params)
    rows = conn.execute(
        f"""
        SELECT
            observed_at, host, boot_id, source_schema_version,
            interface, gateway_ip, ping, bloat, iface, nic, tcp,
            dns_ms, pmtu_1492, conntrack, gap_codes
        FROM {machine_relation(conn, 'machine_network_sample', refresh_id)}
        {where}
        ORDER BY observed_at
        """,
        params,
    ).fetchall()

    def json_obj(value: Any) -> dict[str, Any]:
        if isinstance(value, dict):
            return value
        if value in (None, ""):
            return {}
        if isinstance(value, str):
            parsed = json.loads(value)
            return parsed if isinstance(parsed, dict) else {"value": parsed}
        return {"value": value}

    return [
        MachineNetworkSample(
            observed_at=row[0],
            host=row[1],
            boot_id=row[2],
            source_schema_version=int(row[3]),
            interface=row[4],
            gateway_ip=row[5],
            ping=json_obj(row[6]),
            bloat=json_obj(row[7]) if row[7] is not None else None,
            iface=json_obj(row[8]),
            nic=json_obj(row[9]),
            tcp=json_obj(row[10]),
            dns_ms=row[11],
            pmtu_1492=row[12],
            conntrack=json_obj(row[13]),
            gap_codes=tuple(row[14] or []),
        )
        for row in rows
    ]


def load_machine_service_states(
    conn: "duckdb.DuckDBPyConnection",
    *,
    start: date | None = None,
    end: date | None = None,
    hosts: tuple[str, ...] | None = None,
    units: tuple[str, ...] | None = None,
    refresh_id: str | None = None,
) -> list[Any]:
    """SELECT and hydrate systemd/user-unit samples from ``machine_service_state``."""
    from lynchpin.sources.machine import MachineServiceState

    clauses: list[str] = []
    params: list[Any] = []

    _add_observed_at_filter(clauses, params, start=start, end=end)
    add_in_filter("host", hosts, clauses, params)
    add_in_filter("unit", units, clauses, params)
    if refresh_id is not None:
        clauses.append("refresh_id = ?")
        params.append(refresh_id)

    where = build_where(clauses, params)
    rows = conn.execute(
        f"""
        SELECT
            observed_at, host, boot_id, unit, scope,
            active_state, sub_state, main_pid, control_group,
            memory_current_bytes, memory_anon_bytes, memory_file_bytes,
            memory_kernel_bytes, memory_slab_bytes, memory_sock_bytes,
            memory_shmem_bytes, memory_swapcached_bytes, memory_zswap_bytes,
            memory_zswapped_bytes, cpu_usage_nsec, io_read_bytes, io_write_bytes
        FROM {machine_relation(conn, 'machine_service_state', refresh_id)}
        {where}
        ORDER BY observed_at, scope, unit
        """,
        params,
    ).fetchall()

    return [
        MachineServiceState(
            observed_at=row[0],
            host=row[1],
            boot_id=row[2],
            unit=row[3],
            scope=row[4],
            active_state=row[5],
            sub_state=row[6],
            main_pid=row[7],
            control_group=row[8],
            memory_current_bytes=row[9],
            memory_anon_bytes=row[10],
            memory_file_bytes=row[11],
            memory_kernel_bytes=row[12],
            memory_slab_bytes=row[13],
            memory_sock_bytes=row[14],
            memory_shmem_bytes=row[15],
            memory_swapcached_bytes=row[16],
            memory_zswap_bytes=row[17],
            memory_zswapped_bytes=row[18],
            cpu_usage_nsec=row[19],
            io_read_bytes=row[20],
            io_write_bytes=row[21],
        )
        for row in rows
    ]


def load_machine_process_io_delta_samples(
    conn: "duckdb.DuckDBPyConnection",
    *,
    start: date | None = None,
    end: date | None = None,
    hosts: tuple[str, ...] | None = None,
    refresh_id: str | None = None,
    limit: int | None = None,
) -> list[Any]:
    """SELECT and hydrate bounded per-process I/O delta samples."""
    from lynchpin.sources.machine import MachineProcessIODeltaSample

    clauses: list[str] = []
    params: list[Any] = []

    _add_observed_at_filter(clauses, params, start=start, end=end)
    add_in_filter("host", hosts, clauses, params)
    if refresh_id is not None:
        clauses.append("refresh_id = ?")
        params.append(refresh_id)

    where = build_where(clauses, params)
    sql = f"""
        SELECT
            observed_at, host, boot_id, source_schema_version, interval_s,
            pid, process_start_time_ticks, comm, exe, cgroup, unit, scope,
            command_line, read_bytes_delta, write_bytes_delta,
            cancelled_write_bytes_delta, read_chars_delta, write_chars_delta,
            read_syscalls_delta, write_syscalls_delta, total_bytes_delta,
            total_syscalls_delta
        FROM {machine_relation(conn, 'machine_process_io_delta_sample', refresh_id)}
        {where}
        ORDER BY observed_at, total_bytes_delta DESC, total_syscalls_delta DESC
    """
    if limit is not None:
        sql += " LIMIT ?"
        params.append(max(int(limit), 0))
    rows = conn.execute(sql, params).fetchall()
    return [
        MachineProcessIODeltaSample(
            observed_at=row[0],
            host=row[1],
            boot_id=row[2],
            source_schema_version=int(row[3]),
            interval_s=float(row[4]),
            pid=int(row[5]),
            process_start_time_ticks=row[6],
            comm=row[7],
            exe=row[8],
            cgroup=row[9],
            unit=row[10],
            scope=row[11],
            command_line=row[12],
            read_bytes_delta=int(row[13]),
            write_bytes_delta=int(row[14]),
            cancelled_write_bytes_delta=int(row[15]),
            read_chars_delta=int(row[16]),
            write_chars_delta=int(row[17]),
            read_syscalls_delta=int(row[18]),
            write_syscalls_delta=int(row[19]),
            total_bytes_delta=int(row[20]),
            total_syscalls_delta=int(row[21]),
        )
        for row in rows
    ]


def load_machine_process_memory_samples(
    conn: "duckdb.DuckDBPyConnection",
    *,
    start: date | datetime | None = None,
    end: date | datetime | None = None,
    hosts: tuple[str, ...] | None = None,
    refresh_id: str | None = None,
    limit: int | None = None,
) -> list[Any]:
    """SELECT and hydrate bounded per-process PSS/private memory samples."""
    from lynchpin.sources.machine import MachineProcessMemorySample

    clauses: list[str] = []
    params: list[Any] = []

    _add_observed_at_filter(clauses, params, start=start, end=end)
    add_in_filter("host", hosts, clauses, params)
    if refresh_id is not None:
        clauses.append("refresh_id = ?")
        params.append(refresh_id)

    where = build_where(clauses, params)
    relation = machine_relation(conn, "machine_process_memory_sample", refresh_id)
    present = {column[0] for column in conn.execute(f"SELECT * FROM {relation} LIMIT 0").description}
    allocator_column = "allocator_json" if "allocator_json" in present else "NULL AS allocator_json"
    sql = f"""
        SELECT
            observed_at, host, boot_id, source_schema_version,
            pid, process_start_time_ticks, comm, exe, cgroup, unit, scope,
            command_line, rss_kb, pss_kb, pss_anon_kb, pss_file_kb,
            pss_shmem_kb, private_clean_kb, private_dirty_kb,
            shared_clean_kb, shared_dirty_kb, swap_kb, {allocator_column}
        FROM {relation}
        {where}
        ORDER BY observed_at, pss_kb DESC
    """
    if limit is not None:
        sql += " LIMIT ?"
        params.append(max(int(limit), 0))
    rows = conn.execute(sql, params).fetchall()
    return [
        MachineProcessMemorySample(
            observed_at=row[0],
            host=row[1],
            boot_id=row[2],
            source_schema_version=int(row[3]),
            pid=int(row[4]),
            process_start_time_ticks=row[5],
            comm=row[6],
            exe=row[7],
            cgroup=row[8],
            unit=row[9],
            scope=row[10],
            command_line=row[11],
            rss_kb=int(row[12]),
            pss_kb=int(row[13]),
            pss_anon_kb=row[14],
            pss_file_kb=row[15],
            pss_shmem_kb=row[16],
            private_clean_kb=int(row[17]),
            private_dirty_kb=int(row[18]),
            shared_clean_kb=int(row[19]),
            shared_dirty_kb=int(row[20]),
            swap_kb=int(row[21]),
            allocator_json=row[22],
        )
        for row in rows
    ]


def load_machine_cgroup_memory_samples(
    conn: "duckdb.DuckDBPyConnection",
    *,
    start: date | None = None,
    end: date | None = None,
    hosts: tuple[str, ...] | None = None,
    refresh_id: str | None = None,
    labels: tuple[str, ...] | None = None,
    limit: int | None = None,
) -> list[Any]:
    """SELECT and hydrate aggregate cgroup memory samples."""
    from lynchpin.sources.machine import MachineCgroupMemorySample

    clauses: list[str] = []
    params: list[Any] = []

    _add_observed_at_filter(clauses, params, start=start, end=end)
    add_in_filter("host", hosts, clauses, params)
    add_in_filter("label", labels, clauses, params)
    if refresh_id is not None:
        clauses.append("refresh_id = ?")
        params.append(refresh_id)

    where = build_where(clauses, params)
    fields = {row[0] for row in conn.execute("DESCRIBE machine_cgroup_memory_sample").fetchall()}
    identity = "source_row_id" if "source_row_id" in fields else "NULL"
    sql = f"""
        SELECT
            observed_at, host, boot_id, source_schema_version, label, scope,
            control_group, memory_current_bytes, memory_peak_bytes,
            memory_swap_current_bytes, memory_swap_peak_bytes, memory_high_bytes,
            memory_max_bytes, memory_anon_bytes, memory_file_bytes,
            memory_kernel_bytes, memory_slab_bytes, memory_sock_bytes,
            memory_shmem_bytes, memory_swapcached_bytes, memory_zswap_bytes,
            memory_zswapped_bytes, cgroup_populated, cgroup_frozen,
            cgroup_freeze,
            memory_events_high, memory_events_max,
            memory_events_oom, memory_events_oom_kill, {identity} AS source_row_id
        FROM {machine_relation(conn, 'machine_cgroup_memory_sample', refresh_id)}
        {where}
        ORDER BY observed_at, label
    """
    if limit is not None:
        sql += " LIMIT ?"
        params.append(max(int(limit), 0))
    rows = conn.execute(sql, params).fetchall()
    return [
        MachineCgroupMemorySample(
            observed_at=row[0],
            host=row[1],
            boot_id=row[2],
            source_schema_version=int(row[3]),
            label=row[4],
            scope=row[5],
            control_group=row[6],
            memory_current_bytes=row[7],
            memory_peak_bytes=row[8],
            memory_swap_current_bytes=row[9],
            memory_swap_peak_bytes=row[10],
            memory_high_bytes=row[11],
            memory_max_bytes=row[12],
            memory_anon_bytes=row[13],
            memory_file_bytes=row[14],
            memory_kernel_bytes=row[15],
            memory_slab_bytes=row[16],
            memory_sock_bytes=row[17],
            memory_shmem_bytes=row[18],
            memory_swapcached_bytes=row[19],
            memory_zswap_bytes=row[20],
            memory_zswapped_bytes=row[21],
            cgroup_populated=row[22],
            cgroup_frozen=row[23],
            cgroup_freeze=row[24],
            memory_events_high=row[25],
            memory_events_max=row[26],
            memory_events_oom=row[27],
            memory_events_oom_kill=row[28],
            source_row_id=row[29],
        )
        for row in rows
    ]


_METRIC_SAMPLE_COLUMNS = (
    "observed_at", "host", "boot_id", "source", "source_schema_version",
    "cpu_package_w", "cpu_core_w", "cpu_pkg_c", "cpu_max_core_c",
    "gpu_power_w", "gpu_fan_pct", "gpu_temp_c", "gpu_util_pct",
    "gpu_pstate", "gpu_pcie_gen", "gpu_pcie_width",
    "load_1m",
    "mem_total_mb", "mem_used_mb", "mem_avail_mb", "mem_anon_mb",
    "mem_file_cache_mb", "mem_slab_reclaimable_mb",
    "mem_slab_unreclaimable_mb", "mem_dirty_mb", "mem_writeback_mb",
    "mem_shmem_mb", "swap_used_mb",
    "io_psi_some_avg10", "io_psi_full_avg10",
    "io_psi_some_avg60", "io_psi_some_avg300", "io_psi_some_total_us",
    "io_psi_full_avg60", "io_psi_full_avg300", "io_psi_full_total_us",
    "cpu_psi_some_avg60", "cpu_psi_some_avg300", "cpu_psi_some_total_us",
    "memory_psi_some_avg60", "memory_psi_some_avg300", "memory_psi_some_total_us",
    "memory_psi_full_avg60", "memory_psi_full_avg300", "memory_psi_full_total_us",
    "latency_oversleep_ms", "dstate_task_count", "gap_codes",
    "vmstat_workingset_refault_file", "vmstat_workingset_refault_anon",
    "vmstat_workingset_activate_file", "vmstat_workingset_activate_anon",
    "vmstat_pgscan_kswapd", "vmstat_pgscan_direct",
    "vmstat_pgsteal_kswapd", "vmstat_pgsteal_direct",
    "vmstat_pswpin", "vmstat_pswpout",
    "vmstat_allocstall_normal", "vmstat_allocstall_movable",
    "vmstat_oom_kill",
    "memory_psi_some_avg10", "memory_psi_full_avg10",
)


def promote_machine_metric_samples(
    conn: "duckdb.DuckDBPyConnection",
    *,
    refresh_id: str,
    samples: Iterable[Any],
    delete_existing: bool = True,
) -> int:
    """INSERT machine_metric_sample rows, idempotent on refresh_id.

    ``delete_existing=False`` is the incremental-watermark append path (see
    substrate_promote_machine.py): the caller has already deleted the
    overlapping tail, so rows are inserted directly rather than staged.
    """
    return promote_rows(
        conn,
        table="machine_metric_sample",
        validator=partial(validate_machine_keys, table="machine_metric_sample"),
        columns=_METRIC_SAMPLE_COLUMNS,
        refresh_id=refresh_id,
        rows=samples,
        delete_existing=delete_existing,
        extractor=lambda s: (
            s.observed_at, s.host, s.boot_id, s.source, int(s.source_schema_version),
            s.cpu_package_w, s.cpu_core_w, s.cpu_pkg_c, s.cpu_max_core_c,
            s.gpu_power_w, s.gpu_fan_pct, s.gpu_temp_c, s.gpu_util_pct,
            s.gpu_pstate, s.gpu_pcie_gen, s.gpu_pcie_width,
            s.load_1m,
            s.mem_total_mb, s.mem_used_mb, s.mem_avail_mb, s.mem_anon_mb,
            s.mem_file_cache_mb, s.mem_slab_reclaimable_mb,
            s.mem_slab_unreclaimable_mb, s.mem_dirty_mb, s.mem_writeback_mb,
            s.mem_shmem_mb, s.swap_used_mb,
            s.io_psi_some_avg10, s.io_psi_full_avg10,
            s.io_psi_some_avg60, s.io_psi_some_avg300, s.io_psi_some_total_us,
            s.io_psi_full_avg60, s.io_psi_full_avg300, s.io_psi_full_total_us,
            s.cpu_psi_some_avg60, s.cpu_psi_some_avg300, s.cpu_psi_some_total_us,
            s.memory_psi_some_avg60, s.memory_psi_some_avg300, s.memory_psi_some_total_us,
            s.memory_psi_full_avg60, s.memory_psi_full_avg300, s.memory_psi_full_total_us,
            s.latency_oversleep_ms, s.dstate_task_count, list(s.gap_codes),
            s.vmstat_workingset_refault_file, s.vmstat_workingset_refault_anon,
            s.vmstat_workingset_activate_file, s.vmstat_workingset_activate_anon,
            s.vmstat_pgscan_kswapd, s.vmstat_pgscan_direct,
            s.vmstat_pgsteal_kswapd, s.vmstat_pgsteal_direct,
            s.vmstat_pswpin, s.vmstat_pswpout,
            s.vmstat_allocstall_normal, s.vmstat_allocstall_movable,
            s.vmstat_oom_kill,
            s.memory_psi_some_avg10, s.memory_psi_full_avg10,
        ),
        batch_size=10_000,
    )


_SERVICE_STATE_COLUMNS = (
    "observed_at", "host", "boot_id", "unit", "scope",
    "active_state", "sub_state", "main_pid", "control_group",
    "memory_current_bytes", "memory_anon_bytes", "memory_file_bytes",
    "memory_kernel_bytes", "memory_slab_bytes", "memory_sock_bytes",
    "memory_shmem_bytes", "memory_swapcached_bytes", "memory_zswap_bytes",
    "memory_zswapped_bytes", "cpu_usage_nsec", "io_read_bytes", "io_write_bytes",
)


_PROCESS_IO_DELTA_COLUMNS = (
    "observed_at", "host", "boot_id", "source_schema_version",
    "interval_s", "pid", "process_start_time_ticks", "comm", "exe",
    "cgroup", "unit", "scope", "command_line",
    "read_bytes_delta", "write_bytes_delta", "cancelled_write_bytes_delta",
    "read_chars_delta", "write_chars_delta", "read_syscalls_delta",
    "write_syscalls_delta", "total_bytes_delta", "total_syscalls_delta",
)


_PROCESS_MEMORY_COLUMNS = (
    "observed_at", "host", "boot_id", "source_schema_version",
    "pid", "process_start_time_ticks", "comm", "exe", "cgroup", "unit",
    "scope", "command_line", "rss_kb", "pss_kb", "pss_anon_kb",
    "pss_file_kb", "pss_shmem_kb", "private_clean_kb",
    "private_dirty_kb", "shared_clean_kb", "shared_dirty_kb", "swap_kb", "allocator_json",
)

_CGROUP_MEMORY_COLUMNS = (
    "observed_at", "host", "boot_id", "source_schema_version", "label",
    "scope", "control_group", "memory_current_bytes", "memory_peak_bytes",
    "memory_swap_current_bytes", "memory_swap_peak_bytes", "memory_high_bytes",
    "memory_max_bytes", "memory_anon_bytes", "memory_file_bytes",
    "memory_kernel_bytes", "memory_slab_bytes", "memory_sock_bytes",
    "memory_shmem_bytes", "memory_swapcached_bytes", "memory_zswap_bytes",
    "memory_zswapped_bytes", "cgroup_populated", "cgroup_frozen",
    "cgroup_freeze",
    "memory_events_high", "memory_events_max",
    "memory_events_oom", "memory_events_oom_kill", "source_row_id",
)

_KILL_EVENT_COLUMNS = (
    "observed_at", "host", "boot_id", "source_schema_version", "killer",
    "victim_comm", "victim_pid", "victim_rss_mib", "cgroup_path",
    "oom_score", "raw_line", "source_row_id", "journal_cursor",
)


def promote_machine_process_memory_samples(
    conn: "duckdb.DuckDBPyConnection",
    *,
    refresh_id: str,
    samples: Iterable[Any],
    delete_existing: bool = True,
) -> int:
    """INSERT machine_process_memory_sample rows, idempotent on refresh_id."""
    return promote_rows(
        conn,
        table="machine_process_memory_sample",
        validator=partial(validate_machine_keys, table="machine_process_memory_sample"),
        columns=_PROCESS_MEMORY_COLUMNS,
        refresh_id=refresh_id,
        rows=samples,
        delete_existing=delete_existing,
        extractor=lambda s: (
            s.observed_at, s.host, s.boot_id, int(s.source_schema_version),
            s.pid, s.process_start_time_ticks, s.comm, s.exe, s.cgroup,
            s.unit, s.scope, s.command_line, s.rss_kb, s.pss_kb,
            s.pss_anon_kb, s.pss_file_kb, s.pss_shmem_kb,
            s.private_clean_kb, s.private_dirty_kb,
            s.shared_clean_kb, s.shared_dirty_kb, s.swap_kb, getattr(s, "allocator_json", None),
        ),
        batch_size=10_000,
    )


def promote_machine_cgroup_memory_samples(
    conn: "duckdb.DuckDBPyConnection",
    *,
    refresh_id: str,
    samples: Iterable[Any],
    delete_existing: bool = True,
) -> int:
    """INSERT machine_cgroup_memory_sample rows, idempotent on refresh_id."""
    return promote_rows(
        conn,
        table="machine_cgroup_memory_sample",
        validator=partial(validate_machine_keys, table="machine_cgroup_memory_sample"),
        columns=_CGROUP_MEMORY_COLUMNS,
        refresh_id=refresh_id,
        rows=samples,
        delete_existing=delete_existing,
        extractor=lambda s: (
            s.observed_at, s.host, s.boot_id, int(s.source_schema_version),
            s.label, s.scope, s.control_group, s.memory_current_bytes,
            s.memory_peak_bytes, s.memory_swap_current_bytes,
            s.memory_swap_peak_bytes, s.memory_high_bytes, s.memory_max_bytes,
            s.memory_anon_bytes, s.memory_file_bytes, s.memory_kernel_bytes,
            s.memory_slab_bytes, s.memory_sock_bytes, s.memory_shmem_bytes,
            s.memory_swapcached_bytes, s.memory_zswap_bytes,
            s.memory_zswapped_bytes, s.cgroup_populated, s.cgroup_frozen,
            s.cgroup_freeze,
            s.memory_events_high, s.memory_events_max,
            s.memory_events_oom, s.memory_events_oom_kill, s.source_row_id,
        ),
        batch_size=10_000,
    )


def promote_machine_kill_events(
    conn: "duckdb.DuckDBPyConnection",
    *,
    refresh_id: str,
    events: Iterable[Any],
    delete_existing: bool = True,
) -> int:
    """INSERT machine_kill_event rows, idempotent on refresh_id."""
    return promote_rows(
        conn,
        table="machine_kill_event",
        validator=partial(validate_machine_keys, table="machine_kill_event"),
        columns=_KILL_EVENT_COLUMNS,
        refresh_id=refresh_id,
        rows=events,
        delete_existing=delete_existing,
        extractor=lambda e: (
            e.observed_at, e.host, e.boot_id, int(e.source_schema_version),
            e.killer, e.victim_comm, e.victim_pid, e.victim_rss_mib,
            e.cgroup_path, e.oom_score, e.raw_line, int(e.source_row_id),
            e.journal_cursor,
        ),
        batch_size=10_000,
    )


def load_machine_kill_events(
    conn: "duckdb.DuckDBPyConnection",
    *,
    start: date | None = None,
    end: date | None = None,
    hosts: tuple[str, ...] | None = None,
    killers: tuple[str, ...] | None = None,
    refresh_id: str | None = None,
    limit: int | None = None,
) -> list[Any]:
    """SELECT and hydrate OOM/earlyoom kill events from ``machine_kill_event``."""
    from lynchpin.sources.machine import MachineKillEvent

    clauses: list[str] = []
    params: list[Any] = []

    _add_observed_at_filter(clauses, params, start=start, end=end)
    add_in_filter("host", hosts, clauses, params)
    add_in_filter("killer", killers, clauses, params)
    if refresh_id is not None:
        clauses.append("refresh_id = ?")
        params.append(refresh_id)

    where = build_where(clauses, params)
    sql = f"""
        SELECT
            observed_at, host, boot_id, source_schema_version, killer,
            victim_comm, victim_pid, victim_rss_mib, cgroup_path,
            oom_score, raw_line, source_row_id, journal_cursor
        FROM {machine_relation(conn, 'machine_kill_event', refresh_id)}
        {where}
        ORDER BY observed_at
    """
    if limit is not None:
        sql += " LIMIT ?"
        params.append(max(int(limit), 0))
    rows = conn.execute(sql, params).fetchall()
    return [
        MachineKillEvent(
            observed_at=row[0],
            host=row[1],
            boot_id=row[2],
            source_schema_version=int(row[3]),
            killer=row[4],
            victim_comm=row[5],
            victim_pid=row[6],
            victim_rss_mib=row[7],
            cgroup_path=row[8],
            oom_score=row[9],
            raw_line=row[10],
            source_row_id=int(row[11]),
            journal_cursor=row[12],
        )
        for row in rows
    ]


def promote_machine_process_io_delta_samples(
    conn: "duckdb.DuckDBPyConnection",
    *,
    refresh_id: str,
    samples: Iterable[Any],
    delete_existing: bool = True,
) -> int:
    """INSERT machine_process_io_delta_sample rows, idempotent on refresh_id."""
    return promote_rows(
        conn,
        table="machine_process_io_delta_sample",
        validator=partial(validate_machine_keys, table="machine_process_io_delta_sample"),
        columns=_PROCESS_IO_DELTA_COLUMNS,
        refresh_id=refresh_id,
        rows=samples,
        delete_existing=delete_existing,
        extractor=lambda s: (
            s.observed_at, s.host, s.boot_id, int(s.source_schema_version),
            s.interval_s, s.pid, s.process_start_time_ticks, s.comm, s.exe,
            s.cgroup, s.unit, s.scope, s.command_line,
            s.read_bytes_delta, s.write_bytes_delta,
            s.cancelled_write_bytes_delta, s.read_chars_delta,
            s.write_chars_delta, s.read_syscalls_delta,
            s.write_syscalls_delta, s.total_bytes_delta,
            s.total_syscalls_delta,
        ),
        batch_size=10_000,
    )


def promote_machine_service_states(
    conn: "duckdb.DuckDBPyConnection",
    *,
    refresh_id: str,
    states: Iterable[Any],
    delete_existing: bool = True,
) -> int:
    """INSERT machine_service_state rows, idempotent on refresh_id."""
    return promote_rows(
        conn,
        table="machine_service_state",
        validator=partial(validate_machine_keys, table="machine_service_state"),
        columns=_SERVICE_STATE_COLUMNS,
        refresh_id=refresh_id,
        rows=states,
        delete_existing=delete_existing,
        extractor=lambda s: (
            s.observed_at, s.host, s.boot_id, s.unit, s.scope,
            s.active_state, s.sub_state, s.main_pid, s.control_group,
            s.memory_current_bytes, s.memory_anon_bytes, s.memory_file_bytes,
            s.memory_kernel_bytes, s.memory_slab_bytes, s.memory_sock_bytes,
            s.memory_shmem_bytes, s.memory_swapcached_bytes, s.memory_zswap_bytes,
            s.memory_zswapped_bytes, s.cpu_usage_nsec, s.io_read_bytes,
            s.io_write_bytes,
        ),
        batch_size=50_000,
    )


_GPU_SAMPLE_COLUMNS = (
    "observed_at", "host", "boot_id", "source",
    "gpu_power_w", "gpu_power_limit_w", "gpu_temp_c", "gpu_fan_pct",
    "gpu_util_pct", "gpu_mem_util_pct", "gpu_clock_mhz", "gpu_mem_clock_mhz",
    "gpu_pstate", "gpu_pcie_gen", "gpu_pcie_width", "source_row_id",
)


def promote_machine_gpu_samples(
    conn: "duckdb.DuckDBPyConnection",
    *,
    refresh_id: str,
    samples: Iterable[Any],
    delete_existing: bool = True,
) -> int:
    """INSERT machine_gpu_sample rows, idempotent on refresh_id."""
    return promote_rows(
        conn,
        table="machine_gpu_sample",
        validator=partial(validate_machine_keys, table="machine_gpu_sample"),
        columns=_GPU_SAMPLE_COLUMNS,
        refresh_id=refresh_id,
        rows=samples,
        delete_existing=delete_existing,
        extractor=lambda s: (
            s.observed_at, s.host, s.boot_id, s.source,
            s.gpu_power_w, s.gpu_power_limit_w, s.gpu_temp_c, s.gpu_fan_pct,
            s.gpu_util_pct, s.gpu_mem_util_pct, s.gpu_clock_mhz, s.gpu_mem_clock_mhz,
            s.gpu_pstate, s.gpu_pcie_gen, s.gpu_pcie_width, s.source_row_id,
        ),
        batch_size=50_000,
    )


_NETWORK_SAMPLE_COLUMNS = (
    "observed_at", "host", "boot_id", "source_schema_version",
    "interface", "gateway_ip", "ping", "bloat", "iface", "nic", "tcp",
    "dns_ms", "pmtu_1492", "conntrack", "gap_codes",
)


def promote_machine_network_samples(
    conn: "duckdb.DuckDBPyConnection",
    *,
    refresh_id: str,
    samples: Iterable[Any],
    delete_existing: bool = True,
) -> int:
    """INSERT machine_network_sample rows, idempotent on refresh_id."""
    return promote_rows(
        conn,
        table="machine_network_sample",
        validator=partial(validate_machine_keys, table="machine_network_sample"),
        columns=_NETWORK_SAMPLE_COLUMNS,
        refresh_id=refresh_id,
        rows=samples,
        delete_existing=delete_existing,
        extractor=lambda s: (
            s.observed_at, s.host, s.boot_id, int(s.source_schema_version),
            s.interface, s.gateway_ip,
            json.dumps(s.ping),
            json.dumps(s.bloat) if s.bloat is not None else None,
            json.dumps(s.iface), json.dumps(s.nic), json.dumps(s.tcp),
            s.dns_ms, s.pmtu_1492,
            json.dumps(s.conntrack), list(s.gap_codes),
        ),
    )


MACHINE_PROMOTION_FRESHNESS_TABLES: tuple[tuple[str, str], ...] = (
    ("machine_metric_sample", "metric_sample"),
    ("machine_service_state", "service_state"),
    ("machine_gpu_sample", "gpu_sample"),
    ("machine_network_sample", "network_sample"),
    ("machine_cgroup_memory_sample", "cgroup_memory_sample"),
    ("machine_process_io_delta_sample", "process_io_delta_sample"),
    ("machine_process_memory_sample", "process_memory_sample"),
    ("machine_kill_event", "kill_event"),
)


def load_machine_promotion_freshness(
    conn: "duckdb.DuckDBPyConnection",
    *,
    max_lag_hours: float = 24.0,
    live_db_path: Any = None,
    refresh_id: str | None = None,
    window: tuple[date, date] | None = None,
) -> list[dict[str, Any]]:
    """Compare each machine substrate table's newest row against the live source.

    Returns one entry per table in ``MACHINE_PROMOTION_FRESHNESS_TABLES`` with
    the live SQLite source's ``MAX(observed_at)``, the DuckDB substrate's
    ``MAX(observed_at)`` in one serving logical generation, the lag in
    hours, and a ``stale`` flag when the lag exceeds ``max_lag_hours``. A
    table missing from the live source (not yet captured on this host/schema
    version) is skipped entirely rather than reported stale — missing is
    missing, never zero (see ``lynchpin/core/coverage.py``).

    This exists because substrate promotion can fail silently per-table
    (sinnix-kx4): a promotion crash (e.g. an OOM kill mid-run, or a DuckDB
    write corruption) can leave one table stale for days while sibling
    tables keep refreshing, with no error ever recorded in
    ``substrate_source_status`` — the crash happens before any status write.
    Comparing the substrate directly against the live source catches that
    even when the promotion pipeline itself never got a chance to record a
    failure.
    """
    import time
    from contextlib import closing, nullcontext

    from lynchpin.core.config import get_config
    from lynchpin.core.errors import SourceUnavailableError
    from lynchpin.sources.machine_segments import resolve_machine_sources
    from lynchpin.sources.machine_sqlite import acquire_machine_read_lock, as_utc

    if window is not None and window[1] <= window[0]:
        raise ValueError("historical comparison requires a nonempty half-open window")
    from lynchpin.substrate.snapshots import latest_materialized_refresh_id

    if refresh_id is None:
        refresh_id = latest_materialized_refresh_id(conn, caller="machine_promotion_freshness")
        if refresh_id is None:
            has_runs = conn.execute(
                "SELECT 1 FROM information_schema.tables WHERE table_schema = 'main' "
                "AND table_name = 'substrate_promotion_run'"
            ).fetchone()
            if has_runs and conn.execute("SELECT 1 FROM substrate_promotion_run LIMIT 1").fetchone():
                raise SourceUnavailableError("machine substrate", reason="no serving promotion generation")

    deadline = time.monotonic() + 2.0
    if live_db_path is not None:
        return _file_freshness(conn, Path(live_db_path), max_lag_hours=max_lag_hours, refresh_id=refresh_id,
                               window=window, deadline=deadline, include_empty=False)
    configured = get_config().machine_telemetry_db
    if configured is None:
        raise SourceUnavailableError("machine", reason="telemetry database is not configured")
    try:
        sources = resolve_machine_sources(configured)
    except SourceUnavailableError as exc:
        raise SourceUnavailableError("machine", path=str(configured), reason=f"telemetry database unavailable: {exc}") from exc
    if not sources.segments:
        raise SourceUnavailableError("machine", path=str(configured), reason="telemetry database is missing")
    grouped: dict[str, list[dict[str, Any]]] = {}
    held = acquire_machine_read_lock(sources.current, required=sources.manifest is not None)
    with closing(held) if held is not None else nullcontext():
        for segment in sources.segments:
            segment.validate()
            for entry in _file_freshness(conn, segment.path, max_lag_hours=max_lag_hours, refresh_id=refresh_id,
                                         window=window, deadline=deadline, include_empty=True):
                grouped.setdefault(entry["table"], []).append(entry)
    merged = []
    for entries in grouped.values():
        if len(entries) != len(sources.segments):
            merged.append({"table": entries[0]["table"], "live_table": entries[0]["live_table"],
                           "error": "table is absent from a required telemetry segment", "stale": None})
            continue
        failures = [entry for entry in entries if entry.get("error")]
        if failures:
            merged.append({**failures[0], "stale": None})
            continue
        result = dict(entries[0])
        live_values = [as_utc(entry["live_max_observed_at"]) for entry in entries
                       if entry.get("live_max_observed_at")]
        latest = max((value for value in live_values if value is not None), default=None)
        substrate = as_utc(result["substrate_max_observed_at"]) if result.get("substrate_max_observed_at") else None
        if latest is not None:
            result["live_max_observed_at"] = latest.isoformat()
            result["lag_hours"] = (latest - substrate).total_seconds() / 3600 if substrate else None
            result["stale"] = substrate is None or result["lag_hours"] > max_lag_hours
        if window is not None:
            history_errors = [entry["history_error"] for entry in entries if entry.get("history_error")]
            if history_errors:
                result.update(history_error="; ".join(history_errors), live_window_rows=None,
                              window_row_count_agrees=None)
            else:
                result["live_window_rows"] = sum(entry["live_window_rows"] for entry in entries)
                result["window_row_count_agrees"] = result["live_window_rows"] == result["substrate_window_rows"]
        merged.append(result)
    return merged


def _file_freshness(
    conn: "duckdb.DuckDBPyConnection",
    db_path: Path,
    *,
    max_lag_hours: float,
    refresh_id: str | None,
    window: tuple[date, date] | None,
    deadline: float,
    include_empty: bool,
) -> list[dict[str, Any]]:
    """Freshness of one SQLite file. ``include_empty`` reports tables that
    exist but hold no rows, so per-segment results can be merged."""
    from lynchpin.core.errors import SourceUnavailableError
    from lynchpin.sources.machine_sqlite import as_utc, connect_readonly, latest_observed_at

    if not db_path.is_file():
        raise SourceUnavailableError(
            "machine", path=str(db_path),
            reason="telemetry database is not configured or is not a regular file",
        )
    results: list[dict[str, Any]] = []
    sconn = connect_readonly(db_path)
    try:
        sconn.execute("BEGIN")
        live_tables = {
            row[0]
            for row in sconn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        for duck_table, live_table in MACHINE_PROMOTION_FRESHNESS_TABLES:
            if live_table not in live_tables:
                continue
            try:
                live_max_raw = latest_observed_at(sconn, live_table)
            except sqlite3.Error as exc:
                results.append(
                    {
                        "table": duck_table,
                        "live_table": live_table,
                        "error": str(exc),
                        "stale": False,
                    }
                )
                continue
            live_max = as_utc(live_max_raw) if live_max_raw else None
            if live_max is None:
                if live_max_raw is not None or sconn.execute(f"SELECT 1 FROM {live_table} LIMIT 1").fetchone():
                    results.append({
                        "table": duck_table, "live_table": live_table,
                        "error": "latest live observed_at is invalid", "stale": None,
                    })
                elif window is not None or include_empty:
                    results.append({
                        **(_machine_window_row_counts(
                            conn, sconn, duck_table=duck_table, live_table=live_table,
                            refresh_id=refresh_id, window=window, deadline=deadline,
                        ) if window is not None else {}),
                        "table": duck_table, "live_table": live_table,
                        "refresh_id": refresh_id, "lag_hours": None, "stale": False,
                        "live_max_observed_at": None, "substrate_max_observed_at": None,
                    })
                continue

            try:
                relation = machine_relation(conn, duck_table, refresh_id)
                if refresh_id is not None and relation == duck_table:
                    duck_row = conn.execute(
                        f"SELECT MAX(observed_at) FROM {relation} WHERE refresh_id = ?", [refresh_id],
                    ).fetchone()
                else:
                    duck_row = conn.execute(f"SELECT MAX(observed_at) FROM {relation}").fetchone()
            except Exception as exc:  # e.g. table not yet created by apply_schema
                results.append(
                    {
                        "table": duck_table,
                        "live_table": live_table,
                        "error": str(exc),
                        "stale": False,
                    }
                )
                continue
            duck_max = duck_row[0] if duck_row else None
            if isinstance(duck_max, datetime) and duck_max.tzinfo is None:
                duck_max = duck_max.replace(tzinfo=timezone.utc)

            lag_hours: float | None
            if duck_max is None:
                lag_hours = None
                stale = True
            else:
                lag_value = (live_max - duck_max).total_seconds() / 3600.0
                lag_hours = lag_value
                stale = lag_value > max_lag_hours

            history: dict[str, Any] = {}
            if window is not None:
                history = _machine_window_row_counts(
                    conn, sconn, duck_table=duck_table, live_table=live_table,
                    refresh_id=refresh_id, window=window, deadline=deadline,
                )
            results.append(
                {
                    **history,
                    "table": duck_table,
                    "live_table": live_table,
                    "refresh_id": refresh_id,
                    "live_max_observed_at": live_max.isoformat(),
                    "substrate_max_observed_at": duck_max.isoformat() if duck_max else None,
                    "lag_hours": lag_hours,
                    "stale": stale,
                }
            )
    finally:
        sconn.close()
    return results


def _machine_window_row_counts(
    conn: Any, live: sqlite3.Connection, *, duck_table: str, live_table: str,
    refresh_id: str | None, window: tuple[date, date], deadline: float,
) -> dict[str, Any]:
    """Compare one UTC window; counts agree only about cardinality, not payloads."""
    import time
    from lynchpin.sources.machine_sqlite import time_prefix_index, window_select

    left, right = (datetime.combine(day, datetime.min.time(), timezone.utc) for day in window)
    params = [left.isoformat(), right.isoformat()]
    where = ["observed_at >= ?", "observed_at < ?"]
    sql = f"SELECT COUNT(*) FROM {live_table} WHERE {' AND '.join(where)}"
    indexed = time_prefix_index(live, live_table)
    if indexed is not None:
        prefix, index = indexed
        sql = window_select(live, table=live_table, columns=["COUNT(*)"], where=where,
                            order="1", prefix=prefix, index=index)
    result: dict[str, Any] = {
        "comparison_window_start": window[0].isoformat(),
        "comparison_window_end": window[1].isoformat(),
        "live_window_rows": None, "substrate_window_rows": None,
        "window_row_count_agrees": None,
    }
    # A bounded request must not fall back to reading every retained source row.
    plan = live.execute("EXPLAIN QUERY PLAN " + sql, params).fetchall()
    if not any("SEARCH" in str(row[3]) and "observed_at" in str(row[3]) for row in plan):
        return {**result, "history_error": "live window has no indexed time-range read"}
    if time.monotonic() >= deadline:
        return {**result, "history_error": "live window comparison budget exhausted"}
    live.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
    try:
        result["live_window_rows"] = int(live.execute(sql, params).fetchone()[0])
    except sqlite3.Error as exc:
        return {**result, "history_error": f"live window count unavailable: {exc}"}
    finally:
        live.set_progress_handler(None, 0)
    relation = machine_relation(conn, duck_table, refresh_id)
    filters = ["observed_at >= ?", "observed_at < ?"]
    args: list[Any] = [left, right]
    if refresh_id is not None and relation == duck_table:
        filters.append("refresh_id = ?")
        args.append(refresh_id)
    result["substrate_window_rows"] = int(conn.execute(
        f"SELECT COUNT(*) FROM {relation} WHERE {' AND '.join(filters)}", args,
    ).fetchone()[0])
    result["window_row_count_agrees"] = result["live_window_rows"] == result["substrate_window_rows"]
    return result


__all__ = [
    "load_machine_gpu_samples",
    "load_machine_metric_samples",
    "load_machine_network_samples",
    "load_machine_process_io_delta_samples",
    "load_machine_process_memory_samples",
    "load_machine_cgroup_memory_samples",
    "load_machine_kill_events",
    "load_machine_promotion_freshness",
    "load_machine_service_states",
    "MACHINE_PROMOTION_FRESHNESS_TABLES",
    "promote_machine_gpu_samples",
    "promote_machine_kill_events",
    "promote_machine_metric_samples",
    "promote_machine_network_samples",
    "promote_machine_process_io_delta_samples",
    "promote_machine_process_memory_samples",
    "promote_machine_cgroup_memory_samples",
    "promote_machine_service_states",
]
