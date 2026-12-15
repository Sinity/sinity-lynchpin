"""Revision-bound campaign evidence. Task closure is independent of proof."""

from __future__ import annotations

from collections import Counter
from datetime import datetime
import json
from typing import Any



def _object(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _rows(value: Any) -> list[dict[str, Any]]:
    return (
        [row for row in value if isinstance(row, dict)]
        if isinstance(value, list)
        else []
    )


def _source(snapshot: dict[str, Any], owner: str) -> dict[str, Any]:
    temporal = _object(snapshot.get("temporal"))
    return {
        "owner": owner,
        "revision": snapshot.get(
            "revision", snapshot.get("task_revision", temporal.get("resolved_revision"))
        ),
        "revision_kind": snapshot.get("revision_kind", "owner_revision"),
        "revision_domain": snapshot.get(
            "revision_domain", "dolt_snapshot" if owner == "beads" else None
        ),
        "observed_at": snapshot.get("observed_at", temporal.get("observed_at")),
        "watermark": snapshot.get("watermark", temporal.get("watermark")),
        "coverage": snapshot.get("coverage", "unknown"),
        "gaps": snapshot.get("gaps", []),
    }


def _task_rows(snapshot: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {
        row["ref"]: row
        for row in _rows(
            snapshot.get("nodes", snapshot.get("items", snapshot.get("beads")))
        )
        if isinstance(row.get("ref"), str)
    }


def _fields(task: dict[str, Any]) -> dict[str, Any]:
    return _object(task.get("fields")) or task


def _metadata(fields: dict[str, Any]) -> dict[str, Any]:
    value = fields.get("metadata")
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return {}
    return _object(value)


def _owner_revision(value: Any) -> str | None:
    if isinstance(value, str) and value:
        return value
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    return None


def _bead_revision(task: dict[str, Any]) -> str | None:
    if (
        task.get("bead_revision_domain") != "beads_row_revision"
        or task.get("bead_revision_coverage") == "unavailable"
    ):
        return None
    return _owner_revision(task.get("bead_revision"))


def _criteria(task: dict[str, Any]) -> list[dict[str, Any]]:
    fields = _fields(task)
    native = fields.get("acceptance_criteria")
    if isinstance(native, list):
        return _rows(native)
    return _rows(_metadata(fields).get("acceptance_criteria"))


def _criterion(criterion: dict[str, Any], bead_revision: str | None) -> dict[str, Any]:
    ac_id = criterion.get("id", criterion.get("ac_id"))
    gaps = ["No owner publishes structured acceptance evidence; the criterion state is unknown"]
    if not ac_id:
        gaps.append("Stable acceptance criterion identity is unavailable")
    return {
        "id": ac_id,
        "revision": bead_revision,
        "revision_domain": "beads_row_revision" if bead_revision is not None else None,
        "acceptance_revision": criterion.get("revision"),
        "text": criterion.get("text"),
        "state": "unknown",
        "gaps": gaps,
    }


def campaign_evidence(
    *,
    project: str,
    bead_refs: list[str],
    task_snapshot: dict[str, Any] | None = None,
    refresh_id: str | None = None,
) -> dict[str, Any]:
    """Report explicit Beads obligations and their acceptance criteria.

    Task closure is independent of proof. No owner currently publishes
    structured attempt, verification or publication records, so acceptance
    states remain unknown rather than inferred.
    """
    prefix = f"sinnix://projects/{project}/beads/"
    if (
        not project
        or not bead_refs
        or any(
            not ref.startswith(prefix)
            or not ref[len(prefix) :]
            or "/" in ref[len(prefix) :]
            for ref in bead_refs
        )
    ):
        raise ValueError(
            "bead_refs must be canonical references in the selected project"
        )
    snapshot = task_snapshot or {}
    temporal = _object(snapshot.get("temporal"))
    sources = {"beads": _source(snapshot, "beads")}
    tasks = _task_rows(snapshot)
    items = []
    for ref in dict.fromkeys(bead_refs):
        task = tasks.get(ref, {})
        fields = _fields(task)
        task_revision = task.get(
            "task_revision",
            snapshot.get(
                "task_revision",
                snapshot.get("revision", temporal.get("resolved_revision")),
            ),
        )
        bead_revision = _bead_revision(task)
        acceptance = [_criterion(ac, bead_revision) for ac in _criteria(task)]
        gaps = []
        ids = [ac["id"] for ac in acceptance if ac["id"]]
        if len(ids) != len(set(ids)):
            for ac in acceptance:
                ac["gaps"].append(
                    "Duplicate acceptance criterion IDs make the selected obligation ambiguous"
                )
        if not task:
            gaps.append("Selected Beads record is unavailable")
        if bead_revision is None:
            gaps.append(
                "Selected Beads row revision is unavailable or has an incomparable domain; the Dolt snapshot revision cannot replace it"
            )
        if not acceptance:
            gaps.append(
                "Acceptance criteria are legacy text or missing; completion is unknown"
            )
        disposition = _metadata(fields).get("disposition")
        evidence_state = (
            disposition if disposition in {"superseded", "decomposed"} else "unknown"
        )
        items.append(
            {
                "bead_ref": ref,
                "task_revision": task_revision,
                "bead_revision": bead_revision,
                "bead_revision_domain": "beads_row_revision"
                if bead_revision is not None
                else None,
                "bead_revision_coverage": task.get("bead_revision_coverage", "unknown"),
                "bead_revision_unavailable_reason": task.get(
                    "bead_revision_unavailable_reason"
                ),
                "task_status": fields.get("status", task.get("status")),
                "evidence_state": evidence_state,
                "acceptance": acceptance,
                "gaps": gaps,
            }
        )
    complete_scope = snapshot.get("complete") is True and all(
        ref in tasks for ref in bead_refs
    )
    counts = Counter(item["evidence_state"] for item in items)
    return {
        "schema_version": 2,
        "product": "campaign_evidence",
        "project": project,
        "bead_refs": list(dict.fromkeys(bead_refs)),
        "items": items,
        "temporal": {
            "requested_ref": snapshot.get("requested_ref", temporal.get("requested")),
            "resolved_ref": sources["beads"]["revision"],
            "observed_at": sources["beads"]["observed_at"],
            "event_time": snapshot.get("event_time", temporal.get("effective_at")),
            "known_at": temporal.get("known_at"),
            "watermark": sources["beads"]["watermark"],
            "refresh_id": None,
            "requested_refresh_id": refresh_id,
            "mode": "owner_snapshots",
        },
        "sources": sources,
        "counts": {
            "observed": len(items),
            "task_closed": sum(i["task_status"] == "closed" for i in items),
            "evidence_states": dict(counts),
            "scope_total": len(items) if complete_scope else None,
            "complete_scope": complete_scope,
        },
        "gaps": [gap for source in sources.values() for gap in source["gaps"]]
        + (
            [
                "Owner snapshots are independent observations, not the requested substrate generation"
            ]
            if refresh_id
            else []
        ),
    }


def campaign_scope_delta(
    baseline: dict[str, Any], target: dict[str, Any]
) -> dict[str, Any]:
    """Retain baseline obligations and distinguish only explicitly recorded changes."""
    before, after = _task_rows(baseline), _task_rows(target)
    complete = baseline.get("complete") is True and target.get("complete") is True
    provenance = _scope_provenance(target, {**before, **after})
    changes = []
    for ref in sorted(before.keys() | after.keys()):
        old, new = before.get(ref), after.get(ref)
        fields = _fields(new or {})
        metadata = _metadata(fields)
        explicit = metadata.get("scope_change")
        kind = "unchanged"
        if old is None:
            kind = (
                explicit
                if explicit in {"discovered_defect", "existing_scope_addition", "split"}
                else "addition_unknown"
            )
        elif new is None:
            kind = "removed" if complete else "missing_unknown"
        elif _fields(old).get("status") == "closed" and fields.get("status") not in {
            None,
            "closed",
        }:
            kind = "reopened"
        elif metadata.get("disposition") in {"superseded", "decomposed"}:
            kind = metadata["disposition"]
        elif _criteria(old) != _criteria(new) or _fields(old).get(
            "acceptance_criteria"
        ) != fields.get("acceptance_criteria"):
            kind = "acceptance_revised"
        created_at = _timestamp(fields.get("created_at"))
        baseline_time = _snapshot_time(baseline)
        creation = (
            (
                "created_since_baseline"
                if created_at > baseline_time
                else "existing_at_baseline"
            )
            if created_at and baseline_time
            else "unknown"
        )
        origins = [edge for edge in provenance if edge["from_ref"] == ref]
        successors = [edge for edge in provenance if edge["to_ref"] == ref]
        decomposition = [
            edge["from_ref"] or edge["from"]
            for edge in successors
            if edge["relation"] == "split_from"
        ]
        superseded_by = [
            edge["from_ref"] or edge["from"]
            for edge in successors
            if edge["relation"] == "supersedes"
        ]
        classification_by_relation = {
            "discovered_from": "discovered_defect"
            if fields.get("issue_type") == "bug"
            else "discovered_work",
            "split_from": "split",
            "supersedes": "replacement",
            "residual_of": "residual",
        }
        classifications = sorted(
            {classification_by_relation[edge["relation"]] for edge in origins}
        )
        if old is None and classifications:
            kind = (
                classifications[0] if len(classifications) == 1 else "provenance_mixed"
            )
        elif old is not None and superseded_by:
            kind = "superseded"
        elif old is not None and decomposition:
            kind = "decomposed"
        changes.append(
            {
                "bead_ref": ref,
                "kind": kind,
                "baseline_obligation": old is not None,
                "baseline": old,
                "target": new,
                "decomposition": decomposition or metadata.get("decomposed_into"),
                "decomposition_complete": None,
                "superseded_by": superseded_by,
                "provenance": origins + successors,
                "scope_classifications": classifications,
                "classification_source": "owner_relations"
                if classifications or successors
                else "metadata"
                if explicit
                else "unknown",
                "membership_change": "added"
                if old is None
                else "retained"
                if new is not None
                else "removed"
                if complete
                else "missing_unknown",
                "task_transition": "unknown"
                if old is None or new is None
                else "reopened"
                if _fields(old).get("status") == "closed"
                and fields.get("status") not in {None, "closed"}
                else "closed"
                if _fields(old).get("status") not in {None, "closed"}
                and fields.get("status") == "closed"
                else "unchanged",
                "origin": metadata.get("origin"),
                "creation": creation if old is None else None,
                "task_status": fields.get("status"),
                "role": _role(new or old or {}),
                "baseline_role": _role(old) if old else None,
            }
        )
    executable_roles_known = (
        all(
            change["role"] != "unknown" and change["baseline_role"] != "unknown"
            for change in changes
        )
        and not baseline.get("unknown_roles")
        and not target.get("unknown_roles")
    )
    baseline_executable = [
        change
        for change in changes
        if change["baseline_obligation"] and change["baseline_role"] == "executable"
    ]
    closed_discoveries = [
        change
        for change in changes
        if change["kind"] == "discovered_defect" and change["task_status"] == "closed"
    ]
    remaining = [
        change
        for change in changes
        if change["target"] is not None
        and change["role"] == "executable"
        and change["task_status"] not in {"closed", None}
    ]
    return {
        "schema_version": 1,
        "product": "campaign_scope_delta",
        "changes": changes,
        "baseline_source": _source(baseline, "beads"),
        "target_source": _source(target, "beads"),
        "provenance_edges": provenance,
        "provenance_coverage": target.get(
            "provenance_coverage", {"complete": False, "state": "unavailable"}
        ),
        "counts": {
            "baseline": len(before) if complete else None,
            "target": len(after) if complete else None,
            "by_kind": dict(Counter(change["kind"] for change in changes)),
            "complete_scope": complete,
            "baseline_executable": len(baseline_executable)
            if complete and executable_roles_known
            else None,
            "closed_discoveries_observed": len(closed_discoveries),
            "task_remaining": len(remaining)
            if complete
            and executable_roles_known
            and all(c["task_status"] is not None for c in changes if c["target"])
            else None,
            "evidence_remaining": None,
            **_leaf_counts(baseline, target),
        },
        "gaps": [
            "Task remaining is a status count; acceptance evidence must be joined separately"
        ]
        + (
            []
            if executable_roles_known
            else ["Executable versus structural roles are not completely declared"]
        )
        + (
            []
            if _object(target.get("provenance_coverage")).get("complete") is True
            else [
                "Scope provenance is incomplete; unclassified additions cannot establish discovery totals"
            ]
        ),
    }


def _timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return stamp if stamp.tzinfo is not None else None


def _role(task: dict[str, Any]) -> str:
    fields = _fields(task)
    declared = _metadata(fields).get("closure_role")
    if declared in {"work", "leaf"}:
        return "executable"
    if declared in {"executable", "gate", "decision", "structural"}:
        return str(declared)
    if fields.get("issue_type") in {"gate", "decision"}:
        return str(fields["issue_type"])
    return "unknown"


def _snapshot_time(snapshot: dict[str, Any]) -> datetime | None:
    temporal = _object(snapshot.get("temporal"))
    selected = _timestamp(temporal.get("requested")) or _timestamp(
        temporal.get("effective_at")
    )
    if selected is None and temporal.get("requested") in {
        None,
        "HEAD",
        "current",
        "latest",
        "now",
    }:
        selected = _timestamp(temporal.get("observed_at"))
    return selected


def _scope_provenance(
    snapshot: dict[str, Any], tasks: dict[str, dict[str, Any]]
) -> list[dict[str, Any]]:
    identities = {
        task.get("id", ref.rsplit("/", 1)[-1]): ref for ref, task in tasks.items()
    }

    def canonical(value: Any) -> str | None:
        if not isinstance(value, str):
            return None
        if value.startswith("sinnix://projects/") and "/beads/" in value:
            return value
        return identities.get(value)

    result = []
    for edge in _rows(snapshot.get("provenance_edges")):
        relation = edge.get("relation")
        if relation not in {
            "discovered_from",
            "split_from",
            "supersedes",
            "residual_of",
        }:
            continue
        result.append(
            {
                **edge,
                "from_ref": canonical(edge.get("from")),
                "to_ref": canonical(edge.get("to")),
            }
        )
    return result


def _leaf_refs(snapshot: dict[str, Any]) -> set[str] | None:
    tasks = _task_rows(snapshot)
    if (
        snapshot.get("complete") is not True
        or any(_role(task) == "unknown" for task in tasks.values())
        or snapshot.get("unknown_roles")
    ):
        return None
    executable = {ref for ref, task in tasks.items() if _role(task) == "executable"}
    declared = {
        ref
        for ref, task in tasks.items()
        if _metadata(_fields(task)).get("closure_role") == "leaf"
    }
    graph_leaves = snapshot.get("graph_leaves")
    if not isinstance(graph_leaves, list):
        return declared if declared == executable else None
    identities = {
        task.get("id", ref.rsplit("/", 1)[-1]): ref for ref, task in tasks.items()
    }
    graph_refs = {
        value if value in tasks else identities.get(value)
        for value in graph_leaves
        if isinstance(value, str)
    }
    if (
        None in graph_refs
        or len(graph_refs) != len(graph_leaves)
        or not declared.issubset(graph_refs)
    ):
        return None
    return {ref for ref in executable if ref in graph_refs}


def _leaf_counts(
    baseline: dict[str, Any], target: dict[str, Any]
) -> dict[str, int | None]:
    before, after = _task_rows(baseline), _task_rows(target)
    starting, current = _leaf_refs(baseline), _leaf_refs(target)
    baseline_status_known = starting is not None and all(
        _fields(before[ref]).get("status") is not None for ref in starting
    )
    target_status_known = (
        starting is not None
        and target.get("complete") is True
        and all(
            ref in after and _fields(after[ref]).get("status") is not None
            for ref in starting
        )
    )
    baseline_time, target_time = _snapshot_time(baseline), _snapshot_time(target)
    creation_times = {
        ref: _timestamp(_fields(after[ref]).get("created_at"))
        for ref in current or set()
    }
    created_count = None
    if (
        current is not None
        and starting is not None
        and baseline_time
        and target_time
        and baseline_time <= target_time
        and all(
            stamp is not None and stamp <= target_time
            for stamp in creation_times.values()
        )
    ):
        created_count = sum(
            stamp is not None and stamp > baseline_time
            for stamp in creation_times.values()
        )
    return {
        "baseline_closed_leaves": sum(
            _fields(before[ref]).get("status") == "closed" for ref in starting or set()
        )
        if baseline_status_known
        else None,
        "starting_leaves_closed_at_target": sum(
            _fields(after[ref]).get("status") == "closed" for ref in starting or set()
        )
        if target_status_known
        else None,
        "starting_open_leaves_closed_at_target": sum(
            _fields(before[ref]).get("status") != "closed"
            and _fields(after[ref]).get("status") == "closed"
            for ref in starting or set()
        )
        if baseline_status_known and target_status_known
        else None,
        "newly_created_leaves": created_count,
    }
