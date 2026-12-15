from lynchpin.core.project_mentions import projects_mentioned_in_text

from lynchpin.core.projects import canonical_project_name, project_path, project_profiles


def test_canonical_project_name_accepts_known_active_paths():
    assert canonical_project_name("/realm/project/sinex-target-vision/README.md") == "sinex-target-vision"
    assert canonical_project_name("https://github.com/Sinity/polylogue.git") == "polylogue"
    assert canonical_project_name("/work-volume/development/project/sinnix/repo/flake.nix") == "sinnix"
    assert canonical_project_name("/realm/project/sinnix/repo/flake.nix") == "sinnix"


def test_canonical_project_name_rejects_non_project_fragments():
    assert canonical_project_name("/realm/project/_inactive/codex") is None
    assert canonical_project_name("/tmp/conversations-001-37") is None
    assert canonical_project_name("remote-agent-rhs1qtc6t.meta") is None


def test_canonical_project_name_maps_worktree_and_substrate_aliases():
    assert canonical_project_name("__lynchpin_exported") == "sinity-lynchpin"
    assert canonical_project_name("/tmp/sinnix-feature") == "sinnix"


def test_polylogue_sinex_common_is_its_own_project():
    assert canonical_project_name("polylogue-sinex-common") == "polylogue-sinex-common"
    assert canonical_project_name("polylogue_sinex_common") == "polylogue-sinex-common"
    assert (
        canonical_project_name("/work-volume/development/project/polylogue-sinex-common/repo/src/lib.rs")
        == "polylogue-sinex-common"
    )
    assert canonical_project_name("polylogue-sinex-common-fix") == "polylogue-sinex-common"
    assert canonical_project_name("/tmp/polylogue-rebuild") == "polylogue"


def test_project_path_reads_the_agentctl_registry(monkeypatch, tmp_path):
    import json
    import subprocess

    from lynchpin.core import projects

    payload = {"projects": [
        {"id": "sinex", "root": str(tmp_path / "sinex/repo")},
        {"id": "lynchpin", "root": str(tmp_path / "lynchpin/repo")},
        {"id": "polylogue_sinex_common", "root": str(tmp_path / "common/repo")},
        {"id": "unrelated", "root": str(tmp_path / "other")},
    ]}
    monkeypatch.setattr(
        subprocess, "run",
        lambda *_args, **_kwargs: subprocess.CompletedProcess((), 0, json.dumps(payload), ""),
    )
    for name in ("SINEX_ROOT", "SINITY_LYNCHPIN_ROOT", "POLYLOGUE_SINEX_COMMON_ROOT"):
        monkeypatch.delenv(name, raising=False)
    projects.registry_project_roots.cache_clear()
    try:
        assert project_path("sinex") == (tmp_path / "sinex/repo").resolve()
        assert project_path("sinity-lynchpin") == (tmp_path / "lynchpin/repo").resolve()
        assert project_path("polylogue-sinex-common") == (tmp_path / "common/repo").resolve()
        assert project_path("sinex-target-vision") == (tmp_path / "sinex/history/sinex-target-vision/repo").resolve()
    finally:
        projects.registry_project_roots.cache_clear()


def test_registry_owned_project_without_registry_is_unavailable(monkeypatch):
    import subprocess

    import pytest

    from lynchpin.core import projects
    from lynchpin.core.errors import SourceUnavailableError

    def missing(*_args, **_kwargs):
        raise FileNotFoundError("agentctl")

    monkeypatch.setattr(subprocess, "run", missing)
    monkeypatch.delenv("POLYLOGUE_ROOT", raising=False)
    projects.registry_project_roots.cache_clear()
    try:
        with pytest.raises(SourceUnavailableError):
            project_path("polylogue")
    finally:
        projects.registry_project_roots.cache_clear()


def test_git_source_reports_missing_checkout(monkeypatch, tmp_path):
    import pytest

    from lynchpin.core.errors import SourceUnavailableError
    from lynchpin.sources import git

    monkeypatch.setenv("SINEX_ROOT", str(tmp_path / "absent"))
    with pytest.raises(SourceUnavailableError):
        list(git.repo_files("sinex"))
    with pytest.raises(SourceUnavailableError):
        git.recent_commits("sinex")


def test_project_mentions_cover_current_text_evidence_aliases():
    assert projects_mentioned_in_text("polylogue and raw-log analysis") == ("knowledgebase", "polylogue")
    assert projects_mentioned_in_text("target vision and lynchpin narrativization") == (
        "sinex-target-vision",
        "sinity-lynchpin",
    )
    assert projects_mentioned_in_text("sinexical phrasing should not count") == ()


def test_project_profiles_use_registered_paths():
    profiles = project_profiles()

    assert profiles["sinex"].path == project_path("sinex")
    assert "legacy-project" not in profiles


def test_project_profiles_follow_configured_checkout(monkeypatch, tmp_path):
    monkeypatch.setenv("SINEX_ROOT", str(tmp_path / "sinex"))
    assert project_profiles()["sinex"].path == tmp_path / "sinex"
