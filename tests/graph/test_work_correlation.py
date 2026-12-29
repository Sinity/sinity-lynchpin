"""Project-day totals and relationships from the evidence graph."""
from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timedelta, timezone

from lynchpin.core.evidence_graph import EvidenceEdge, EvidenceGraph, EvidenceNode
from lynchpin.graph.work_correlation import (
    dataset_correlations,
    render_work_correlation_summary,
    render_work_day_correlations,
    strongest_work_correlations,
    summarize_work_correlations,
    work_day_correlations,
)

UTC = timezone.utc


def _make_graph():
    nodes: list[EvidenceNode] = []
    edges: list[EvidenceEdge] = []
    projects = ["sinity-lynchpin", "polylogue", "sinex"]
    for i in range(5):
        day = date(2026, 5, 1) + timedelta(days=i)
        proj = projects[i % 3]
        nodes.append(EvidenceNode(
            id=f"commit:{proj}:{i}",
            kind="commit",
            source="git",
            date=day,
            project=proj,
            summary=f"commit {i}",
            payload={"commit": f"sha{i}", "github_refs": {"prs": [i + 100], "issues": []}},
        ))
        nodes.append(EvidenceNode(
            id=f"focus:{proj}:{i}",
            kind="focus_day",
            source="activitywatch",
            date=day,
            project=proj,
            summary="focus",
            payload={"duration_s": 3600 + i * 600},
        ))
        nodes.append(EvidenceNode(
            id=f"term:{proj}:{i}",
            kind="terminal_session",
            source="terminal",
            date=day,
            project=proj,
            summary="term",
            payload={"duration_s": 600 + i * 60, "command_count": 5 + i},
        ))
        nodes.append(EvidenceNode(
            id=f"ghref:{proj}:{i}",
            kind="github_pr",
            source="github",
            date=day,
            project=proj,
            summary="pr",
            payload={"kind": "pr", "number": i + 200, "lifecycle": "executed"},
        ))
        nodes.append(EvidenceNode(
            id=f"rawlog:{proj}:{i}",
            kind="raw_log",
            source="raw_log",
            date=day,
            project=proj,
            summary="rl",
            payload={"source_path": f"/log/{i}.md", "line_no": str(i)},
        ))
        # add some edges (relations) for dataset_correlations
        edges.append(EvidenceEdge(
            source_id=f"focus:{proj}:{i}",
            target_id=f"term:{proj}:{i}",
            relation="temporal_overlap",
            evidence=f"focus-term {i}",
            weight=0.5 + i * 0.2,
        ))
        edges.append(EvidenceEdge(
            source_id=f"ghref:{proj}:{i}",
            target_id=f"commit:{proj}:{i}",
            relation="same_project_day",
            evidence=f"github-commit {i}",
            weight=0.7,
        ))
    return EvidenceGraph(
        start=date(2026, 5, 1),
        end=date(2026, 5, 5),
        generated_at=datetime(2026, 5, 6, tzinfo=UTC),
        mode="materialized",
        nodes=tuple(nodes),
        edges=tuple(edges),
        caveats=(),
    )


def test_project_days_preserve_evidence_and_count_only_direct_relations():
    graph = _make_graph()
    rows = work_day_correlations(start=graph.start, end=graph.end, graph=graph)
    assert [row.focus_minutes for row in rows] == [60, 70, 80, 90, 100]
    assert all(row.commit_count == row.raw_log_count == 1 for row in rows)
    assert sum(row.shell_command_count for row in rows) == 35
    assert rows[0].github_refs == ("pr#100", "pr#200")
    assert rows[0].github_lifecycles == {"executed": 1}
    assert strongest_work_correlations(rows, limit=1) == (rows[-1],)
    summary = summarize_work_correlations(rows)
    assert summary.source_counts == dict.fromkeys(("git", "github", "raw_log", "activitywatch", "terminal"), 5)
    assert summary.source_pair_counts["activitywatch+git"] == 5
    assert "activitywatch+git=5" in render_work_correlation_summary(summary)
    relations = dataset_correlations(graph, limit=8, include_analysis=False)
    assert [row.sources for row in relations] == [("activitywatch", "terminal")]
    assert relations[0].relation_counts == {"temporal_overlap": 5}


def test_project_days_report_missing_support_and_compact_references():
    graph = _make_graph()
    commit, focus = graph.nodes[:2]
    graph = replace(graph, nodes=(
        replace(commit, payload={"commit": "abc", "github_refs": {"prs": list(range(1, 11))}}),
        replace(focus, date=graph.end),
    ), edges=())
    rows = work_day_correlations(start=graph.start, end=graph.end, graph=graph)
    summary = summarize_work_correlations(rows)
    assert summary.git_without_focus == summary.focus_without_git == 1
    assert summary.cross_source_row_count == 0
    rendered = render_work_day_correlations(rows)
    assert "Commits" in rendered and "Raw Log" in rendered
    assert "pr#1, pr#2, pr#3, pr#4, pr#5, pr#6, pr#7, pr#8 (+2 more)" in rendered
    assert "pr#9" not in rendered


def test_work_day_correlations_distinguish_local_refs_from_fetched_github_items() -> None:
    when = datetime(2026, 5, 5, 12, tzinfo=UTC)

    graph = EvidenceGraph(
        start=when.date(),
        end=when.date(),
        generated_at=when,
        nodes=(
            EvidenceNode(
                id="github:sinity-lynchpin:pr:3",
                kind="github_ref",
                source="github_ref",
                date=when.date(),
                project="sinity-lynchpin",
                summary="pr #3",
                payload={"kind": "pr", "number": 3, "lifecycle": "referenced"},
            ),
        ),
        edges=(),
        caveats=(),
    )

    rows = work_day_correlations(start=when.date(), end=when.date(), graph=graph)

    assert rows[0].sources == ("github_ref",)
    assert rows[0].github_refs == ("pr#3",)
