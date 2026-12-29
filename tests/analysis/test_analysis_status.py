import json
from types import SimpleNamespace

from lynchpin.analysis.core.status import build_analysis_status


def test_analysis_status_uses_artifact_inventory(monkeypatch, tmp_path):
    repo_root = tmp_path / "repo"
    analysis_root = repo_root / ".lynchpin/generated/analysis"
    analysis_root.mkdir(parents=True)
    for name in (
        "ecosystem_comparison.json",
        "work_package_scope.json",
        "commit_facts.json",
        "commit_shards.json",
        "active_project_snapshot.json",
        "active_commit_facts.json",
        "active_file_change_facts.json",
        "active_work_packages.json",
        "project_velocity_windows.json",
        "active_code_inventory.json",
        "active_python_complexity.json",
        "active_python_import_graph.json",
        "active_rust_workspace_graph.json",
        "active_symbol_index.json",
        "active_symbol_changes.json",
        "active_symbol_diffs.json",
        "active_ci_health.json",
    ):
        (analysis_root / name).write_text('{"generated_at_utc":"2026-05-06T12:00:00+00:00"}', encoding="utf-8")
    spec_path = tmp_path / "analysis_spec.json"
    spec_path.write_text(json.dumps({}), encoding="utf-8")

    config = SimpleNamespace(
        analysis_output_dir=analysis_root,
        repo_root=repo_root,
        knowledgebase_root=tmp_path / "knowledgebase",
    )
    monkeypatch.setattr("lynchpin.analysis.core.status.get_config", lambda: config)
    monkeypatch.chdir(tmp_path)

    payload = build_analysis_status(spec_path=spec_path)

    assert payload["artifact_inventory"]["available_count"] == 17
    assert payload["families"]["active_project_snapshot"]["status"] == "stable"
    assert payload["families"]["active_git_facts"]["status"] == "stable"
    assert payload["families"]["active_work_packages"]["status"] == "stable"
    assert payload["families"]["project_velocity_windows"]["status"] == "stable"
    assert payload["families"]["active_code_analysis"]["status"] == "stable"
    assert "machine_analysis" not in payload["families"]
