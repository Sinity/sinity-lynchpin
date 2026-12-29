"""Machine service-state, metrics, health, telemetry, and window tools."""
from dataclasses import asdict
from datetime import date, datetime
from typing import Any

from lynchpin.analysis.machine.status import machine_status_payload
from lynchpin.core.errors import MaterializationError

from lynchpin.mcp.tools._machine_helpers import (
    _analysis_artifact,
    _artifact_rows,
    _exclusive_end,
    _materialization_window_for_bounds,
    _parse_temporal_bound,
    _required_analysis_artifact,
    _round,
    _timestamp_filter,
)
from lynchpin.mcp.tools._utils import json_safe as _json_safe


def machine_status() -> dict[str, Any]:
    """Summarize current machine-analysis readiness, support, claims, and blockers."""
    return _json_safe(machine_status_payload())


def machine_explain(
    window_hours: float = 24.0,
    end: str | None = None,
    text: bool = False,
) -> dict[str, Any]:
    """Operator-facing narrative of recent machine state (sinnix-6o2).

    Pressure episodes classified via the known-signature detector library,
    kill verdicts, telemetry coverage gaps, health-ledger transitions, and
    week-over-week deltas, from a bounded read-only live-SQLite window (no
    substrate materialization; completes in a few seconds). ``text=True``
    additionally returns the terminal-rendered narrative in ``"text"``.
    """
    from lynchpin.analysis.machine.explain import machine_explain as _machine_explain
    from lynchpin.analysis.machine.explain import render_machine_explain_text

    end_bound = _parse_temporal_bound(end)
    end_dt = end_bound if isinstance(end_bound, datetime) else None
    report = _machine_explain(window_hours=window_hours, end=end_dt)
    payload = _json_safe(report.to_dict())
    payload["source_mode"] = "direct_live_sources"
    payload["substrate_promotion_required"] = False
    if text:
        payload["text"] = render_machine_explain_text(report)
    return payload


def machine_service_io_for_xtask_invocation(
    invocation_id: int,
    limit: int = 20,
    min_total_mib: float = 0.0,
    include_below_processes: bool = False,
    below_top_per_sample: int = 20,
) -> dict[str, Any]:
    """Attribute machine I/O counters for one exact Sinex xtask invocation.

    This reads the Sinex xtask history DB and Sinnix machine telemetry SQLite
    through Lynchpin source APIs. It intentionally does not require DuckDB
    substrate promotion because the high-rate block/cgroup attribution tables
    are already canonical in the machine telemetry SQLite.
    """
    from lynchpin.analysis.machine.service_io import (
        analyze_machine_service_io_for_xtask_invocation,
    )

    report = analyze_machine_service_io_for_xtask_invocation(
        invocation_id,
        limit=limit,
        min_total_mib=min_total_mib,
        include_below_processes=include_below_processes,
        below_top_per_sample=below_top_per_sample,
    )
    return _json_safe(
        {
            **report.to_dict(),
            "source_mode": "direct_live_sources",
            "source_databases": (
                "sinex xtask history SQLite",
                "sinnix machine telemetry SQLite",
            ),
            "substrate_promotion_required": False,
        }
    )


def machine_metrics_daily(
    start: str | None = None,
    end: str | None = None,
    host: str | None = None,
    refresh_id: str | None = None,
) -> list[dict[str, Any]]:
    """Daily machine telemetry rollup from the machine_metric_sample table."""
    from datetime import date as _date

    from lynchpin.substrate.connection import connect, substrate_path
    from lynchpin.substrate.machine import load_machine_metric_daily

    # Import here to allow test patching in the machine module
    from lynchpin.mcp.tools import _utils as machine_module

    start_d = _date.fromisoformat(start) if start else None
    end_d = _date.fromisoformat(end) if end else None
    materialization_end = _exclusive_end(end_d)
    if refresh_id is None:
        machine_module.ensure_substrate_materialized_for_read(
            caller="machine_metrics_daily",
            window=(start_d, materialization_end) if start_d is not None and materialization_end is not None else None,
        )

    with connect(substrate_path(), read_only=True) as conn:
        if refresh_id is None:
            refresh_id = machine_module.best_materialized_refresh_id(conn, "machine_metric_sample", caller="machine_metrics_daily", start=start_d, end=materialization_end)
            if refresh_id is None:
                raise MaterializationError("machine_metrics_daily", reason="no materialized generation covers the requested scope")

        rows = load_machine_metric_daily(
            conn,
            refresh_id=refresh_id,
            start=start_d,
            end=end_d,
            host=host,
        )

    return [
        {
            "date": _json_safe(row[0]),
            "host": row[1],
            "samples": row[2],
            "avg_cpu_package_w": row[3],
            "max_cpu_package_w": row[4],
            "avg_gpu_power_w": row[5],
            "max_gpu_power_w": row[6],
            "avg_io_psi_some_avg10": row[7],
            "max_io_psi_some_avg10": row[8],
            "avg_latency_oversleep_ms": row[9],
            "max_latency_oversleep_ms": row[10],
            "max_dstate_task_count": row[11],
        }
        for row in rows
    ]


def machine_metrics_by_context(
    start: str | None = None,
    end: str | None = None,
    host: str | None = None,
    refresh_id: str | None = None,
) -> list[dict[str, Any]]:
    """Daily machine-metric series segmented by the Layer-1 context vector.

    Splits each day by software_revision (the NixOS generation active at each
    sample, via an ASOF join on activated_at <= observed_at) and hardware_regime
    (GPU PCIe link gen/width), aggregating CPU/GPU power and CPU/IO pressure.
    Use this to compare a metric across generation boundaries or PCIe link
    regimes. ``generation`` is null for samples predating any activation record
    (missing generation telemetry is reported as null, never imputed).
    """
    from datetime import date as _date

    from lynchpin.substrate.connection import connect, substrate_path
    from lynchpin.substrate.machine import load_machine_metric_series_by_context

    # Import here to allow test patching in the machine module
    from lynchpin.mcp.tools import _utils as machine_module

    start_d = _date.fromisoformat(start) if start else None
    end_d = _date.fromisoformat(end) if end else None
    materialization_end = _exclusive_end(end_d)
    if refresh_id is None:
        machine_module.ensure_substrate_materialized_for_read(
            caller="machine_metrics_by_context",
            window=(start_d, materialization_end) if start_d is not None and materialization_end is not None else None,
        )

    with connect(substrate_path(), read_only=True) as conn:
        if refresh_id is None:
            refresh_id = machine_module.best_materialized_refresh_id(
                conn,
                "machine_metric_sample",
                caller="machine_metrics_by_context", start=start_d, end=materialization_end,
            )
            if refresh_id is None:
                raise MaterializationError("machine_metrics_by_context", reason="no materialized generation covers the requested scope")
        generations_refresh_id = machine_module.best_materialized_refresh_id(
            conn,
            "sinnix_generation",
            caller="machine_metrics_by_context.generations",
        )

        rows = load_machine_metric_series_by_context(
            conn,
            refresh_id=refresh_id,
            generations_refresh_id=generations_refresh_id,
            start=start_d,
            end=end_d,
            host=host,
        )

    return [
        {
            "day": _json_safe(row[0]),
            "generation": row[1],
            "sinnix_revision": row[2],
            "gpu_pcie_gen": row[3],
            "gpu_pcie_width": row[4],
            "samples": row[5],
            "avg_cpu_package_w": row[6],
            "avg_gpu_power_w": row[7],
            "avg_io_psi_full_avg10": row[8],
            "max_io_psi_full_avg10": row[9],
            "avg_cpu_psi_some_avg60": row[10],
        }
        for row in rows
    ]


def _machine_materialization_health_payload() -> dict[str, Any]:
    payload = _analysis_artifact("machine_analysis_readiness.json")
    report = _analysis_artifact("machine_analysis_materialization_report.json")
    if payload is None:
        return {"summary": {"status": "missing"}, "dimensions": [], "latest_materialization_report": report}
    dimensions = [row for row in payload.get("dimensions", []) if isinstance(row, dict)]
    status_counts: dict[str, int] = {}
    for row in dimensions:
        status = str(row.get("status") or "unknown")
        status_counts[status] = status_counts.get(status, 0) + 1
    health = "stable" if dimensions and set(status_counts) <= {"stable"} else "degraded"
    return {
        "summary": {
            "status": health,
            "generated_at_utc": payload.get("generated_at_utc"),
            "dimension_count": len(dimensions),
            "by_status": dict(sorted(status_counts.items())),
            "caveats": payload.get("caveats", []),
        },
        "dimensions": dimensions,
        "latest_materialization_report": report,
    }


def machine_materialization_health() -> dict[str, Any]:
    """Summarize machine-analysis materialization health from readiness dimensions."""
    return _machine_materialization_health_payload()


def machine_calibration_fixtures(kind: str | None = None, status: str | None = None) -> dict[str, Any]:
    """Read deterministic calibration fixtures for causal-infra guardrails."""
    payload = _analysis_artifact("machine_calibration_fixtures.json")
    if payload is None:
        return {"summary": {"status": "missing"}, "fixtures": []}
    rows = [row for row in payload.get("fixtures", []) if isinstance(row, dict)]
    if kind:
        rows = [row for row in rows if row.get("fixture_kind") == kind]
    if status:
        rows = [row for row in rows if row.get("status") == status]
    return {
        "summary": {
            "generated_at_utc": payload.get("generated_at_utc"),
            "generated_for": payload.get("generated_for"),
            "fixture_count": payload.get("fixture_count", len(rows)),
            "by_status": payload.get("by_status", {}),
            "caveats": payload.get("caveats", []),
        },
        "fixtures": rows,
    }


def machine_measurement_system(kind: str | None = None, status: str | None = None) -> dict[str, Any]:
    """Read measurement-system diagnostics for machine causal analysis."""
    payload = _analysis_artifact("machine_measurement_system.json")
    if payload is None:
        return {"summary": {"status": "missing"}, "checks": []}
    rows = [row for row in payload.get("checks", []) if isinstance(row, dict)]
    if kind:
        rows = [row for row in rows if row.get("check_kind") == kind]
    if status:
        rows = [row for row in rows if row.get("status") == status]
    return {
        "summary": {
            "generated_at_utc": payload.get("generated_at_utc"),
            "generated_for": payload.get("generated_for"),
            "check_count": payload.get("check_count", len(rows)),
            "by_status": payload.get("by_status", {}),
            "caveats": payload.get("caveats", []),
        },
        "checks": rows,
    }


def machine_context_windows(
    start: str | None = None,
    end: str | None = None,
    project: str | None = None,
    source: str | None = None,
    has_episodes: bool | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    """Read machine/work context windows from the materialized artifact."""
    payload = _required_analysis_artifact("machine_context_windows.json")
    windows = [row for row in payload.get("windows", []) if isinstance(row, dict)]
    rows = []
    for row in windows:
        _proj_raw = row.get("projects")
        projects: list[Any] = _proj_raw if isinstance(_proj_raw, list) else []
        episode_count = int(row.get("episode_count") or 0)
        if project is not None and project not in projects:
            continue
        if source is not None and row.get("source") != source:
            continue
        if has_episodes is not None and bool(episode_count) is not has_episodes:
            continue
        if not _timestamp_filter(row, start=start, end=end, start_key="started_at", end_key="ended_at"):
            continue
        rows.append(row)
    rows.sort(key=lambda row: (str(row.get("started_at") or ""), str(row.get("source") or ""), str(row.get("window_id") or "")))
    return rows[:max(limit, 0)]


def machine_telemetry_analysis(section: str = "daily", limit: int = 100) -> dict[str, Any]:
    """Read the materialized machine telemetry analysis artifact."""
    payload = _analysis_artifact("machine_telemetry_analysis.json")
    if payload is None:
        return {"summary": {"status": "missing"}, "rows": []}
    valid_sections = {
        "daily",
        "memory_breakdown",
        "signals",
        "hardware_regimes",
        "correlations",
    }
    selected = section if section in valid_sections else "daily"
    rows = _artifact_rows(payload, selected)
    summary = {
        "generated_at_utc": payload.get("generated_at_utc"),
        "coverage": payload.get("coverage", {}),
        "section": selected,
        "row_count": len(rows),
        "caveats": payload.get("caveats", []),
    }
    return {"summary": summary, "rows": rows[:max(limit, 0)]}


def machine_memory_breakdown(
    start: str | None = None,
    end: str | None = None,
    host: str | None = None,
    refresh_id: str | None = None,
    limit: int | None = None,
) -> dict[str, Any]:
    """Return recent decomposed memory samples from machine_metric_sample."""
    from lynchpin.substrate.connection import connect, substrate_path
    from lynchpin.substrate.machine import load_machine_memory_breakdown

    # Import here to allow test patching in the machine module
    from lynchpin.mcp.tools import _utils as machine_module

    start_bound = _parse_temporal_bound(start)
    end_bound = _parse_temporal_bound(end)
    if refresh_id is None and (
        isinstance(start_bound, datetime) or isinstance(end_bound, datetime)
    ):
        rows = _live_memory_breakdown_rows(
            start=start_bound,
            end=end_bound,
            host=host,
            limit=limit,
        )
        return {
            "summary": {
                "refresh_id": None,
                "row_count": len(rows),
                "schema": "schema-v4 memory split when source_schema_version >= 4",
                "source_mode": "direct_live_machine_telemetry",
            },
            "rows": rows,
        }

    materialization_window = _materialization_window_for_bounds(start_bound, end_bound)
    if refresh_id is None:
        machine_module.ensure_substrate_materialized_for_read(
            caller="machine_memory_breakdown",
            window=materialization_window,
        )

    with connect(substrate_path(), read_only=True) as conn:
        if refresh_id is None:
            refresh_id = machine_module.best_materialized_refresh_id(
                conn,
                "machine_metric_sample",
                caller="machine_memory_breakdown", start=start_bound.date() if isinstance(start_bound, datetime) else start_bound, end=_exclusive_end(end_bound.date() if isinstance(end_bound, datetime) else end_bound),
            )
            if refresh_id is None:
                raise MaterializationError("machine_memory_breakdown", reason="no materialized generation covers the requested scope")
        rows = load_machine_memory_breakdown(
            conn,
            refresh_id=refresh_id,
            start=start_bound,
            end=end_bound,
            host=host,
            limit=limit,
        )

    for row in rows:
        row["observed_at"] = _json_safe(row.get("observed_at"))
    return {
        "summary": {
            "refresh_id": refresh_id,
            "row_count": len(rows),
            "schema": "schema-v4 memory split when source_schema_version >= 4",
        },
        "rows": rows,
    }


def _live_memory_breakdown_rows(
    *,
    start: date | datetime | None,
    end: date | datetime | None,
    host: str | None,
    limit: int | None,
) -> list[dict[str, Any]]:
    """Return memory rows from the live SQLite source for exact recent windows."""
    from lynchpin.sources.machine import metric_samples

    start_day = start.date() if isinstance(start, datetime) else start
    end_day = end.date() if isinstance(end, datetime) else end
    rows: list[dict[str, Any]] = []
    for sample in metric_samples(start=start_day, end=end_day):
        if host is not None and sample.host != host:
            continue
        if isinstance(start, datetime) and sample.observed_at < _comparable_bound(start):
            continue
        if isinstance(end, datetime) and sample.observed_at > _comparable_bound(end):
            continue
        row = asdict(sample)
        row["observed_at"] = _json_safe(row["observed_at"])
        rows.append(row)
    rows.sort(key=lambda row: str(row["observed_at"]), reverse=True)
    if limit is not None:
        return rows[: max(int(limit), 0)]
    return rows


def _comparable_bound(bound: datetime) -> datetime:
    if bound.tzinfo is not None:
        return bound
    return bound.replace(tzinfo=datetime.now().astimezone().tzinfo)


def machine_pressure_explain(
    start: str | None = None,
    end: str | None = None,
    host: str | None = None,
    refresh_id: str | None = None,
    focus: str = "io",
    limit: int = 5,
    window_minutes: int = 5,
    top_n: int = 8,
) -> dict[str, Any]:
    """Explain pressure windows by joining memory split, service RSS, process I/O, and process PSS."""
    from lynchpin.substrate.connection import connect, substrate_path
    from lynchpin.substrate.machine import load_machine_pressure_explainer

    # Import here to allow test patching in the machine module.
    from lynchpin.mcp.tools import _utils as machine_module

    start_bound = _parse_temporal_bound(start)
    end_bound = _parse_temporal_bound(end)
    materialization_window = _materialization_window_for_bounds(start_bound, end_bound)
    if refresh_id is None:
        machine_module.ensure_substrate_materialized_for_read(
            caller="machine_pressure_explain",
            window=materialization_window,
        )

    with connect(substrate_path(), read_only=True) as conn:
        if refresh_id is None:
            refresh_id = machine_module.best_materialized_refresh_id(
                conn,
                "machine_metric_sample",
                caller="machine_pressure_explain", start=start_bound.date() if isinstance(start_bound, datetime) else start_bound, end=_exclusive_end(end_bound.date() if isinstance(end_bound, datetime) else end_bound),
            )
            if refresh_id is None:
                raise MaterializationError("machine_pressure_explain", reason="no materialized generation covers the requested scope")
        windows = load_machine_pressure_explainer(
            conn,
            refresh_id=refresh_id,
            start=start_bound,
            end=end_bound,
            host=host,
            focus=focus,
            limit=limit,
            window_minutes=window_minutes,
            top_n=top_n,
        )

    return _json_safe(
        {
            "summary": {
                "refresh_id": refresh_id,
                "row_count": len(windows),
                "focus": focus,
                "window_minutes": window_minutes,
                "top_n": top_n,
                "joins": [
                    "machine_metric_sample",
                    "machine_service_state",
                    "machine_process_io_delta_sample",
                    "machine_process_memory_sample",
                ],
            },
            "windows": windows,
        }
    )


def _classify_pressure(latest: dict[str, Any], process_rows: list[dict[str, Any]]) -> str:
    if not latest and not process_rows:
        return "instrumentation-gap"
    mem_avail = latest.get("mem_avail_mb") or 0
    mem_total = latest.get("mem_total_mb") or 0
    swap_used = latest.get("swap_used_mb") or 0
    memory_full = latest.get("memory_psi_full_avg60") or 0
    anon = latest.get("mem_anon_mb") or 0
    file_cache = latest.get("mem_file_cache_mb") or 0
    if swap_used > 0 and (memory_full > 1 or (mem_total and mem_avail / mem_total < 0.2)):
        return "swap-pressure"
    if memory_full > 1:
        return "process-heavy" if anon >= file_cache else "io-thrash"
    if file_cache > anon and mem_avail > 8192:
        return "cache-heavy"
    return "ok"


def _process_workload_class(row: dict[str, Any]) -> str:
    text = " ".join(
        str(row.get(key) or "").lower()
        for key in ("comm", "unit", "command_line")
    )
    if any(token in text for token in ("chrome", "chromium", "firefox")):
        return "browser"
    if any(token in text for token in ("hyprland", "kitty", "noctalia", "quickshell")):
        return "desktop-terminal"
    if any(token in text for token in ("codex", "claude", "gemini", "mcp")):
        return "agent"
    if any(token in text for token in ("nix", "cargo", "rustc", "cc1", "ld")):
        return "build"
    if any(token in text for token in ("serena", "codebase-memory")):
        return "semantic-tools"
    if any(token in text for token in ("lynchpin", "polylogue")):
        return "evidence-tools"
    return "other"


def _group_process_memory_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    grouped: dict[str, dict[str, Any]] = {}
    for row in rows:
        workload_class = _process_workload_class(row)
        group = grouped.setdefault(
            workload_class,
            {
                "workload_class": workload_class,
                "process_count": 0,
                "pss_mib": 0.0,
                "private_mib": 0.0,
                "top_process": None,
            },
        )
        group["process_count"] += 1
        group["pss_mib"] += float(row.get("pss_mib") or 0.0)
        group["private_mib"] += float(row.get("private_mib") or 0.0)
        if group["top_process"] is None or float(row.get("pss_mib") or 0.0) > float(group["top_process"].get("pss_mib") or 0.0):
            group["top_process"] = {
                "comm": row.get("comm"),
                "unit": row.get("unit"),
                "pss_mib": row.get("pss_mib"),
            }
    return [
        {
            **group,
            "pss_mib": _round(group["pss_mib"], 1),
            "private_mib": _round(group["private_mib"], 1),
        }
        for group in sorted(grouped.values(), key=lambda item: item["pss_mib"], reverse=True)
    ]


def _memory_accounting(latest: dict[str, Any], process_rows: list[dict[str, Any]]) -> dict[str, Any]:
    mem_total = float(latest.get("mem_total_mb") or 0.0)
    mem_avail = float(latest.get("mem_avail_mb") or 0.0)
    mem_used = float(latest.get("mem_used_mb") or 0.0)
    mem_anon = float(latest.get("mem_anon_mb") or 0.0)
    file_cache = float(latest.get("mem_file_cache_mb") or 0.0)
    slab_reclaimable = float(latest.get("mem_slab_reclaimable_mb") or 0.0)
    slab_unreclaimable = float(latest.get("mem_slab_unreclaimable_mb") or 0.0)
    swap_used = float(latest.get("swap_used_mb") or 0.0)
    top_pss = sum(float(row.get("pss_mib") or 0.0) for row in process_rows)
    top_private = sum(float(row.get("private_mib") or 0.0) for row in process_rows)
    reclaimable = file_cache + slab_reclaimable
    finite_pressure_mb = mem_total - mem_avail if mem_total else mem_used
    return {
        "mem_total_mb": _round(mem_total, 1) if mem_total else None,
        "mem_used_mb": _round(mem_used, 1) if latest else None,
        "mem_avail_mb": _round(mem_avail, 1) if latest else None,
        "mem_avail_percent": _round((mem_avail / mem_total) * 100, 1)
        if mem_total
        else None,
        "finite_pressure_mb": _round(finite_pressure_mb, 1) if latest else None,
        "anon_mb": _round(mem_anon, 1) if latest else None,
        "reclaimable_cache_mb": _round(reclaimable, 1) if latest else None,
        "file_cache_mb": _round(file_cache, 1) if latest else None,
        "slab_reclaimable_mb": _round(slab_reclaimable, 1) if latest else None,
        "slab_unreclaimable_mb": _round(slab_unreclaimable, 1) if latest else None,
        "swap_used_mb": _round(swap_used, 1) if latest else None,
        "top_process_pss_mb": _round(top_pss, 1),
        "top_process_private_mb": _round(top_private, 1),
        "top_process_pss_vs_anon_percent": _round((top_pss / mem_anon) * 100, 1)
        if mem_anon
        else None,
        "top_process_sample_count": len(process_rows),
    }


def machine_pressure_report(
    start: str | None = None,
    end: str | None = None,
    host: str | None = None,
    refresh_id: str | None = None,
    window_minutes: int = 5,
    window_limit: int = 3,
    top_n: int = 8,
) -> dict[str, Any]:
    """Compact machine pressure report with memory decomposition and PSS attribution."""
    from lynchpin.substrate.connection import connect, substrate_path
    from lynchpin.substrate.machine import (
        load_machine_memory_breakdown,
        load_machine_pressure_explainer,
        load_machine_process_memory_samples,
    )

    from lynchpin.mcp.tools import _utils as machine_module

    start_bound = _parse_temporal_bound(start)
    end_bound = _parse_temporal_bound(end)
    materialization_window = _materialization_window_for_bounds(start_bound, end_bound)
    if refresh_id is None:
        machine_module.ensure_substrate_materialized_for_read(
            caller="machine_pressure_report",
            window=materialization_window,
        )

    with connect(substrate_path(), read_only=True) as conn:
        if refresh_id is None:
            refresh_id = machine_module.best_materialized_refresh_id(
                conn,
                "machine_metric_sample",
                caller="machine_pressure_report", start=start_bound.date() if isinstance(start_bound, datetime) else start_bound, end=_exclusive_end(end_bound.date() if isinstance(end_bound, datetime) else end_bound),
            )
            if refresh_id is None:
                raise MaterializationError("machine_pressure_report", reason="no materialized generation covers the requested scope")
        memory = load_machine_memory_breakdown(
            conn,
            refresh_id=refresh_id,
            start=start_bound,
            end=end_bound,
            host=host,
            limit=1,
        )
        worst_windows = {
            focus: load_machine_pressure_explainer(
                conn,
                refresh_id=refresh_id,
                start=start_bound,
                end=end_bound,
                host=host,
                focus=focus,
                limit=window_limit,
                window_minutes=window_minutes,
                top_n=top_n,
            )
            for focus in ("io", "memory", "cache", "swap")
        }
        processes = load_machine_process_memory_samples(
            conn,
            refresh_id=refresh_id,
            start=start_bound,
            end=end_bound,
            hosts=(host,) if host else None,
            limit=max(int(top_n), 0),
        )

    process_rows = [
        {
            "observed_at": sample.observed_at,
            "pid": sample.pid,
            "comm": sample.comm,
            "unit": sample.unit,
            "scope": sample.scope,
            "rss_mib": _round(sample.rss_kb / 1024, 1),
            "pss_mib": _round(sample.pss_kb / 1024, 1),
            "pss_anon_mib": _round(sample.pss_anon_kb / 1024, 1)
            if sample.pss_anon_kb is not None
            else None,
            "pss_file_mib": _round(sample.pss_file_kb / 1024, 1)
            if sample.pss_file_kb is not None
            else None,
            "pss_shmem_mib": _round(sample.pss_shmem_kb / 1024, 1)
            if sample.pss_shmem_kb is not None
            else None,
            "private_mib": _round(
                (sample.private_clean_kb + sample.private_dirty_kb) / 1024,
                1,
            ),
            "shared_mib": _round(
                (sample.shared_clean_kb + sample.shared_dirty_kb) / 1024,
                1,
            ),
            "swap_mib": _round(sample.swap_kb / 1024, 1),
            "command_line": sample.command_line,
        }
        for sample in processes
    ]
    latest = memory[0] if memory else {}
    missing_window_pss = any(
        not window.get("top_processes_by_pss")
        for windows in worst_windows.values()
        for window in windows
    )
    caveats = [
        "PSS/private attribution comes from promoted process smaps_rollup samples; "
        "kernel page cache remains host-level and is not fully assignable to a process.",
        "High mem_used can be mostly reclaimable file/slab cache; use mem_avail and PSI for pressure.",
    ]
    if missing_window_pss:
        caveats.append(
            "Some pressure windows have no process-PSS rows; they likely predate continuous process-memory capture or fall outside retained top-N samples."
        )
    return _json_safe(
        {
            "summary": {
                "refresh_id": refresh_id,
                "status": "ok" if latest or process_rows else "empty",
                "classification": _classify_pressure(latest, process_rows),
                "memory_rows": len(memory),
                "process_rows": len(process_rows),
                "window_limit": window_limit,
                "window_minutes": window_minutes,
                "top_n": top_n,
                "joins": [
                    "machine_metric_sample",
                    "machine_service_state",
                    "machine_process_io_delta_sample",
                    "machine_process_memory_sample",
                ],
            },
            "memory": latest,
            "worst_windows": worst_windows,
            "top_processes_by_pss": process_rows,
            "process_memory_groups": _group_process_memory_rows(process_rows),
            "memory_accounting": _memory_accounting(latest, process_rows),
            "interpretation": {
                "mem_used_mb": latest.get("mem_used_mb"),
                "mem_avail_mb": latest.get("mem_avail_mb"),
                "mem_anon_mb": latest.get("mem_anon_mb"),
                "mem_file_cache_mb": latest.get("mem_file_cache_mb"),
                "swap_used_mb": latest.get("swap_used_mb"),
                "memory_psi_full_avg60": latest.get("memory_psi_full_avg60"),
            },
            "caveats": caveats,
        }
    )


def machine_below_analysis(section: str = "system", capture_id: str | None = None, limit: int = 100) -> dict[str, Any]:
    """Read materialized below system/process/cgroup summaries."""
    payload = _analysis_artifact("machine_below_analysis.json")
    if payload is None:
        return {"summary": {"status": "missing"}, "rows": []}
    section_map = {"system": "system", "processes": "top_processes", "cgroups": "top_cgroups"}
    selected = section_map.get(section, "system")
    rows = _artifact_rows(payload, selected)
    if capture_id is not None:
        rows = [row for row in rows if row.get("capture_id") == capture_id]
    summary = {
        "generated_at_utc": payload.get("generated_at_utc"),
        "window_count": payload.get("window_count"),
        "live_store": payload.get("live_store", {}),
        "section": section,
        "row_count": len(rows),
        "top_process_count": payload.get("top_process_count"),
        "top_cgroup_count": payload.get("top_cgroup_count"),
        "caveats": payload.get("caveats", []),
    }
    return {"summary": summary, "rows": rows[:max(limit, 0)]}


def machine_work_state_windows(
    pressure_state: str | None = None,
    work_state: str | None = None,
    project: str | None = None,
    limit: int = 100,
) -> dict[str, Any]:
    """Read segmented machine/work state windows from the materialized artifact."""
    payload = _analysis_artifact("machine_work_state_windows.json")
    if payload is None:
        return {"summary": {"status": "missing"}, "windows": []}
    rows = _artifact_rows(payload, "windows")
    if pressure_state is not None:
        rows = [row for row in rows if row.get("pressure_state") == pressure_state]
    if work_state is not None:
        rows = [row for row in rows if row.get("work_state") == work_state]
    if project is not None:
        rows = [
            row for row in rows
            if project in (_p if isinstance(_p := row.get("projects"), list) else [])
        ]
    summary = {
        "generated_at_utc": payload.get("generated_at_utc"),
        "generated_for": payload.get("generated_for", {}),
        "window_count": payload.get("window_count", len(rows)),
        "pressure_state_counts": payload.get("pressure_state_counts", {}),
        "work_state_counts": payload.get("work_state_counts", {}),
        "hardware_regime_counts": payload.get("hardware_regime_counts", {}),
        "repo_state_counts": payload.get("repo_state_counts", {}),
        "filters": {"pressure_state": pressure_state, "work_state": work_state, "project": project},
        "filtered_count": len(rows),
        "caveats": payload.get("caveats", []),
    }
    rows.sort(key=lambda row: str(row.get("started_at") or ""))
    return {"summary": summary, "windows": rows[:max(limit, 0)]}


def machine_service_state_summary(
    start: str | None = None,
    end: str | None = None,
    host: str | None = None,
    unit: str | None = None,
    refresh_id: str | None = None,
) -> list[dict[str, Any]]:
    """Summarize sampled systemd/user-unit state from machine_service_state."""
    from datetime import date as _date

    from lynchpin.substrate.connection import connect, substrate_path
    from lynchpin.substrate.machine import load_machine_service_state_summary

    # Import here to allow test patching in the machine module
    from lynchpin.mcp.tools import _utils as machine_module

    start_d = _date.fromisoformat(start) if start else None
    end_d = _date.fromisoformat(end) if end else None
    materialization_end = _exclusive_end(end_d)
    if refresh_id is None:
        machine_module.ensure_substrate_materialized_for_read(
            caller="machine_service_state_summary",
            window=(start_d, materialization_end) if start_d is not None and materialization_end is not None else None,
        )

    with connect(substrate_path(), read_only=True) as conn:
        if refresh_id is None:
            refresh_id = machine_module.best_materialized_refresh_id(
                conn,
                "machine_service_state",
                caller="machine_service_state_summary", start=start_d, end=materialization_end,
            )
            if refresh_id is None:
                raise MaterializationError("machine_service_state_summary", reason="no materialized generation covers the requested scope")

        rows = load_machine_service_state_summary(
            conn,
            refresh_id=refresh_id,
            start=start_d,
            end=end_d,
            host=host,
            unit=unit,
        )

    return [
        {
            "host": row[0],
            "unit": row[1],
            "scope": row[2],
            "samples": row[3],
            "active_samples": row[4],
            "max_memory_current_bytes": row[5],
            "max_memory_anon_bytes": row[6],
            "max_memory_file_bytes": row[7],
            "max_memory_kernel_bytes": row[8],
            "cpu_usage_delta_nsec": row[9],
            "io_read_delta_bytes": row[10],
            "io_write_delta_bytes": row[11],
            "first_observed_at": _json_safe(row[12]),
            "last_observed_at": _json_safe(row[13]),
            "last_cpu_usage_nsec": row[14],
            "last_io_read_bytes": row[15],
            "last_io_write_bytes": row[16],
        }
        for row in rows
    ]


def machine_gap_summary(
    threshold_pct: float | None = None,
) -> dict[str, Any]:
    """Return per-(table, gap_code) share of recent telemetry rows that
    recorded each code, plus any code exceeding the regression threshold.

    Reads the materialized ``machine_gap_summary.json`` artifact produced
    by the daily materialization DAG; use ``threshold_pct`` to re-filter the
    ``regressions`` list to a stricter share than what the artifact was
    computed at.
    """
    payload = _analysis_artifact("machine_gap_summary.json")
    if payload is None:
        return {"summary": {"status": "missing"}, "counts": [], "regressions": []}

    counts = [row for row in payload.get("counts", []) if isinstance(row, dict)]
    regressions = [row for row in payload.get("regressions", []) if isinstance(row, dict)]
    if threshold_pct is not None:
        regressions = [r for r in regressions if float(r.get("share_pct") or 0) >= threshold_pct]

    summary = {
        "generated_for": payload.get("generated_for", {}),
        "generated_at_utc": payload.get("generated_at_utc"),
        "count_total": len(counts),
        "regression_count": len(regressions),
        "effective_threshold_pct": threshold_pct
        if threshold_pct is not None
        else payload.get("generated_for", {}).get("regression_pct"),
    }
    return {"summary": summary, "counts": counts, "regressions": regressions}


def machine_metrics(
    by: str = "daily",
    start: str | None = None,
    end: str | None = None,
    host: str | None = None,
    refresh_id: str | None = None,
) -> Any:
    """Machine telemetry metrics. by: daily, context, memory, pressure, pressure_report."""
    if by == "daily":
        return machine_metrics_daily(start=start, end=end, host=host, refresh_id=refresh_id)
    if by == "context":
        return machine_metrics_by_context(start=start, end=end, host=host, refresh_id=refresh_id)
    if by == "memory":
        return machine_memory_breakdown(
            start=start,
            end=end,
            host=host,
            refresh_id=refresh_id,
        )
    if by == "pressure":
        return machine_pressure_explain(
            start=start,
            end=end,
            host=host,
            refresh_id=refresh_id,
        )
    if by == "pressure_report":
        return machine_pressure_report(
            start=start,
            end=end,
            host=host,
            refresh_id=refresh_id,
        )
    return {"error": f"unknown by {by!r}. choices: daily, context, memory, pressure, pressure_report"}


def machine_service(
    view: str = "state_summary",
    invocation_id: int | None = None,
    start: str | None = None,
    end: str | None = None,
    host: str | None = None,
    unit: str | None = None,
    refresh_id: str | None = None,
    limit: int = 20,
    min_total_mib: float = 0.0,
    include_below_processes: bool = False,
    below_top_per_sample: int = 20,
) -> Any:
    """Machine service data. view: state_summary (current service state summary), io_for_xtask (service I/O for a specific xtask invocation; use invocation_id to specify)."""
    if view == "state_summary":
        return machine_service_state_summary(start=start, end=end, host=host, unit=unit, refresh_id=refresh_id)
    if view == "io_for_xtask":
        if invocation_id is None:
            return {"error": "invocation_id is required for view=io_for_xtask"}
        return machine_service_io_for_xtask_invocation(
            invocation_id=invocation_id,
            limit=limit,
            min_total_mib=min_total_mib,
            include_below_processes=include_below_processes,
            below_top_per_sample=below_top_per_sample,
        )
    return {"error": f"unknown view {view!r}. choices: state_summary, io_for_xtask"}


def machine_windows(
    view: str = "context",
    start: str | None = None,
    end: str | None = None,
    project: str | None = None,
    source: str | None = None,
    has_episodes: bool | None = None,
    pressure_state: str | None = None,
    work_state: str | None = None,
    limit: int = 100,
) -> Any:
    """Machine time-window data. view: context (context windows), work_state (work state windows)."""
    if view == "context":
        return machine_context_windows(
            start=start,
            end=end,
            project=project,
            source=source,
            has_episodes=has_episodes,
            limit=limit,
        )
    if view == "work_state":
        return machine_work_state_windows(
            pressure_state=pressure_state,
            work_state=work_state,
            project=project,
            limit=limit,
        )
    return {"error": f"unknown view {view!r}. choices: context, work_state"}
