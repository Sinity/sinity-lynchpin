from datetime import date, datetime, timezone
from types import SimpleNamespace

import pytest

from lynchpin.graph.context_pack import (
    ContextPackSubstrateRequiredError,
    ContextPackSubstrateState,
    _render_content_metadata_coverage,
    context_pack,
    materialize_evidence_graph,
    graph_context_pack,
    render_context_pack,
)
from lynchpin.graph.current_state import CurrentStateEvidencePack
from lynchpin.core.evidence import EvidenceCaveat, SourceReadiness, SourceReadinessReport
from lynchpin.core.evidence_graph import EvidenceGraph, EvidenceNode
from lynchpin.graph.movement import movement_summary, render_movement_summary
from lynchpin.graph.work_correlation import CorrelatedWorkDay, WorkCorrelationSummary


UTC = timezone.utc


def test_content_metadata_coverage_converges_activity_content(monkeypatch, tmp_path) -> None:
    pinned = (tmp_path / "generation" / "daily.ndjson", tmp_path / "generation" / "title_usage.ndjson")
    seen_paths = []
    monkeypatch.setattr("lynchpin.sources.activity_content.activity_content_bundle_paths", lambda: pinned)
    ensure_calls = []
    monkeypatch.setattr(
        "lynchpin.materialization.ensure_materialized",
        lambda name, *, window: ensure_calls.append((name, window)),
    )
    monkeypatch.setattr(
        "lynchpin.sources.activity_content.iter_activity_content_days",
        lambda *, path=None, start, end, ensure=True: seen_paths.append(path) or [
            SimpleNamespace(
                focused_seconds=3600.0,
                matched_seconds=2700.0,
                gpt_matched_seconds=900.0,
                activity_seconds={"coding": 3000.0, "reading": 600.0},
                topic_seconds={"lynchpin": 3000.0},
                content_type_seconds={"code": 3000.0},
            )
        ],
    )
    monkeypatch.setattr(
        "lynchpin.sources.activity_content.iter_activity_title_usage",
        lambda *, path=None, start, end, ensure=True: seen_paths.append(path) or (),
    )

    rendered = _render_content_metadata_coverage(
        start=date(2026, 5, 1),
        end=date(2026, 5, 3),
    )

    assert ensure_calls == [
        ("activity_content", (date(2026, 5, 1), date(2026, 5, 3)))
    ]
    assert seen_paths == list(pinned)
    assert "Title metadata coverage: 75.0%" in rendered


def test_content_metadata_coverage_without_focused_time_is_unknown(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr("lynchpin.sources.activity_content.activity_content_bundle_paths", lambda: (tmp_path / "d", tmp_path / "u"))
    monkeypatch.setattr("lynchpin.materialization.ensure_materialized", lambda name, *, window: None)
    day = SimpleNamespace(
        focused_seconds=0.0, matched_seconds=0.0, gpt_matched_seconds=0.0,
        activity_seconds={}, topic_seconds={}, content_type_seconds={},
    )
    monkeypatch.setattr("lynchpin.sources.activity_content.iter_activity_content_days", lambda **kwargs: [day])
    monkeypatch.setattr("lynchpin.sources.activity_content.iter_activity_title_usage", lambda **kwargs: ())

    rendered = _render_content_metadata_coverage(start=date(2026, 5, 1), end=date(2026, 5, 2))

    assert rendered.count("unknown (no focused time observed)") == 2
    assert "0.0%" not in rendered


def _row(project="sinity-lynchpin"):
    return CorrelatedWorkDay(
        date=datetime(2026, 5, 5, tzinfo=UTC).date(),
        project=project,
        commit_count=2,
        commit_shas=("a", "b"),
        commit_subjects=("feat: one", "fix: two"),
        github_refs=("issue#1",),
        github_lifecycles={"executed": 1},


        raw_log_count=1,
        raw_log_refs=("logs.raw-log.md:1",),
        focus_minutes=90,
        shell_minutes=10,
        shell_command_count=4,
        sources=("activitywatch", "git", "github", "raw_log", "terminal"),
    )


def test_movement_summary_keeps_dimensions_separate():
    summary = movement_summary(
        start=datetime(2026, 5, 1).date(),
        end=datetime(2026, 5, 6).date(),
        rows=(_row(),),
    )

    project = summary.projects[0]
    assert project.commits == 2
    assert project.focus_hours == 1.5
    assert project.github_refs == 1
    assert project.lifecycle_counts == {"executed": 1}
    assert any("Commit count varies" in caveat.message for caveat in project.caveats)
    assert "Movement Summary" not in render_movement_summary(summary)
    assert "sinity-lynchpin" in render_movement_summary(summary)


def test_context_pack_filters_projects_and_renders_caveats(monkeypatch, tmp_path):
    start = datetime(2026, 5, 1, tzinfo=UTC)
    end = datetime(2026, 5, 6, tzinfo=UTC)
    rows = (_row("sinity-lynchpin"), _row("polylogue"))
    pack = CurrentStateEvidencePack(
        start=start,
        end=end,
        generated_at=start,
        inventory=(),

        evidence_graph=EvidenceGraph(
            start=start.date(),
            end=end.date(),
            generated_at=start,
            mode="materialized",
            nodes=(
                EvidenceNode(
                    id="git:sinity-lynchpin:a",
                    kind="commit",
                    source="git",
                    date=start.date(),
                    project="sinity-lynchpin",
                    start=start,
                    end=start,
                    summary="feat: context timeline",
                ),
            ),
            edges=(),
            caveats=(),
        ),
        source_readiness=SourceReadinessReport(start=start.date(), end=end.date(), generated_at=start, sources=()),
        work_correlations=rows,
        correlation_summary=WorkCorrelationSummary(
            row_count=2,
            cross_source_row_count=2,
            projects=("polylogue", "sinity-lynchpin"),
            source_counts={},
            source_pair_counts={},
            git_without_focus=0,

            focus_without_git=0,
            terminal_without_git=0,
        ),
        movement=movement_summary(start=start.date(), end=end.date(), rows=rows),
        github_frontiers=(),
    )

    monkeypatch.setattr("lynchpin.graph.context_pack.current_state_evidence_pack", lambda **kwargs: pack)
    monkeypatch.setattr(
        "lynchpin.graph.context_pack.build_evidence_graph",
        lambda **kwargs: pack.evidence_graph,
    )

    context = context_pack(start=start, end=end, projects=("lynchpin",))
    rendered = render_context_pack(context)

    assert [project.project for project in context.projects] == ["sinity-lynchpin"]
    assert "## Chronological Evidence" in rendered
    assert "## Graph Relations" in rendered
    assert "## Dataset Correlations" in rendered
    assert "## Supported Work Claims" in rendered
    assert "feat: context timeline" in rendered
    assert "polylogue |" in rendered


def test_graph_context_pack_dedupes_overlapping_caveats(monkeypatch, tmp_path):
    start = datetime(2026, 5, 1, tzinfo=UTC)
    end = datetime(2026, 5, 6, tzinfo=UTC)
    repeated = EvidenceCaveat("polylogue", "partial", "derived profile products")
    graph = EvidenceGraph(
        start=start.date(),
        end=end.date(),
        generated_at=start,
        mode="materialized",
        nodes=(),
        edges=(),
        caveats=(repeated,),
    )
    pack = CurrentStateEvidencePack(
        start=start,
        end=end,
        generated_at=start,
        inventory=(),

        evidence_graph=graph,
        source_readiness=SourceReadinessReport(
            start=start.date(),
            end=end.date(),
            generated_at=start,
            sources=(
                SourceReadiness(
                    source="terminal",
                    status="partial",
                    reason="degraded",
                    cost="materialized",
                    caveats=(repeated.message,),
                ),
            ),
        ),
        work_correlations=(),
        correlation_summary=WorkCorrelationSummary(
            row_count=0,
            cross_source_row_count=0,
            projects=(),
            source_counts={},
            source_pair_counts={},
            git_without_focus=0,

            focus_without_git=0,
            terminal_without_git=0,
        ),
        movement=movement_summary(start=start.date(), end=end.date(), rows=()),
        github_frontiers=(),
    )
    monkeypatch.setattr("lynchpin.graph.context_pack.current_state_evidence_pack", lambda **kwargs: pack)

    context = graph_context_pack(graph, start=start, end=end)

    assert context.caveats.count(repeated) == 1


def test_context_pack_can_include_weak_tags(monkeypatch, tmp_path):
    start = datetime(2026, 5, 1, tzinfo=UTC)
    end = datetime(2026, 5, 6, tzinfo=UTC)
    graph = EvidenceGraph(
        start=start.date(),
        end=end.date(),
        generated_at=start,
        mode="materialized",
        nodes=(),
        edges=(),
        caveats=(),
    )
    pack = CurrentStateEvidencePack(
        start=start,
        end=end,
        generated_at=start,
        inventory=(),

        evidence_graph=graph,
        source_readiness=SourceReadinessReport(start=start.date(), end=end.date(), generated_at=start, sources=()),
        work_correlations=(),
        correlation_summary=WorkCorrelationSummary(
            row_count=0,
            cross_source_row_count=0,
            projects=(),
            source_counts={},
            source_pair_counts={},
            git_without_focus=0,

            focus_without_git=0,
            terminal_without_git=0,
        ),
        movement=movement_summary(start=start.date(), end=end.date(), rows=()),
        github_frontiers=(),
    )

    monkeypatch.setattr("lynchpin.graph.context_pack.current_state_evidence_pack", lambda **kwargs: pack)
    monkeypatch.setattr("lynchpin.graph.context_pack.build_evidence_graph", lambda **kwargs: graph)

    rendered = render_context_pack(context_pack(start=start, end=end, weak_tags=True))

    assert "## Weak Evidence Tags" in rendered
    assert "Narrative moments" in rendered


def test_context_pack_records_exact_substrate_hit(monkeypatch, tmp_path):
    start = datetime(2026, 5, 1, tzinfo=UTC)
    end = datetime(2026, 5, 2, tzinfo=UTC)
    graph = EvidenceGraph(
        start=start.date(),
        end=end.date(),
        generated_at=start,
        mode="materialized",
        nodes=(),
        edges=(),
        caveats=(),
    )
    state = ContextPackSubstrateState(
        status="exact_hit",
        refresh_id="current-state:2026-05-01:2026-05-02:materialized:all",
        message="Loaded exact materialized DuckDB graph.",
    )
    pack = CurrentStateEvidencePack(
        start=start,
        end=end,
        generated_at=start,
        inventory=(),

        evidence_graph=graph,
        source_readiness=SourceReadinessReport(start=start.date(), end=end.date(), generated_at=start, sources=()),
        work_correlations=(),
        correlation_summary=WorkCorrelationSummary(
            row_count=0,
            cross_source_row_count=0,
            projects=(),
            source_counts={},
            source_pair_counts={},
            git_without_focus=0,

            focus_without_git=0,
            terminal_without_git=0,
        ),
        movement=movement_summary(start=start.date(), end=end.date(), rows=()),
        github_frontiers=(),
    )

    monkeypatch.setattr("lynchpin.graph.context_pack._load_substrate_graph", lambda **kwargs: (graph, None, state))
    monkeypatch.setattr("lynchpin.graph.context_pack.current_state_evidence_pack", lambda **kwargs: pack)
    monkeypatch.setattr(
        "lynchpin.graph.context_pack.build_evidence_graph",
        lambda **kwargs: pytest.fail("exact substrate hit should not rebuild live graph"),
    )

    context = context_pack(start=start, end=end, prefer_substrate=True)

    assert context.substrate_state.status == "exact_hit"
    assert "Substrate graph: `exact_hit`" in render_context_pack(context)


def test_materialize_evidence_graph_skips_context_pack_rendering(monkeypatch):
    start = date(2026, 5, 1)
    end = date(2026, 5, 2)
    graph = EvidenceGraph(
        start=start,
        end=end,
        generated_at=datetime(2026, 5, 2, tzinfo=UTC),
        mode="materialized",
        nodes=(),
        edges=(),
        caveats=(),
    )
    materialized: dict[str, object] = {}
    monkeypatch.setattr("lynchpin.graph.context_pack.build_evidence_graph", lambda **_kwargs: graph)
    monkeypatch.setattr(
        "lynchpin.graph.context_pack._materialize_context_graph",
        lambda graph, **kwargs: materialized.update(graph=graph, **kwargs),
    )

    monkeypatch.setattr("lynchpin.materialization.graph_input_fingerprint", lambda: "input-revision")

    result = materialize_evidence_graph(start=start, end=end)

    assert result is graph
    assert materialized == {
        "graph": graph,
        "refresh_id": "current-state:2026-05-01:2026-05-02:all",
        "projects": None,
        "input_fingerprint": "input-revision",
    }


def test_context_pack_requires_materialized_substrate_by_default(monkeypatch):
    start = datetime(2026, 5, 1, tzinfo=UTC)
    end = datetime(2026, 5, 2, tzinfo=UTC)
    state = ContextPackSubstrateState(
        status="missing",
        refresh_id="current-state:2026-05-01:2026-05-02:all",
        message="No materialized DuckDB graph matched.",
    )

    monkeypatch.setattr(
        "lynchpin.graph.context_pack._load_substrate_graph",
        lambda **kwargs: (None, EvidenceCaveat("substrate", "partial", state.message), state),
    )

    with pytest.raises(ContextPackSubstrateRequiredError):
        context_pack(
            start=start,
            end=end,
            prefer_substrate=True,
        )
