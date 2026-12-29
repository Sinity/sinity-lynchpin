"""Reusable project/date context packs for analysis prompts."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
import logging
import os
from typing import Iterable, Literal, Mapping, Sequence, cast

from ..core.evidence import EvidenceCaveat, dedupe_caveats
from ..core.evidence_graph import EvidenceEdge, EvidenceGraph, EvidenceNode
from .causal_chains import CausalChain, detect_chains
from .current_state import CurrentStateEvidencePack, current_state_evidence_pack, evidence_pack_markdown
from .evidence_graph import build_evidence_graph
from .evidence_projects import selected_projects
from .evidence_views import render_evidence_relations, render_evidence_timeline
from .performance import GraphStageRecorder, log_performance, recorded_stage, sample_performance
from .weak_tags import WeakTagEnrichment, build_weak_tags, render_weak_tag_summary
from .work_correlation import CorrelatedWorkDay, DatasetCorrelation, WorkEvidenceClaim, render_work_day_correlations, strongest_work_correlations
from .work_correlation import dataset_correlations, render_dataset_correlations, render_supported_work_claims, supported_work_claims

log = logging.getLogger(__name__)

SubstrateGraphStatus = Literal[
    "disabled",
    "exact_hit",
    "compatible_hit",
    "materialize_rebuild",
    "missing",
    "read_error",
    "required_miss",
]


class ContextPackSubstrateRequiredError(RuntimeError):
    """Raised when a caller requires a materialized substrate graph."""


@dataclass(frozen=True)
class ContextPackSubstrateState:
    status: SubstrateGraphStatus
    refresh_id: str | None
    message: str


@dataclass(frozen=True)
class ProjectContextSlice:
    project: str
    rows: tuple[CorrelatedWorkDay, ...]
    caveats: tuple[EvidenceCaveat, ...]


@dataclass(frozen=True)
class PhysiologySummary:
    """Operator physiological state over the window, from health + sleep sources.

    Missing days are excluded from every mean (never counted as zero); each
    metric carries the number of days that actually had data. A ``None`` mean
    means no measured data for that signal in the window — not a measured zero.
    These signals are export-bound and frequently stale, so observed last-dates
    and a coverage caveat are surfaced rather than implied.
    """

    window_start: date
    window_end: date
    sleep_hours_mean: float | None
    sleep_days: int
    sleep_score_mean: float | None
    stress_mean: float | None
    stress_days: int
    hrv_rmssd_mean: float | None
    hrv_days: int
    resting_hr_mean: float | None
    resting_hr_days: int
    steps_mean: float | None
    steps_days: int
    last_health_date: date | None
    last_sleep_date: date | None
    caveats: tuple[EvidenceCaveat, ...]


@dataclass(frozen=True)
class ContextPack:
    start: datetime
    end: datetime
    generated_at: datetime
    mode: str
    graph: EvidenceGraph
    substrate_state: ContextPackSubstrateState
    weak_tags: WeakTagEnrichment | None
    evidence_pack: CurrentStateEvidencePack
    dataset_correlations: tuple[DatasetCorrelation, ...]
    claims: tuple[WorkEvidenceClaim, ...]
    projects: tuple[ProjectContextSlice, ...]
    salient_chains: tuple[CausalChain, ...]
    salient_anomalies: tuple[EvidenceNode, ...]
    readiness_forecast: EvidenceNode | None
    caveats: tuple[EvidenceCaveat, ...]
    physiology: PhysiologySummary | None = None


def context_pack(
    *,
    start: datetime,
    end: datetime,
    projects: Sequence[str] | None = None,
    include_github_frontier: bool = False,
    weak_tags: bool = False,
    persist_weak_tags: bool = False,
    exclude_analysis_artifacts: Sequence[str] = (),
    prefer_substrate: bool = False,
    materialize_substrate: bool = False,
) -> ContextPack:
    """Build an LLM-facing context pack with explicit substrate state."""
    graph = None
    substrate_caveat = None
    refresh_id = _current_state_refresh_id(
        start=start.date(),
        end=end.date(),
        projects=projects,
    )
    substrate_state = ContextPackSubstrateState(
        status="disabled",
        refresh_id=None,
        message="Substrate graph lookup disabled.",
    )
    if prefer_substrate and materialize_substrate:
        substrate_caveat = EvidenceCaveat(
            "substrate",
            "partial",
            "Substrate materialization requested; rebuilt and materialized live graph.",
        )
        substrate_state = ContextPackSubstrateState(
            status="materialize_rebuild",
            refresh_id=refresh_id,
            message="Substrate materialization requested; rebuilt and materialized live graph.",
        )
    elif prefer_substrate:
        graph, substrate_caveat, substrate_state = _load_substrate_graph(
            start=start.date(),
            end=end.date(),
            projects=projects,
            refresh_id=refresh_id,
        )
    if graph is None:
        if prefer_substrate and not materialize_substrate:
            required_state = ContextPackSubstrateState(
                status="required_miss",
                refresh_id=refresh_id,
                message=substrate_state.message,
            )
            raise ContextPackSubstrateRequiredError(required_state.message)
        graph = build_evidence_graph(
            start=start.date(),
            end=end.date(),
            projects=projects,
            include_github_frontier=include_github_frontier,
            exclude_analysis_artifacts=exclude_analysis_artifacts,
        )
        if substrate_caveat is not None:
            graph = replace(graph, caveats=dedupe_caveats(graph.caveats + (substrate_caveat,)))
        if materialize_substrate:
            _materialize_context_graph(
                graph,
                refresh_id=refresh_id,
                projects=projects,
            )
    return graph_context_pack(
        graph,
        start=start,
        end=end,
        projects=projects,
        weak_tags=weak_tags,
        persist_weak_tags=persist_weak_tags,
        substrate_state=substrate_state,
    )


def _load_substrate_graph(
    *,
    start: date,
    end: date,
    projects: Sequence[str] | None,
    refresh_id: str,
) -> tuple[EvidenceGraph | None, EvidenceCaveat | None, ContextPackSubstrateState]:
    """Load a previously materialized graph from DuckDB when available."""
    try:
        from lynchpin.substrate import connect
        from lynchpin.substrate.graph import load_evidence_graph
    except ImportError as exc:
        message = f"DuckDB substrate import failed: {exc}"
        return (
            None,
            EvidenceCaveat("substrate", "missing", message),
            ContextPackSubstrateState("read_error", refresh_id, message),
        )
    try:
        with connect(read_only=True) as conn:
            graph = load_evidence_graph(
                conn,
                refresh_id=refresh_id,
            )
            if graph is not None:
                return (
                    cast(EvidenceGraph, graph),
                    None,
                    ContextPackSubstrateState("exact_hit", refresh_id, "Loaded exact materialized DuckDB graph."),
                )
            graph = load_evidence_graph(
                conn,
                start=start,
                end=end,
                projects=tuple(projects) if projects else None,
            )
    except Exception as exc:
        message = f"DuckDB substrate read failed: {exc}"
        return (
            None,
            EvidenceCaveat("substrate", "partial", message),
            ContextPackSubstrateState("read_error", refresh_id, message),
        )
    if graph is None:
        message = "No materialized DuckDB graph matched."
        return (
            None,
            EvidenceCaveat("substrate", "partial", message),
            ContextPackSubstrateState("missing", refresh_id, message),
        )
    return (
        cast(EvidenceGraph, graph),
        None,
        ContextPackSubstrateState("compatible_hit", refresh_id, "Loaded compatible materialized DuckDB graph."),
    )


def _current_state_refresh_id(
    *,
    start: date,
    end: date,
    projects: Sequence[str] | None,
    generation: str | None = None,
) -> str:
    project_key = ",".join(sorted(projects or ())) if projects else "all"
    logical_id = f"current-state:{start.isoformat()}:{end.isoformat()}:{project_key}"
    generation = generation if generation is not None else os.environ.get("LYNCHPIN_GRAPH_GENERATION")
    return f"{logical_id}:generation:{generation}" if generation else logical_id


def materialize_evidence_graph(
    *,
    start: date,
    end: date,
    projects: Sequence[str] | None = None,
    include_github_frontier: bool = False,
    exclude_analysis_artifacts: Sequence[str] = (),
    input_fingerprint: str | None = None,
    generation: str | None = None,
) -> EvidenceGraph:
    """Build and persist a graph without rendering a context pack."""
    if input_fingerprint is None:
        from ..materialization import graph_input_fingerprint

        input_fingerprint = graph_input_fingerprint()
    graph = build_evidence_graph(
        start=start,
        end=end,
        projects=projects,
        include_github_frontier=include_github_frontier,
        exclude_analysis_artifacts=exclude_analysis_artifacts,
    )
    _materialize_context_graph(
        graph,
        refresh_id=_current_state_refresh_id(start=start, end=end, projects=projects, generation=generation),
        projects=projects,
        input_fingerprint=input_fingerprint,
    )
    return graph


def materialize_incremental_evidence_graph(
    *,
    start: date,
    end: date,
    tail_start: date,
    projects: Sequence[str] | None = None,
    include_github_frontier: bool = False,
    exclude_analysis_artifacts: Sequence[str] = (),
    recorder: GraphStageRecorder | None = None,
    input_fingerprint: str | None = None,
    generation: str | None = None,
) -> EvidenceGraph:
    """Replace a bounded graph tail while publishing a coherent full graph.

    The candidate already contains the predecessor through copy-on-write. The
    graph build records that predecessor and writes only nodes from
    ``tail_start`` forward, plus every relation between that tail and
    predecessor nodes that can still participate in a relation.
    The latter includes a bounded date lookback and any earlier interval still
    open at the boundary, so long-lived sessions are not silently disconnected.
    """
    if not start <= tail_start < end:
        raise ValueError("incremental graph tail must fall within the promoted range")
    if input_fingerprint is None:
        from ..materialization import graph_input_fingerprint

        input_fingerprint = graph_input_fingerprint()

    from . import evidence_edges
    from .evidence_graph import _dedupe_edges
    from lynchpin.substrate import apply_schema, connect
    from lynchpin.substrate.graph import (
        archive_evidence_graph_partition,
        compatible_graph_predecessor,
        load_evidence_graph_boundary_nodes,
        promote_incremental_evidence_graph,
    )

    refresh_id = _current_state_refresh_id(start=start, end=end, projects=projects, generation=generation)
    recorder = recorder or GraphStageRecorder.for_window(
        start=tail_start, end=end, refresh_id=refresh_id
    )

    predecessor_started = sample_performance()
    predecessor_token = recorder.start(
        "incremental:predecessor_boundary", window_start=tail_start, window_end=end,
        node_count=0, edge_count=0,
    )
    with connect() as conn:
        apply_schema(conn)
        previous_refresh_id = compatible_graph_predecessor(
            conn,
            current_refresh_id=refresh_id,
            full_start=start,
            tail_start=tail_start,
            projects=tuple(projects or ()),
        )
        if previous_refresh_id is None:
            raise RuntimeError("incremental graph promotion requires a compatible predecessor")
        if previous_refresh_id == refresh_id:
            previous_refresh_id = archive_evidence_graph_partition(
                conn, refresh_id=refresh_id
            )
        boundary_nodes = load_evidence_graph_boundary_nodes(
            conn,
            refresh_id=previous_refresh_id,
            tail_start=tail_start,
            lookback_days=1,
        )
    log_performance(
        log,
        component="incremental_graph",
        stage="predecessor_boundary",
        started=predecessor_started,
        boundary_node_count=len(boundary_nodes),
    )
    recorder.finish(predecessor_token[0], predecessor_token[1], status="completed", node_count=len(boundary_nodes), edge_count=0)

    tail_build_started = sample_performance()
    tail_graph = build_evidence_graph(
        start=tail_start,
        end=end,
        projects=projects,
        include_github_frontier=include_github_frontier,
        exclude_analysis_artifacts=exclude_analysis_artifacts,
        # Snapshot promotion records authoritative dataset readiness after the
        # graph write. Re-running the full catalog audit here walks historical
        # carriers and defeats bounded incremental maintenance.
        include_source_readiness=False,
        recorder=recorder,
    )
    log_performance(
        log,
        component="incremental_graph",
        stage="tail_graph_build",
        started=tail_build_started,
        tail_node_count=len(tail_graph.nodes),
        tail_edge_count=len(tail_graph.edges),
    )
    tail_ids = {node.id for node in tail_graph.nodes}
    relation_nodes = [node for node in boundary_nodes if node.id not in tail_ids and node.date < tail_start]
    relation_nodes.extend(tail_graph.nodes)
    _validate_incremental_relation_inputs(
        relation_nodes=relation_nodes,
        boundary_nodes=boundary_nodes,
        tail_nodes=tail_graph.nodes,
    )
    crossing_edges: list[EvidenceEdge] = []
    with recorded_stage(recorder, "boundary_edge_family:crossing", window_start=tail_start, window_end=end, node_count=lambda: len(relation_nodes), edge_count=lambda: len(crossing_edges)) as _:
        crossing_started = sample_performance()
        crossing_edges.extend(
            evidence_edges.cross_boundary_edges(
                tuple(node for node in relation_nodes if node.id not in tail_ids),
                tail_graph.nodes,
            )
        )
    log_performance(
        log,
        component="incremental_graph",
        stage="crossing_boundary_edges",
        started=crossing_started,
        edge_count=len(crossing_edges),
    )
    incremental_graph = EvidenceGraph(
        start=tail_start,
        end=end,
        generated_at=tail_graph.generated_at,
        mode=tail_graph.mode,
        nodes=tail_graph.nodes,
        edges=_dedupe_edges(tuple(tail_graph.edges) + tuple(crossing_edges)),
        caveats=tail_graph.caveats,
    )
    with connect() as conn:
        apply_schema(conn)
        # The window-derived refresh ID is the serving/publication identity.
        # Copy the predecessor into that new partition and replace only its
        # bounded tail; graph, claims, readiness, and publication then agree
        # on one generation even when the requested end advances.
        graph_write_started = sample_performance()
        with recorded_stage(recorder, "graph_write:incremental", window_start=tail_start, window_end=end, node_count=lambda: len(incremental_graph.nodes), edge_count=lambda: len(incremental_graph.edges)):
            promote_incremental_evidence_graph(
                conn, previous_refresh_id=previous_refresh_id, refresh_id=refresh_id,
                graph=incremental_graph, full_start=start, tail_start=tail_start,
                projects=tuple(projects or ()),
                input_fingerprint=input_fingerprint,
            )
        log_performance(
            log,
            component="incremental_graph",
            stage="candidate_graph_write",
            started=graph_write_started,
            node_count=len(incremental_graph.nodes),
            edge_count=len(incremental_graph.edges),
        )
        from .evidence_graph import analysis_claim_rows
        from lynchpin.substrate.claims import promote_incremental_analysis_claims

        claim_build_started = sample_performance()
        with recorded_stage(recorder, "claim_build", window_start=tail_start, window_end=end, node_count=lambda: len(incremental_graph.nodes), edge_count=lambda: len(incremental_graph.edges)):
            claims = analysis_claim_rows(incremental_graph)
        log_performance(
            log,
            component="incremental_graph",
            stage="analysis_claim_build",
            started=claim_build_started,
            claim_count=len(claims),
        )
        claim_write_started = sample_performance()
        promote_incremental_analysis_claims(
            conn,
            previous_refresh_id=previous_refresh_id,
            refresh_id=refresh_id,
            tail_start=tail_start,
            claims=claims,
        )
        log_performance(
            log,
            component="incremental_graph",
            stage="candidate_claim_write",
            started=claim_write_started,
            claim_count=len(claims),
        )
    return incremental_graph


def _validate_incremental_relation_inputs(
    *,
    relation_nodes: Sequence[EvidenceNode],
    boundary_nodes: Sequence[EvidenceNode],
    tail_nodes: Sequence[EvidenceNode],
) -> None:
    """Reject accidental reintroduction of the full predecessor graph."""
    allowed = {node.id for node in boundary_nodes} | {node.id for node in tail_nodes}
    supplied = {node.id for node in relation_nodes}
    if not supplied <= allowed:
        raise ValueError("incremental relation input contains nodes outside tail/boundary partition")


def _materialize_context_graph(
    graph: EvidenceGraph,
    *,
    refresh_id: str,
    projects: Sequence[str] | None,
    input_fingerprint: str | None = None,
) -> None:
    from .evidence_graph import promote_graph_to_substrate

    promote_graph_to_substrate(
        graph,
        refresh_id=refresh_id,
        projects=tuple(projects or ()),
        input_fingerprint=input_fingerprint,
    )


def _mean_present(values: Iterable[float | int | None]) -> tuple[float | None, int]:
    """Mean over the present (non-None) values; (None, 0) when all are missing."""
    present = [float(v) for v in values if v is not None]
    if not present:
        return None, 0
    return sum(present) / len(present), len(present)


def _build_physiology(*, start: datetime, end: datetime) -> PhysiologySummary | None:
    """Summarize operator physiology (sleep + health) over the window.

    Sourced from the canonical personal daily-signal product, with missing-day
    exclusion and an explicit coverage caveat when observed physiology data ends
    before the requested window. Returns None when neither source has any data
    in the window — so the section is omitted rather than rendering empty rows.
    """
    from ..materialization import ensure_materialized
    from ..sources.personal_signals import iter_personal_daily_signals

    s, e = start.date(), end.date()
    end_exclusive = e + timedelta(days=1)
    try:
        ensure_materialized("personal_daily_signals", window=(s, end_exclusive))
    except Exception:
        pass
    try:
        signals = tuple(iter_personal_daily_signals(start=s, end=end_exclusive, ensure=False))
    except Exception:
        signals = ()

    health_by_day: dict[date, dict[str, float]] = {}
    sleep_by_day: dict[date, dict[str, float]] = {}
    for signal in signals:
        if signal.source == "health":
            health_by_day.setdefault(signal.date, {})[signal.metric] = signal.value
        elif signal.source == "sleep":
            sleep_by_day.setdefault(signal.date, {})[signal.metric] = signal.value

    if not health_by_day and not sleep_by_day:
        return None

    sleep_hours_mean, sleep_days = _mean_present(
        (v / 60.0)
        for row in sleep_by_day.values()
        if (v := row.get("sleep_minutes", row.get("sleep_arch_total_minutes"))) is not None
    )
    sleep_score_mean, _ = _mean_present(row.get("sleep_score") for row in sleep_by_day.values())
    stress_mean, stress_days = _mean_present(row.get("stress_avg") for row in health_by_day.values())
    hrv_mean, hrv_days = _mean_present(row.get("hrv_rmssd") for row in health_by_day.values())
    resting_hr_mean, resting_hr_days = _mean_present(row.get("resting_heart_rate") for row in health_by_day.values())
    steps_mean, steps_days = _mean_present(row.get("steps") for row in health_by_day.values())
    last_health = max(health_by_day, default=None)
    last_sleep = max(sleep_by_day, default=None)

    caveats: list[EvidenceCaveat] = []
    observed_last = max([d for d in (last_health, last_sleep) if d is not None], default=None)
    if observed_last is not None and observed_last < e:
        caveats.append(
            EvidenceCaveat(
                "physiology",
                "partial",
                f"Physiology signals end {observed_last.isoformat()}, before the window "
                f"end {e.isoformat()}; means cover only the observed days, not the full window.",
            )
        )

    return PhysiologySummary(
        window_start=s,
        window_end=e,
        sleep_hours_mean=sleep_hours_mean,
        sleep_days=sleep_days,
        sleep_score_mean=sleep_score_mean,
        stress_mean=stress_mean,
        stress_days=stress_days,
        hrv_rmssd_mean=hrv_mean,
        hrv_days=hrv_days,
        resting_hr_mean=resting_hr_mean,
        resting_hr_days=resting_hr_days,
        steps_mean=steps_mean,
        steps_days=steps_days,
        last_health_date=last_health,
        last_sleep_date=last_sleep,
        caveats=tuple(caveats),
    )


def graph_context_pack(
    graph: EvidenceGraph,
    *,
    start: datetime,
    end: datetime,
    projects: Sequence[str] | None = None,
    weak_tags: bool = False,
    persist_weak_tags: bool = False,
    substrate_state: ContextPackSubstrateState | None = None,
) -> ContextPack:
    """Build a context pack from a prebuilt evidence graph."""
    evidence_pack = current_state_evidence_pack(
        start=start,
        end=end,
        projects=projects,
        include_github_frontier=graph.mode == "network",
        graph=graph,
    )
    slices = _project_slices(evidence_pack.work_correlations, projects=projects)
    dataset_rows = dataset_correlations(graph, limit=16)
    claims = supported_work_claims(evidence_pack.work_correlations, graph=graph, limit=24)
    chains = _select_top_chains(graph, limit=5)
    anomalies = _select_top_anomalies(graph, limit=5)
    readiness = _select_readiness(graph)
    return ContextPack(
        start=start,
        end=end,
        generated_at=datetime.now(timezone.utc),
        mode=graph.mode,
        graph=graph,
        substrate_state=substrate_state or ContextPackSubstrateState(
            status="disabled",
            refresh_id=None,
            message="Context pack was built from a provided graph.",
        ),
        weak_tags=build_weak_tags(graph, persist=persist_weak_tags) if weak_tags else None,
        evidence_pack=evidence_pack,
        dataset_correlations=dataset_rows,
        claims=claims,
        projects=slices,
        salient_chains=chains,
        salient_anomalies=anomalies,
        readiness_forecast=readiness,
        caveats=_pack_caveats(evidence_pack=evidence_pack, graph=graph),
        physiology=_build_physiology(start=start, end=end),
    )


def project_graph_context(
    graph: EvidenceGraph, *, project: str, start: date, end: date
) -> dict[str, object]:
    """Project-only context from one supplied graph, without live source reads."""
    from .work_correlation import work_day_correlations
    from ..core.serialization import jsonable

    nodes = tuple(
        node for node in graph.nodes
        if node.project == project and start <= node.date <= end
    )
    ids = {node.id for node in nodes}
    selected = replace(
        graph, nodes=nodes,
        edges=tuple(edge for edge in graph.edges if edge.source_id in ids and edge.target_id in ids),
    )
    rows = work_day_correlations(start=start, end=end, graph=selected)
    return cast(dict[str, object], jsonable({
        "refresh_id": graph.refresh_id, "start": start, "end": end,
        # Nodes are already restricted to ``project``; the slice needs no
        # second, registry-resolved selection.
        "projects": _project_slices(rows, projects=None),
        "claims": supported_work_claims(rows, graph=selected, limit=24),
        "salient_chains": _select_top_chains(selected, limit=5),
        "salient_anomalies": _select_top_anomalies(selected, limit=5),
        "caveats": graph.caveats, "graph_integrity": graph.graph_integrity,
        "source_refs": [node.id for node in nodes],
    }))


def _render_physiology(p: PhysiologySummary) -> str:
    def fmt(v: float | None, unit: str = "", prec: int = 1) -> str:
        return f"{v:.{prec}f}{unit}" if v is not None else "—"

    lines = [
        f"- Sleep: {fmt(p.sleep_hours_mean, 'h')} mean over {p.sleep_days}d "
        f"(score {fmt(p.sleep_score_mean)})",
        f"- Stress: {fmt(p.stress_mean)} ({p.stress_days}d) · "
        f"HRV rmssd {fmt(p.hrv_rmssd_mean)} ({p.hrv_days}d) · "
        f"resting HR {fmt(p.resting_hr_mean, ' bpm')} ({p.resting_hr_days}d)",
        f"- Steps: {fmt(p.steps_mean, '', 0)} mean ({p.steps_days}d)",
    ]
    for c in p.caveats:
        lines.append(f"- _caveat:_ {c.message}")
    return "\n".join(lines)


def render_context_pack(pack: ContextPack) -> str:
    """Render a context pack for prompt inclusion."""
    from .substrate_confidence import (
        build_substrate_confidence_matrix,
        render_substrate_confidence_matrix,
    )

    matrix = build_substrate_confidence_matrix(
        readiness=pack.evidence_pack.source_readiness,
        graph=pack.graph,
        correlation_rows=pack.evidence_pack.work_correlations,
    )
    lines = [
        f"# Context Pack ({pack.start.date().isoformat()} → {pack.end.date().isoformat()})",
        "",
        f"- Evidence profile: `{pack.mode}`",
        f"- Generated: {pack.generated_at.isoformat(timespec='seconds')}",
        f"- Substrate graph: `{pack.substrate_state.status}` — {pack.substrate_state.message}",
        "",
        "## Substrate Confidence",
        "",
        render_substrate_confidence_matrix(matrix),
        "",
        "## Shared Evidence",
        "",
        evidence_pack_markdown(pack.evidence_pack),
        "",
        "## Chronological Evidence",
        "",
        render_evidence_timeline(pack.graph, limit=32),
        "",
        "## Graph Relations",
        "",
        render_evidence_relations(pack.graph, limit=16),
        "",
        "## Dataset Correlations",
        "",
        render_dataset_correlations(pack.dataset_correlations),
        "",
        "## Supported Work Claims",
        "",
        render_supported_work_claims(pack.claims[:12]),
        "",
    ]
    if pack.salient_chains or pack.salient_anomalies or pack.readiness_forecast is not None:
        lines.extend(["## Temporal Signals", ""])
        if pack.readiness_forecast is not None:
            lines.append(f"**Readiness:** {pack.readiness_forecast.summary}")
            lines.append("")
        if pack.salient_anomalies:
            lines.append("**Anomalies:**")
            for n in pack.salient_anomalies:
                lines.append(f"- {n.date.isoformat()} — {n.summary}")
            lines.append("")
        if pack.salient_chains:
            lines.append("**Temporal evidence chains:**")
            for c in pack.salient_chains:
                lines.append(f"- {c.date.isoformat()} — {c.summary} (temporal proximity score {c.confidence:.0%})")
            lines.append("")
    if pack.physiology is not None:
        lines.extend(
            [
                "## Operator Physiology",
                "",
                _render_physiology(pack.physiology),
                "",
            ]
        )
    if pack.weak_tags is not None:
        lines.extend(
            [
                "## Weak Evidence Tags",
                "",
                render_weak_tag_summary(pack.weak_tags),
                "",
            ]
        )
    content_section = _render_content_metadata_coverage(start=pack.start.date(), end=pack.end.date())
    if content_section:
        lines.extend(["## Content Metadata Coverage", "", content_section, ""])
    closure_section = _render_issue_closure_chains(pack.graph)
    if closure_section:
        lines.extend(["## Issue Closure Chains", "", closure_section, ""])
    relationships_section = _render_project_relationships(pack.graph)
    if relationships_section:
        lines.extend(["## Cross-Project Relationships", "", relationships_section, ""])
    lines.extend(["## Project Slices", ""])
    if not pack.projects:
        lines.append("_No project-specific correlated rows matched the selection._")
    for project in pack.projects:
        lines.extend(
            [
                f"### {project.project}",
                "",
                render_work_day_correlations(strongest_work_correlations(project.rows, limit=8)),
                "",
            ]
        )
        if project.caveats:
            lines.extend(["Caveats:"])
            lines.extend(f"- {caveat.source}: {caveat.message}" for caveat in project.caveats)
            lines.append("")
    if pack.caveats:
        lines.extend(["## Pack Caveats", ""])
        lines.extend(f"- {caveat.source}: {caveat.message}" for caveat in pack.caveats)
    return "\n".join(lines).rstrip()


def _project_slices(
    rows: Sequence[CorrelatedWorkDay],
    *,
    projects: Sequence[str] | None,
) -> tuple[ProjectContextSlice, ...]:
    selected = selected_projects(projects)
    if selected:
        rows = tuple(row for row in rows if row.project in selected)

    grouped: dict[str, list[CorrelatedWorkDay]] = {}
    for row in rows:
        grouped.setdefault(row.project, []).append(row)
    return tuple(
        ProjectContextSlice(project=project, rows=tuple(project_rows), caveats=_project_caveats(project_rows))
        for project, project_rows in sorted(grouped.items())
    )


def _project_caveats(rows: Sequence[CorrelatedWorkDay]) -> tuple[EvidenceCaveat, ...]:
    caveats = []
    if rows and not any(row.has_cross_source_support for row in rows):
        caveats.append(EvidenceCaveat("correlation", "partial", "Project rows have only single-source support in this window."))
    if any("github" in row.sources for row in rows):
        caveats.append(EvidenceCaveat("github", "partial", "GitHub rows require lifecycle interpretation before workload conclusions."))
    if any("github_ref" in row.sources for row in rows):
        caveats.append(EvidenceCaveat("github_ref", "partial", "GitHub refs are commit-subject references unless github_context lifecycle evidence is present."))
    return tuple(caveats)


def _select_top_chains(graph: EvidenceGraph, *, limit: int) -> tuple[CausalChain, ...]:
    chains = detect_chains(graph.nodes, max_gap_minutes=60)
    return tuple(sorted(chains, key=lambda c: c.confidence, reverse=True)[:limit])


def _select_top_anomalies(graph: EvidenceGraph, *, limit: int) -> tuple[EvidenceNode, ...]:
    anomalies = [n for n in graph.nodes if n.kind == "temporal_anomaly"]
    anomalies.sort(
        key=lambda n: float(n.payload.get("score", 0)) if n.payload else 0.0,
        reverse=True,
    )
    return tuple(anomalies[:limit])


def _select_readiness(graph: EvidenceGraph) -> EvidenceNode | None:
    for n in graph.nodes:
        if n.kind == "readiness_forecast":
            return n
    return None


def _render_issue_closure_chains(graph: EvidenceGraph, *, limit: int = 12) -> str:
    """Closure-chain section: only emits when at least one chain is broken,
    partial, or orphaned. Complete-only graphs add no useful prose.

    Per M.9, also includes per-project closure SLOs (median/p75/p90 days
    to close, broken/orphaned/partial/stale-tracking counts) so the reader
    sees both the specific bad chains AND the aggregate health curve.
    """
    from .closure_slos import compute_closure_slos, render_closure_slos
    from .issue_closure_chain import (
        closure_chain_summary,
        detect_closure_chains,
        render_issue_closure_chains,
    )

    chains = detect_closure_chains(graph)
    if not chains:
        return ""
    summary = closure_chain_summary(chains)
    interesting = summary["broken_or_orphaned"] + summary["by_status"].get("partial", 0)
    if interesting == 0:
        # Everything is complete — no diagnostic value worth pack space.
        return ""
    table = render_issue_closure_chains(chains, limit=limit)
    counts = ", ".join(
        f"{status}×{summary['by_status'][status]}"
        for status in ("broken", "orphaned", "partial", "dispositioned", "complete")
        if summary["by_status"].get(status)
    )
    slos = compute_closure_slos(chains)
    slo_table = render_closure_slos(slos)
    return f"_Status: {counts}_\n\n{table}\n\n**Per-project closure SLOs (M.9):**\n\n{slo_table}"


def _render_project_relationships(graph: EvidenceGraph, *, limit: int = 12) -> str:
    """M.11 — emit only when at least one cross-project edge exists."""
    from .project_relationships import (
        build_project_relationships,
        render_project_relationships,
    )

    rel_graph = build_project_relationships(graph)
    if not rel_graph.relationships:
        return ""
    return render_project_relationships(rel_graph, limit=limit)


def _render_content_metadata_coverage(*, start: date, end: date) -> str:
    from ..materialization import ensure_materialized
    from ..sources.activity_content import activity_content_bundle_paths, iter_activity_content_days, iter_activity_title_usage

    try:
        ensure_materialized("activity_content", window=(start, end))
        content_daily, content_usage = activity_content_bundle_paths()
        days = list(iter_activity_content_days(path=content_daily, start=start, end=end, ensure=False))
    except FileNotFoundError:
        return "- Activity-content metadata coverage unavailable: canonical product is missing."
    if not days:
        return ""
    focused = sum(row.focused_seconds for row in days)
    matched = sum(row.matched_seconds for row in days)
    gpt = sum(row.gpt_matched_seconds for row in days)
    activity = _sum_seconds_buckets(row.activity_seconds for row in days)
    topics = _sum_seconds_buckets(row.topic_seconds for row in days)
    content = _sum_seconds_buckets(row.content_type_seconds for row in days)
    unmatched = [
        row
        for row in iter_activity_title_usage(path=content_usage, start=start, end=end, ensure=False)
        if not row.matched
        and row.first_date is not None
        and row.last_date is not None
    ]
    unmatched.sort(key=lambda row: row.focused_seconds, reverse=True)
    lines = [
        f"- Days covered: {len(days)}",
        f"- Focused hours: {focused / 3600:.1f}",
        f"- Title metadata coverage: {(matched / focused):.1%}" if focused else "- Title metadata coverage: unknown (no focused time observed)",
        f"- GPT-classified coverage: {(gpt / focused):.1%}" if focused else "- GPT-classified coverage: unknown (no focused time observed)",
        f"- Top activities: {_format_seconds_buckets(activity)}",
        f"- Top topics: {_format_seconds_buckets(topics)}",
        f"- Top content types: {_format_seconds_buckets(content)}",
    ]
    if unmatched:
        lines.append("- Top unmatched titles:")
        for row in unmatched[:5]:
            title = row.normalized_title.replace("\n", " ")[:96]
            lines.append(f"  - {row.focused_seconds / 3600:.1f}h {row.app}: {title}")
    return "\n".join(lines)


def _sum_seconds_buckets(rows: Iterable[dict[str, float]]) -> dict[str, float]:
    totals: dict[str, float] = {}
    for row in rows:
        for key, value in row.items():
            totals[key] = totals.get(key, 0.0) + float(value)
    return totals


def _format_seconds_buckets(values: Mapping[str, float], *, limit: int = 5) -> str:
    if not values:
        return "-"
    return ", ".join(
        f"{label} {seconds / 3600:.1f}h"
        for label, seconds in sorted(values.items(), key=lambda item: item[1], reverse=True)[:limit]
    )


def _pack_caveats(*, evidence_pack: CurrentStateEvidencePack, graph: EvidenceGraph) -> tuple[EvidenceCaveat, ...]:
    caveats = tuple(evidence_pack.source_readiness.caveats) + evidence_pack.movement.caveats + tuple(graph.caveats)
    return dedupe_caveats(caveats)


__all__ = [
    "ContextPack",
    "ProjectContextSlice",
    "context_pack",
    "graph_context_pack",
    "render_context_pack",
]
