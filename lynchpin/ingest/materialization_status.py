"""Materialization status utilities that require substrate access.

These functions were extracted from core/freshness.py because they import from
the substrate layer, which core is not permitted to do per the layering rules.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def diagnostic_ledger_status_payload(*, path: Path | None = None) -> dict[str, Any]:
    """Return diagnostic ledger metadata without queue execution state."""
    from lynchpin.core.freshness import latest_receipts

    status = _substrate_product_status()
    return {
        **status,
        "latest_receipts": latest_receipts(limit=5, path=path),
    }


def compact_materialization_status() -> dict[str, Any]:
    """Small stable materialization status payload for panels and live prompts."""
    status = _substrate_product_status()
    machine = _machine_pressure_snapshot()
    materialization = _compact_materialization_snapshot(status)
    return {
        "kind": "lynchpin_materialization_status",
        "health": "attention" if materialization["status"] != "ready" else "ok",
        "materialization": materialization,
        "substrate": {
            "canonical_present": status["canonical_present"],
            "snapshot_present": status["snapshot_present"],
            "snapshot_modified_at_utc": status["snapshot_modified_at_utc"],
        },
        "machine": machine,
    }


def _substrate_product_status() -> dict[str, Any]:
    from lynchpin.core.config import get_config
    from lynchpin.substrate.connection import substrate_path, substrate_read_snapshot_path

    try:
        canonical = substrate_path()
        snapshot = substrate_read_snapshot_path()
    except Exception:
        duck_dir = get_config().local_root / "duck"
        canonical = duck_dir / "substrate.duckdb"
        snapshot = canonical.with_suffix(".read-snapshot.duckdb")

    from lynchpin.substrate.connection import connect
    from lynchpin.substrate.snapshots import latest_materialized_snapshot, latest_promotion_snapshot

    latest = attempt = read_error = None
    if canonical.exists():
        try:
            with connect(canonical, read_only=True) as conn:
                latest = latest_materialized_snapshot(conn, caller="compact_materialization_status")
                attempt = latest_promotion_snapshot(conn, caller="compact_materialization_status")
        except Exception as exc:
            read_error = f"{type(exc).__name__}: {exc}"
    return {
        "canonical_path": str(canonical),
        "canonical_present": canonical.exists(),
        "canonical_modified_at_utc": _mtime(canonical),
        "snapshot_path": str(snapshot),
        "snapshot_present": snapshot.exists(),
        "snapshot_modified_at_utc": _mtime(snapshot),
        "latest_materialized_refresh_id": latest[0] if latest else None,
        "latest_recorded_at": str(latest[1]) if latest and latest[1] is not None else None,
        "latest_available_refresh_id": attempt[0] if attempt else None,
        "latest_available_recorded_at": str(attempt[1]) if attempt and attempt[1] is not None else None,
        "latest_available_status": attempt[2] if attempt else None,
        "latest_available_reason": attempt[3] if attempt else None,
        "status_error": read_error,
    }


def _compact_materialization_snapshot(status: dict[str, Any]) -> dict[str, Any]:
    product_present = bool(status["canonical_present"] or status["snapshot_present"])
    snapshot_id = status.get("latest_materialized_refresh_id")
    available_id = status.get("latest_available_refresh_id")
    ready = bool(product_present and snapshot_id)
    from lynchpin.substrate.connection import latest_refresh_attempt

    last_run = latest_refresh_attempt()
    health = {}
    if ready:
        health = materialization_health(
            recorded_at=status.get("latest_recorded_at"),
            available_status=status.get("latest_available_status"),
            available_reason=status.get("latest_available_reason"),
            last_run=last_run,
        )
        reason = health["reason"]
        materialization_status = health["status"]
    elif status.get("status_error"):
        reason = f"could not inspect substrate promotion snapshot: {status['status_error']}"
        materialization_status = "blocked"
    elif product_present and available_id:
        reason = (
            "substrate has populated tables from latest promotion attempt "
            f"with status {status.get('latest_available_status') or 'unknown'}"
        )
        if status.get("latest_available_reason"):
            reason = f"{reason}: {status['latest_available_reason']}"
        materialization_status = "failed"
    elif product_present:
        reason = "substrate file is present but has no recorded promotion snapshot"
        materialization_status = "blocked"
    else:
        reason = "no substrate product or read snapshot is present"
        materialization_status = "blocked"
    return {
        "status": materialization_status,
        **health,
        "last_run": last_run,
        "primary_product": "evidence_graph_substrate",
        "reason": reason,
        "latest_materialized_refresh_id": snapshot_id,
        "latest_recorded_at": status.get("latest_recorded_at"),
        "latest_available_refresh_id": available_id,
        "latest_available_recorded_at": status.get("latest_available_recorded_at"),
        "latest_available_status": status.get("latest_available_status"),
        "products": {
            "evidence_graph_substrate": {
                "status": "ready" if status["canonical_present"] else "blocked",
                "path": status["canonical_path"],
                "modified_at_utc": status["canonical_modified_at_utc"],
            },
            "substrate_read_snapshot": {
                "status": "ready" if status["snapshot_present"] else "blocked",
                "path": status["snapshot_path"],
                "modified_at_utc": status["snapshot_modified_at_utc"],
            },
        },
    }


def materialization_health(
    *, recorded_at: Any, available_status: str | None, available_reason: str | None,
    last_run: dict[str, Any] | None, now: datetime | None = None,
) -> dict[str, Any]:
    """Keep successful publication, current freshness, and job outcome distinct."""
    observed_at = now or datetime.now(timezone.utc)
    try:
        recorded = datetime.fromisoformat(str(recorded_at))
        if recorded.tzinfo is None:
            recorded = recorded.replace(tzinfo=timezone.utc)
    except ValueError:
        recorded = None
    age_hours = max(0.0, (observed_at - recorded).total_seconds() / 3600) if recorded else None
    freshness = "unknown" if age_hours is None else "stale" if age_hours > 48 else "current"
    reasons = []
    state = "ready"
    if freshness == "stale":
        state = "degraded"
        reasons.append(f"serving promotion is {age_hours:.1f} hours old; serving freshness is stale")
    elif freshness == "unknown":
        state = "degraded"
        reasons.append("serving promotion time is unknown")
    if available_status and available_status != "ok":
        state = "degraded"
        reasons.append(f"latest promotion status is {available_status}")
        if available_reason:
            reasons.append(available_reason)
    if last_run and last_run["status"] in {"failed", "cancelled", "interrupted"}:
        failed_at = datetime.fromisoformat(last_run["recorded_at"])
        if recorded is None or failed_at > recorded:
            state = "failed"
            reasons.append(f"candidate {last_run['attempt']} {last_run['status']} after the serving promotion")
    return {
        "status": state,
        "reason": "; ".join(reasons) if reasons else "substrate has a recent successful promotion",
        "serving_freshness": freshness,
        "serving_age_hours": round(age_hours, 2) if age_hours is not None else None,
        "serving_max_age_hours": 48,
    }


def _machine_pressure_snapshot() -> dict[str, Any]:
    from lynchpin.core.machine_pressure import machine_pressure_snapshot

    return machine_pressure_snapshot().to_json()


def _mtime(path: Path) -> str | None:
    if not path.exists():
        return None
    return datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc).isoformat()
