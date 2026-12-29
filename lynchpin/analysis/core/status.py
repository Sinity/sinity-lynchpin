"""Machine-readable status rollup for the analysis surface."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

from .canonical import load_analysis_spec
from ...core.io import save_json
from ...core.config import get_config
from ...sources.analysis_artifacts import AnalysisArtifact, artifact_inventory

_DEFAULT_SPEC = Path(__file__).resolve().parents[1] / "analysis_spec.json"

def _row(status: str, rationale: str, artifacts: list[str]) -> dict[str, object]:
    return {
        "status": status,
        "rationale": rationale,
        "artifacts": artifacts,
    }


def build_analysis_status(*, spec_path: str | Path | None = None) -> dict[str, object]:
    load_analysis_spec(str(spec_path or _DEFAULT_SPEC))
    cfg = get_config()
    analysis_root = cfg.analysis_output_dir
    inventory = artifact_inventory(analysis_root)
    available_artifacts = {item.name for item in inventory if item.status == "available"}

    def art(name: str) -> str:
        return str(analysis_root / name)

    def has(name: str) -> bool:
        return name in available_artifacts

    def has_all(names: tuple[str, ...]) -> bool:
        return all(has(name) for name in names)

    active_code_artifacts = (
        "active_code_inventory.json",
        "active_python_complexity.json",
        "active_python_import_graph.json",
        "active_rust_workspace_graph.json",
        "active_symbol_index.json",
        "active_symbol_changes.json",
        "active_symbol_diffs.json",
        "active_ci_health.json",
    )

    families = {
        "current_state_context": _row(
            "stable" if has_all(("current_state_context_pack.json", "current_state_context_pack.md")) else "missing",
            "Active-project current-state context pack is materialized from the graph-backed evidence spine."
            if has_all(("current_state_context_pack.json", "current_state_context_pack.md"))
            else "Active-project current-state context pack is missing.",
            [art("current_state_context_pack.json"), art("current_state_context_pack.md")],
        ),
        "active_project_snapshot": _row(
            "stable" if has("active_project_snapshot.json") else "missing",
            "Active project tracked-file surface and recent first-parent git facts are materialized."
            if has("active_project_snapshot.json")
            else "Active project snapshot artifact is missing.",
            [art("active_project_snapshot.json")],
        ),
        "active_git_facts": _row(
            "stable" if has_all(("active_commit_facts.json", "active_file_change_facts.json")) else "missing",
            "Active-project default-branch commit and file-change facts are materialized."
            if has_all(("active_commit_facts.json", "active_file_change_facts.json"))
            else "Active commit/file-change fact artifacts are missing.",
            [art("active_commit_facts.json"), art("active_file_change_facts.json")],
        ),
        "active_work_packages": _row(
            "stable" if has("active_work_packages.json") else "missing",
            "Active-project commit-rooted work packages are materialized."
            if has("active_work_packages.json")
            else "Active work-package artifact is missing.",
            [art("active_work_packages.json")],
        ),
        "project_velocity_windows": _row(
            "stable" if has("project_velocity_windows.json") else "missing",
            "Project velocity windows over active facts and cross-source support are materialized."
            if has("project_velocity_windows.json")
            else "Project velocity-window artifact is missing.",
            [art("project_velocity_windows.json")],
        ),
        "active_code_analysis": _row(
            "stable" if has_all(active_code_artifacts) else "missing",
            "Active-project code inventory, language graphs, symbol analysis, and CI health are materialized."
            if has_all(active_code_artifacts)
            else "One or more active code-analysis artifacts are missing.",
            [art(name) for name in active_code_artifacts],
        ),
        "comparison": _row(
            "stable" if has("ecosystem_comparison.json") else "missing",
            "Cross-ecosystem comparison is current." if has("ecosystem_comparison.json") else "Comparison artifact missing.",
            [art("ecosystem_comparison.json")],
        ),
        "work_package_scope": _row(
            "stable" if has("work_package_scope.json") else "missing",
            "Native scope-weighted work-package model is materialized for Sinex and Polylogue."
            if has("work_package_scope.json")
            else "Work-package scope artifact missing.",
            [art("work_package_scope.json")],
        ),
        "commit_transport": _row(
            "stable" if has_all(("commit_facts.json", "commit_shards.json")) else "provisional",
            "Commit transport and shard manifests are available."
            if has_all(("commit_facts.json", "commit_shards.json"))
            else "Commit transport artifacts are optional and currently partial or absent.",
            [art("commit_facts.json"), art("commit_shards.json")],
        ),
    }
    return {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "artifact_inventory": _inventory_summary(inventory, root=analysis_root),
        "families": families,
    }


def run_analysis_status(out_file: str | Path, *, spec_path: str | Path | None = None) -> dict[str, object]:
    payload = build_analysis_status(spec_path=spec_path)
    save_json(out_file, payload, sort_keys=True)
    return payload

def _inventory_summary(inventory: tuple[AnalysisArtifact, ...], *, root: Path) -> dict[str, object]:
    available = tuple(item for item in inventory if item.status == "available")
    partial = tuple(item for item in inventory if item.status != "available")
    return {
        "root": str(root),
        "available_count": len(available),
        "partial_count": len(partial),
        "projects": sorted({project for item in available for project in item.projects}),
    }
