"""Runtime and deployment introspection MCP tools.

NOTE: do NOT add ``from __future__ import annotations`` here.
FastMCP inspects annotations at decoration time and cannot handle postponed
string annotations for tool parameters.
"""

import os
import subprocess
from pathlib import Path
from typing import Any

from lynchpin.substrate.snapshots import latest_materialized_snapshot, latest_promotion_snapshot
from lynchpin.mcp.tools._utils import registered_tool_names
from lynchpin.ingest.materialization_status import (
    materialization_health,
    nightly_materialization_status,
)


def _git_value(repo: Path, *args: str) -> str | None:
    try:
        result = subprocess.run(
            ["git", "-C", str(repo), *args],
            check=True,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout.strip() or None


def mcp_runtime_status() -> dict[str, Any]:
    """Report the MCP server code path, repo revision, and latest materialized substrate ID."""
    from lynchpin.materialization import substrate_materialization_snapshot
    from lynchpin.substrate.connection import serving_generation, substrate_path

    package_root = Path(__file__).resolve().parents[2]
    repo_root_raw = os.environ.get("LYNCHPIN_REPO_ROOT")
    repo_root = Path(repo_root_raw).resolve() if repo_root_raw else None

    git_head = _git_value(repo_root, "rev-parse", "HEAD") if repo_root else None
    git_branch = _git_value(repo_root, "branch", "--show-current") if repo_root else None
    git_status = _git_value(repo_root, "status", "--short") if repo_root else None

    nightly = nightly_materialization_status()
    try:
        with serving_generation() as generation:
            conn = generation.connection
            latest = latest_materialized_snapshot(conn, caller="mcp_runtime_status")
            attempt = latest_promotion_snapshot(conn, caller="mcp_runtime_status")
            latest_materialized = latest[0] if latest else None
            materialization = substrate_materialization_snapshot(
                generation.database_path,
                latest_materialized_refresh_id=latest_materialized,
                latest_recorded_at=latest[1] if latest else None,
                latest_available_refresh_id=attempt[0] if attempt else None,
                latest_available_recorded_at=attempt[1] if attempt else None,
                latest_available_status=attempt[2] if attempt else None,
                latest_available_reason=attempt[3] if attempt else None,
            ).to_json()
            if latest:
                materialization.update(materialization_health(
                    recorded_at=latest[1],
                    available_status=attempt[2] if attempt else None,
                    available_reason=attempt[3] if attempt else None,
                    nightly=nightly,
                ))
                materialization["coverage"]["interpretation"] = materialization["reason"]
                try:
                    bounds = conn.execute(
                        "SELECT window_start, window_end FROM substrate_promotion_run "
                        "WHERE refresh_id = ? ORDER BY finished_at DESC LIMIT 1",
                        [latest_materialized],
                    ).fetchone()
                except Exception:
                    bounds = None
                if bounds:
                    materialization["coverage"].update(
                        start=str(bounds[0]) if bounds[0] is not None else None,
                        end=str(bounds[1]) if bounds[1] is not None else None,
                    )
    except Exception as exc:  # noqa: BLE001 - status tool should report broken substrate access.
        latest_materialized = None
        substrate_error = f"{type(exc).__name__}: {exc}"
        materialization = substrate_materialization_snapshot(
            substrate_path(),
            latest_materialized_refresh_id=None,
        ).to_json()
    else:
        substrate_error = None

    from lynchpin.core.config import get_config

    live_tools = registered_tool_names()
    return {
        # Capture roots fall back to an unresolved placeholder when the Sinnix
        # filesystem layout registry is missing or invalid; this names why.
        "filesystem_layout_error": get_config().filesystem_layout_error,
        "package_root": str(package_root),
        "repo_root": str(repo_root) if repo_root else None,
        "uses_repo_source": bool(repo_root and str(package_root).startswith(str(repo_root))),
        "git": {
            "head": git_head,
            "branch": git_branch,
            "dirty": bool(git_status),
        },
        "mcp": {
            "registered_tool_count": len(live_tools),
        },
        "nightly": nightly,
        "substrate": {
            "path": str(substrate_path()),
            "latest_materialized_refresh_id": latest_materialized,
            "error": substrate_error,
            "materialization": materialization,
        },
    }
