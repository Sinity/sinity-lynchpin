"""Machine work observations and mining tools."""
from typing import Any

from lynchpin.mcp.tools._machine_helpers import (
    _analysis_artifact,
    _artifact_rows,
    _best_refresh_or_none,
    _ensure_work_observation_substrate_for_read,
    _exclusive_end,
    _json_safe,
    _round,
    _workflow_mechanics_artifact_payload,
)


def machine_observational_deltas(
    tool: str | None = None,
    work_state: str | None = None,
    pressure_state: str | None = None,
    limit: int = 100,
) -> dict[str, Any]:
    """Read observational command-duration deltas by work/pressure cohort."""
    payload = _analysis_artifact("machine_observational_deltas.json")
    if payload is None:
        return {"summary": {"status": "missing"}, "deltas": [], "cohorts": []}
    deltas = _artifact_rows(payload, "deltas")
    cohorts = _artifact_rows(payload, "cohorts")

    def keep(row: dict[str, Any]) -> bool:
        return (
            (tool is None or row.get("tool") == tool)
            and (work_state is None or row.get("work_state") == work_state)
            and (pressure_state is None or row.get("pressure_state") == pressure_state)
        )

    deltas = [row for row in deltas if keep(row)]
    cohorts = [row for row in cohorts if keep(row)]
    deltas.sort(key=lambda row: float(row.get("median_delta_seconds") or 0), reverse=True)
    summary = {
        "generated_at_utc": payload.get("generated_at_utc"),
        "generated_for": payload.get("generated_for", {}),
        "cohort_count": payload.get("cohort_count", len(cohorts)),
        "delta_count": payload.get("delta_count", len(deltas)),
        "filters": {"tool": tool, "work_state": work_state, "pressure_state": pressure_state},
        "filtered_delta_count": len(deltas),
        "filtered_cohort_count": len(cohorts),
        "caveats": payload.get("caveats", []),
    }
    return {"summary": summary, "deltas": deltas[:max(limit, 0)], "cohorts": cohorts[:max(limit, 0)]}


def machine_observational_baselines(
    dimension: str | None = None,
    key: str | None = None,
    limit: int = 100,
) -> dict[str, Any]:
    """Read observational machine telemetry baselines."""
    payload = _analysis_artifact("machine_observational_baselines.json")
    if payload is None:
        return {"summary": {"status": "missing"}, "rows": []}
    families = {
        "hour": payload.get("by_hour", []),
        "source": payload.get("by_source", []),
        "hardware": payload.get("by_hardware_regime", []),
        "work_context": payload.get("work_context", []),
        "daily_signal": payload.get("daily_signals", []),
        "era_comparison": payload.get("era_comparisons", []),
    }
    selected = [dimension] if dimension else list(families)
    rows: list[dict[str, Any]] = []
    for family in selected:
        for row in families.get(family, []):
            if not isinstance(row, dict):
                continue
            row_key = row.get("key") or row.get("metric") or row.get("boundary")
            if key is not None and row_key != key:
                continue
            rows.append({"dimension": family, **row})
    summary = {
        "generated_for": payload.get("generated_for", {}),
        "caveats": payload.get("caveats", []),
        "family_counts": {name: len(rows) if isinstance(rows, list) else 0 for name, rows in families.items()},
    }
    return {"summary": summary, "rows": rows[:max(limit, 0)]}


def machine_work_observation_daily(
    start: str | None = None,
    end: str | None = None,
    project: str | None = None,
    operation: str | None = None,
    command_contains: str | None = None,
    refresh_id: str | None = None,
    limit: int = 500,
) -> dict[str, Any]:
    """Daily xtask/work-observation rollups from promoted work_observation rows."""
    from datetime import date as _date

    from lynchpin.analysis.machine.work_observations import daily_work_observation_series
    from lynchpin.substrate.connection import connect, substrate_path

    from lynchpin.mcp.tools import _utils as machine_module

    start_d = _date.fromisoformat(start) if start else None
    end_d = _date.fromisoformat(end) if end else None
    if refresh_id is None:
        _ensure_work_observation_substrate_for_read(
            caller="machine_work_observation_daily",
            start=start_d,
            end=end_d,
        )

    with connect(substrate_path(), read_only=True) as conn:
        if refresh_id is None:
            refresh_id = machine_module.best_materialized_refresh_id(
                conn, "work_observation", caller="machine_work_observation_daily",
                start=start_d, end=_exclusive_end(end_d), projects=(project,) if project else None
            )
            if refresh_id is None:
                return {"summary": {"status": "missing"}, "rows": []}
        rows = daily_work_observation_series(
            conn,
            refresh_id=refresh_id,
            start=start_d,
            end=end_d,
            project=project,
            operation=operation,
            command_contains=command_contains,
        )

    return {
        "summary": {
            "refresh_id": refresh_id,
            "row_count": len(rows),
            "filters": {
                "start": start,
                "end": end,
                "project": project,
                "operation": operation,
                "command_contains": command_contains,
            },
        },
        "rows": [
            {
                "date": _json_safe(row.date),
                "work_kind": row.work_kind,
                "project": row.project,
                "operation": row.operation,
                "command": list(row.command),
                "observation_count": row.observation_count,
                "success_count": row.success_count,
                "failed_count": row.failed_count,
                "avg_duration_s": _round(row.avg_duration_s),
                "median_duration_s": _round(row.median_duration_s),
                "p95_duration_s": _round(row.p95_duration_s),
                "max_duration_s": _round(row.max_duration_s),
            }
            for row in rows[:max(limit, 0)]
        ],
    }


def machine_workflow_mechanics(
    start: str | None = None,
    end: str | None = None,
    project: str | None = None,
    refresh_id: str | None = None,
    retry_gap_min: int = 20,
    limit: int = 100,
) -> dict[str, Any]:
    """Workflow mechanics over work observations: command summaries and retry loops."""
    from datetime import date

    from lynchpin.substrate.connection import connect, substrate_path
    from lynchpin.analysis.workflow_mechanics import analyze_workflow_mechanics

    artifact_payload = _workflow_mechanics_artifact_payload(
        start=start,
        end=end,
        project=project,
        refresh_id=refresh_id,
        retry_gap_min=retry_gap_min,
        limit=limit,
    )
    if artifact_payload is not None:
        return artifact_payload

    start_d = date.fromisoformat(start) if start else None
    end_d = date.fromisoformat(end) if end else None
    if refresh_id is None:
        _ensure_work_observation_substrate_for_read(
            caller="machine_workflow_mechanics",
            start=start_d,
            end=end_d,
        )
        with connect(substrate_path(), read_only=True) as conn:
            refresh_id = _best_refresh_or_none(conn, "work_observation")

    payload = analyze_workflow_mechanics(
        start=start_d,
        end=end_d,
        project=project,
        refresh_id=refresh_id,
        retry_gap_min=retry_gap_min,
        limit=min(max(limit, 1), 500),
    ).to_json()
    payload["source"] = "live_analysis"
    return payload


def machine_work_stage_summary(
    start: str | None = None,
    end: str | None = None,
    stage_name: str | None = None,
    refresh_id: str | None = None,
    limit: int = 100,
) -> dict[str, Any]:
    """Slowest xtask stage summaries from promoted work_observation_stage rows."""
    from datetime import date as _date

    from lynchpin.analysis.machine.work_observations import stage_timing_summary
    from lynchpin.substrate.connection import connect, substrate_path

    start_d = _date.fromisoformat(start) if start else None
    end_d = _date.fromisoformat(end) if end else None
    if refresh_id is None:
        _ensure_work_observation_substrate_for_read(
            caller="machine_work_stage_summary",
            start=start_d,
            end=end_d,
        )

    with connect(substrate_path(), read_only=True) as conn:
        if refresh_id is None:
            refresh_id = _best_refresh_or_none(conn, "work_observation_stage")
            if refresh_id is None:
                return {"summary": {"status": "missing"}, "rows": []}
        rows = stage_timing_summary(
            conn,
            refresh_id=refresh_id,
            start=start_d,
            end=end_d,
            stage_name=stage_name,
            limit=limit,
        )

    return {
        "summary": {
            "refresh_id": refresh_id,
            "row_count": len(rows),
            "filters": {"start": start, "end": end, "stage_name": stage_name},
        },
        "rows": [
            {
                "stage_name": row.stage_name,
                "observation_count": row.observation_count,
                "success_count": row.success_count,
                "avg_duration_s": _round(row.avg_duration_s),
                "median_duration_s": _round(row.median_duration_s),
                "p95_duration_s": _round(row.p95_duration_s),
                "max_duration_s": _round(row.max_duration_s),
            }
            for row in rows
        ],
    }


def machine_work_test_summary(
    package: str | None = None,
    refresh_id: str | None = None,
    limit: int = 100,
) -> dict[str, Any]:
    """Slowest xtask test summaries from promoted work_observation_test_result rows."""
    from lynchpin.analysis.machine.work_observations import test_duration_summary
    from lynchpin.substrate.connection import connect, substrate_path

    if refresh_id is None:
        _ensure_work_observation_substrate_for_read(caller="machine_work_test_summary")

    with connect(substrate_path(), read_only=True) as conn:
        if refresh_id is None:
            refresh_id = _best_refresh_or_none(conn, "work_observation_test_result")
            if refresh_id is None:
                return {"summary": {"status": "missing"}, "rows": []}
        rows = test_duration_summary(
            conn,
            refresh_id=refresh_id,
            package=package,
            limit=limit,
        )

    return {
        "summary": {
            "refresh_id": refresh_id,
            "row_count": len(rows),
            "filters": {"package": package},
            "caveats": [
                "xtask test rows are child observations and do not carry independent timestamps",
            ],
        },
        "rows": [
            {
                "package": row.package,
                "status": row.status,
                "test_count": row.test_count,
                "avg_duration_s": _round(row.avg_duration_s),
                "median_duration_s": _round(row.median_duration_s),
                "p95_duration_s": _round(row.p95_duration_s),
                "max_duration_s": _round(row.max_duration_s),
            }
            for row in rows
        ],
    }


def machine_work_observation_artifact() -> dict[str, Any]:
    """Read the materialized machine_work_observations artifact summary."""
    payload = _analysis_artifact("machine_work_observations.json")
    if payload is None:
        return {
            "summary": {"status": "missing"},
            "daily": [],
            "stage_summaries": [],
            "test_summaries": [],
            "failure_summaries": [],
        }
    return {
        "summary": {
            "generated_at_utc": payload.get("generated_at_utc"),
            "window": payload.get("window"),
            "refresh_id": payload.get("refresh_id"),
            "daily_count": len(payload.get("daily", [])) if isinstance(payload.get("daily"), list) else 0,
            "stage_summary_count": len(payload.get("stage_summaries", []))
            if isinstance(payload.get("stage_summaries"), list)
            else 0,
            "test_summary_count": len(payload.get("test_summaries", []))
            if isinstance(payload.get("test_summaries"), list)
            else 0,
            "failure_summary_count": len(payload.get("failure_summaries", []))
            if isinstance(payload.get("failure_summaries"), list)
            else 0,
            "caveats": payload.get("caveats", []),
        },
        "daily": payload.get("daily", []),
        "sinex_check_daily": payload.get("sinex_check_daily", []),
        "stage_summaries": payload.get("stage_summaries", []),
        "test_summaries": payload.get("test_summaries", []),
        "failure_summaries": payload.get("failure_summaries", []),
    }


def machine_work_slow_tests(
    package: str | None = None,
    project: str | None = None,
    limit: int = 100,
    refresh_id: str | None = None,
) -> dict[str, Any]:
    """Read slow xtask test-result rows with invocation project context."""
    from lynchpin.substrate.connection import connect, substrate_path

    if refresh_id is None:
        _ensure_work_observation_substrate_for_read(caller="machine_work_slow_tests")

    with connect(substrate_path(), read_only=True) as conn:
        if refresh_id is None:
            refresh_id = _best_refresh_or_none(conn, "work_observation_test_result")
            if refresh_id is None:
                return {"summary": {"status": "missing"}, "rows": []}
        clauses = ["t.refresh_id = ?"]
        params: list[Any] = [refresh_id]
        if package is not None:
            clauses.append("t.package = ?")
            params.append(package)
        if project is not None:
            clauses.append("w.project = ?")
            params.append(project)
        params.append(max(limit, 0))
        rows = conn.execute(
            f"""
            SELECT t.package, t.test_name, t.status, t.duration_s, w.project, w.command
            FROM work_observation_test_result t
            LEFT JOIN work_observation w
              ON w.source_id = t.invocation_source_id AND w.refresh_id = t.refresh_id
            WHERE {" AND ".join(clauses)}
            ORDER BY t.duration_s DESC NULLS LAST, t.package, t.test_name
            LIMIT ?
            """,
            params,
        ).fetchall()
    return {
        "summary": {"refresh_id": refresh_id, "row_count": len(rows), "filters": {"package": package, "project": project}},
        "rows": [
            {
                "package": row[0],
                "test_name": row[1],
                "status": row[2],
                "duration_s": _round(row[3]),
                "project": row[4],
                "command": list(row[5] or ()),
            }
            for row in rows
        ],
    }


def machine_work_stage_daily(
    stage_name: str | None = None,
    project: str | None = None,
    limit: int = 500,
    refresh_id: str | None = None,
) -> dict[str, Any]:
    """Read daily xtask stage timing grouped by stage and invocation project."""
    from lynchpin.substrate.connection import connect, substrate_path

    if refresh_id is None:
        _ensure_work_observation_substrate_for_read(caller="machine_work_stage_daily")

    with connect(substrate_path(), read_only=True) as conn:
        if refresh_id is None:
            refresh_id = _best_refresh_or_none(conn, "work_observation_stage")
            if refresh_id is None:
                return {"summary": {"status": "missing"}, "rows": []}
        clauses = ["s.refresh_id = ?"]
        params: list[Any] = [refresh_id]
        if stage_name is not None:
            clauses.append("s.stage_name = ?")
            params.append(stage_name)
        if project is not None:
            clauses.append("w.project = ?")
            params.append(project)
        params.append(max(limit, 0))
        rows = conn.execute(
            f"""
            SELECT
              CAST(s.started_at AS DATE) AS date,
              s.stage_name,
              w.project,
              COUNT(*) AS observation_count,
              SUM(CASE WHEN s.success THEN 1 ELSE 0 END) AS success_count,
              MEDIAN(s.duration_s) AS median_duration_s,
              QUANTILE_CONT(s.duration_s, 0.95) AS p95_duration_s,
              MAX(s.duration_s) AS max_duration_s
            FROM work_observation_stage s
            LEFT JOIN work_observation w
              ON w.source_id = s.invocation_source_id AND w.refresh_id = s.refresh_id
            WHERE {" AND ".join(clauses)}
            GROUP BY 1, 2, 3
            ORDER BY 1, s.stage_name, w.project
            LIMIT ?
            """,
            params,
        ).fetchall()
    return {
        "summary": {"refresh_id": refresh_id, "row_count": len(rows), "filters": {"stage_name": stage_name, "project": project}},
        "rows": [
            {
                "date": _json_safe(row[0]),
                "stage_name": row[1],
                "project": row[2],
                "observation_count": row[3],
                "success_count": row[4],
                "median_duration_s": _round(row[5]),
                "p95_duration_s": _round(row[6]),
                "max_duration_s": _round(row[7]),
            }
            for row in rows
        ],
    }


def machine_work_failures(
    project: str | None = None,
    package: str | None = None,
    stage: str | None = None,
    limit: int = 200,
    refresh_id: str | None = None,
) -> dict[str, Any]:
    """Read failed invocation, stage, and test observations with common filters."""
    from lynchpin.substrate.connection import connect, substrate_path
    from lynchpin.substrate.work_observations import run_succeeded_sql

    if refresh_id is None:
        _ensure_work_observation_substrate_for_read(caller="machine_work_failures")

    with connect(substrate_path(), read_only=True) as conn:
        if refresh_id is None:
            refresh_id = _best_refresh_or_none(conn, "work_observation")
            if refresh_id is None:
                return {"summary": {"status": "missing"}, "rows": []}
        clauses = ["refresh_id = ?", f"NOT {run_succeeded_sql()}"]
        params: list[Any] = [refresh_id]
        if project is not None:
            clauses.append("project = ?")
            params.append(project)
        params.append(max(limit, 0))
        invocation_rows = [] if package is not None or stage is not None else conn.execute(
            f"""
            SELECT 'invocation' AS failure_kind, source_id, project, NULL AS package,
                   NULL AS stage_name, status, duration_s, command
            FROM work_observation
            WHERE {" AND ".join(clauses)}
            ORDER BY duration_s DESC NULLS LAST
            LIMIT ?
            """,
            params,
        ).fetchall()

        stage_clauses = ["s.refresh_id = ?", "NOT s.success"]
        stage_params: list[Any] = [refresh_id]
        if project is not None:
            stage_clauses.append("w.project = ?")
            stage_params.append(project)
        if stage is not None:
            stage_clauses.append("s.stage_name = ?")
            stage_params.append(stage)
        stage_params.append(max(limit, 0))
        stage_rows = [] if package is not None else conn.execute(
            f"""
            SELECT 'stage' AS failure_kind, s.source_id, w.project, NULL AS package,
                   s.stage_name, 'fail' AS status, s.duration_s, w.command
            FROM work_observation_stage s
            LEFT JOIN work_observation w
              ON w.source_id = s.invocation_source_id AND w.refresh_id = s.refresh_id
            WHERE {" AND ".join(stage_clauses)}
            ORDER BY s.duration_s DESC NULLS LAST
            LIMIT ?
            """,
            stage_params,
        ).fetchall()

        test_clauses = ["t.refresh_id = ?", f"NOT {run_succeeded_sql('t.status', None)}"]
        test_params: list[Any] = [refresh_id]
        if project is not None:
            test_clauses.append("w.project = ?")
            test_params.append(project)
        if package is not None:
            test_clauses.append("t.package = ?")
            test_params.append(package)
        test_params.append(max(limit, 0))
        test_rows = [] if stage is not None else conn.execute(
            f"""
            SELECT 'test' AS failure_kind, t.source_id, w.project, t.package,
                   NULL AS stage_name, t.status, t.duration_s, w.command
            FROM work_observation_test_result t
            LEFT JOIN work_observation w
              ON w.source_id = t.invocation_source_id AND w.refresh_id = t.refresh_id
            WHERE {" AND ".join(test_clauses)}
            ORDER BY t.duration_s DESC NULLS LAST
            LIMIT ?
            """,
            test_params,
        ).fetchall()

    rows = invocation_rows + stage_rows + test_rows
    rows.sort(key=lambda row: float(row[6] or 0.0), reverse=True)
    rows = rows[:max(limit, 0)]
    return {
        "summary": {
            "refresh_id": refresh_id,
            "row_count": len(rows),
            "filters": {"project": project, "package": package, "stage": stage},
        },
        "rows": [
            {
                "failure_kind": row[0],
                "source_id": row[1],
                "project": row[2],
                "package": row[3],
                "stage_name": row[4],
                "status": row[5],
                "duration_s": _round(row[6]),
                "command": list(row[7] or ()),
            }
            for row in rows
        ],
    }


def machine_mining_scans(limit: int = 100) -> dict[str, Any]:
    """Read machine mining scan registry, cohort, lagged exposure, and anomaly summaries."""
    payload = _analysis_artifact("machine_mining.json")
    if payload is None:
        return {"summary": {"status": "missing"}, "scan": None, "cohorts": [], "lagged_exposures": [], "anomaly_clusters": []}
    cohorts = [row for row in payload.get("cohorts", []) if isinstance(row, dict)]
    lagged = [row for row in payload.get("lagged_exposures", []) if isinstance(row, dict)]
    clusters = [row for row in payload.get("anomaly_clusters", []) if isinstance(row, dict)]
    return {
        "summary": {
            "generated_at_utc": payload.get("generated_at_utc"),
            "generated_for": payload.get("generated_for"),
            "cohort_count": payload.get("cohort_count", len(cohorts)),
            "lagged_exposure_count": payload.get("lagged_exposure_count", len(lagged)),
            "anomaly_cluster_count": payload.get("anomaly_cluster_count", len(clusters)),
            "caveats": payload.get("caveats", []),
        },
        "scan": payload.get("scan"),
        "cohorts": cohorts[:max(limit, 0)],
        "lagged_exposures": lagged[:max(limit, 0)],
        "anomaly_clusters": clusters[:max(limit, 0)],
    }


def machine_lagged_exposures(limit: int = 100, project: str | None = None, pressure_metric: str | None = None) -> dict[str, Any]:
    """Read exploratory lagged pressure exposure summaries from machine mining."""
    payload = _analysis_artifact("machine_mining.json")
    if payload is None:
        return {"summary": {"status": "missing"}, "lagged_exposures": []}
    rows = [row for row in payload.get("lagged_exposures", []) if isinstance(row, dict)]
    if project:
        rows = [
            row for row in rows
            if isinstance(row.get("dimensions"), dict) and row["dimensions"].get("project") == project
        ]
    if pressure_metric:
        rows = [row for row in rows if row.get("pressure_metric") == pressure_metric]
    return {
        "summary": {
            "generated_at_utc": payload.get("generated_at_utc"),
            "generated_for": payload.get("generated_for"),
            "lagged_exposure_count": payload.get("lagged_exposure_count", len(rows)),
            "caveats": payload.get("caveats", []),
        },
        "lagged_exposures": rows[:max(limit, 0)],
    }


def machine_anomaly_clusters(limit: int = 100, project: str | None = None) -> dict[str, Any]:
    """Read recurring tail/anomaly clusters from machine mining."""
    payload = _analysis_artifact("machine_mining.json")
    if payload is None:
        return {"summary": {"status": "missing"}, "anomaly_clusters": []}
    rows = [row for row in payload.get("anomaly_clusters", []) if isinstance(row, dict)]
    if project:
        rows = [
            row for row in rows
            if isinstance(row.get("dimensions"), dict) and row["dimensions"].get("project") == project
        ]
    return {
        "summary": {
            "generated_at_utc": payload.get("generated_at_utc"),
            "generated_for": payload.get("generated_for"),
            "anomaly_cluster_count": payload.get("anomaly_cluster_count", len(rows)),
            "caveats": payload.get("caveats", []),
        },
        "anomaly_clusters": rows[:max(limit, 0)],
    }


def machine_observation_cohorts(
    limit: int = 100,
    dimension: str | None = None,
    project: str | None = None,
) -> dict[str, Any]:
    """Read mined observational cohorts from the machine mining artifact."""
    payload = _analysis_artifact("machine_mining.json")
    if payload is None:
        return {"summary": {"status": "missing"}, "cohorts": []}
    cohorts = [row for row in payload.get("cohorts", []) if isinstance(row, dict)]
    if dimension:
        cohorts = [row for row in cohorts if dimension in (row.get("dimensions") or {})]
    if project:
        cohorts = [
            row for row in cohorts
            if isinstance(row.get("dimensions"), dict) and row["dimensions"].get("project") == project
        ]
    return {
        "summary": {
            "generated_at_utc": payload.get("generated_at_utc"),
            "generated_for": payload.get("generated_for"),
            "cohort_count": payload.get("cohort_count", len(cohorts)),
            "scan": payload.get("scan"),
            "caveats": payload.get("caveats", []),
        },
        "cohorts": cohorts[:max(limit, 0)],
    }


def machine_work_observations(
    view: str = "daily",
    start: str | None = None,
    end: str | None = None,
    project: str | None = None,
    operation: str | None = None,
    command_contains: str | None = None,
    stage_name: str | None = None,
    package: str | None = None,
    stage: str | None = None,
    refresh_id: str | None = None,
    retry_gap_min: int = 20,
    limit: int = 500,
) -> Any:
    """Work observation data. view: daily, mechanics, stage_summary, test_summary, artifact, slow_tests, stage_daily, failures."""
    if view == "daily":
        return machine_work_observation_daily(start=start, end=end, project=project, operation=operation, command_contains=command_contains, refresh_id=refresh_id, limit=limit)
    if view == "mechanics":
        return machine_workflow_mechanics(start=start, end=end, project=project, refresh_id=refresh_id, retry_gap_min=retry_gap_min, limit=limit)
    if view == "stage_summary":
        return machine_work_stage_summary(start=start, end=end, stage_name=stage_name, refresh_id=refresh_id, limit=limit)
    if view == "test_summary":
        return machine_work_test_summary(package=package, refresh_id=refresh_id, limit=limit)
    if view == "artifact":
        return machine_work_observation_artifact()
    if view == "slow_tests":
        return machine_work_slow_tests(package=package, project=project, limit=limit, refresh_id=refresh_id)
    if view == "stage_daily":
        return machine_work_stage_daily(stage_name=stage_name, project=project, limit=limit, refresh_id=refresh_id)
    if view == "failures":
        return machine_work_failures(project=project, package=package, stage=stage, limit=limit, refresh_id=refresh_id)
    return {"error": f"unknown view {view!r}. choices: daily, mechanics, stage_summary, test_summary, artifact, slow_tests, stage_daily, failures"}


def machine_mining(
    view: str = "scans",
    limit: int = 100,
    project: str | None = None,
    pressure_metric: str | None = None,
    dimension: str | None = None,
) -> Any:
    """Machine mining results. view: scans, exposures, clusters, cohorts."""
    if view == "scans":
        return machine_mining_scans(limit=limit)
    if view == "exposures":
        return machine_lagged_exposures(limit=limit, project=project, pressure_metric=pressure_metric)
    if view == "clusters":
        return machine_anomaly_clusters(limit=limit, project=project)
    if view == "cohorts":
        return machine_observation_cohorts(limit=limit, dimension=dimension, project=project)
    return {"error": f"unknown view {view!r}. choices: scans, exposures, clusters, cohorts"}
