from __future__ import annotations

from copy import deepcopy

import pytest

from lynchpin.analysis.projects.campaign import campaign_evidence, campaign_scope_delta


REF = "sinnix://projects/demo/beads/demo-1"
SHA = "a" * 40


def snapshot(*, status="closed", revision="task-v2"):
    return {
        "project_id": "demo",
        "task_revision": "dolt-snapshot-v3",
        "nodes": [
            {
                "ref": REF,
                "id": "demo-1",
                "status": status,
                "bead_revision": revision,
                "bead_revision_domain": "beads_row_revision",
                "bead_revision_coverage": "partial_update_coverage",
                "acceptance_criteria": [
                    {"id": "AC-1", "revision": revision, "text": "Behavior holds"}
                ],
            }
        ],
        "complete": True,
        "coverage": {"complete": True, "state": "complete"},
        "temporal": {
            "requested": "HEAD",
            "resolved_revision": "dolt-snapshot-v3",
            "observed_at": "2026-01-02T00:00:00Z",
            "watermark": None,
        },
    }


def test_scope_counts_require_complete_selected_snapshot():
    tasks = snapshot()
    tasks["complete"] = False
    result = product(tasks)
    assert result["counts"]["scope_total"] is None
    assert result["counts"]["observed"] == 1


def test_scope_delta_retains_decomposed_baseline_and_unclassified_additions():
    baseline, target = snapshot(), snapshot()
    target["nodes"][0]["metadata"] = {
        "disposition": "decomposed",
        "decomposed_into": [REF + "a"],
    }
    target["nodes"].append(
        {"ref": REF + "a", "id": "demo-1a", "title": "New defect found"}
    )
    target["nodes"].append(
        {
            "ref": REF + "b",
            "id": "demo-1b",
            "metadata": {"scope_change": "discovered_defect"},
        }
    )
    result = campaign_scope_delta(baseline, target)
    rows = {r["bead_ref"]: r for r in result["changes"]}
    assert rows[REF]["kind"] == "decomposed"
    assert rows[REF]["baseline_obligation"] is True
    assert rows[REF + "a"]["kind"] == "addition_unknown"
    assert rows[REF + "b"]["kind"] == "discovered_defect"


def test_missing_scope_member_is_not_retired_with_partial_coverage():
    target = {"nodes": [], "complete": False}
    result = campaign_scope_delta(snapshot(), target)
    assert result["changes"][0]["kind"] == "missing_unknown"
    assert result["counts"]["target"] is None


def test_public_scope_route_preserves_baseline(monkeypatch):
    from lynchpin.mcp.tools.public import lynchpin_project

    monkeypatch.setattr("lynchpin.analysis.projects.owner_products.read_tasks", lambda *a, **kw: snapshot())
    result = lynchpin_project(
        action="campaign_scope_delta",
        project="demo",
        roots=[REF],
        baseline="baseline-revision",
    )
    assert result["ok"] is True
    assert result["data"]["changes"][0]["baseline_obligation"] is True


def test_scope_accounting_keeps_status_separate_and_requires_declared_roles():
    baseline, target = snapshot(status="open"), snapshot(status="open")
    baseline["temporal"]["effective_at"] = "2026-01-01T00:00:00Z"
    baseline["nodes"][0]["metadata"] = {"closure_role": "work"}
    target["nodes"][0]["metadata"] = {"closure_role": "work"}
    target["nodes"].append(
        {
            "ref": REF + "a",
            "created_at": "2025-01-01T00:00:00Z",
            "status": "closed",
            "metadata": {"scope_change": "discovered_defect", "closure_role": "work"},
        }
    )
    result = campaign_scope_delta(baseline, target)
    assert result["counts"]["baseline_executable"] == 1
    assert result["counts"]["closed_discoveries_observed"] == 1
    assert result["counts"]["task_remaining"] == 1
    assert result["counts"]["evidence_remaining"] is None
    assert result["changes"][1]["creation"] == "existing_at_baseline"


@pytest.mark.parametrize(
    "relation,issue_type,expected",
    [
        ("discovered_from", "bug", "discovered_defect"),
        ("discovered_from", "task", "discovered_work"),
        ("split_from", "task", "split"),
        ("supersedes", "task", "replacement"),
        ("residual_of", "task", "residual"),
    ],
)
def test_scope_consumes_owner_provenance_without_expanding_membership(
    relation, issue_type, expected
):
    baseline, target = snapshot(status="open"), snapshot(status="open")
    target["nodes"].append(
        {"ref": REF + "a", "id": "demo-1a", "status": "open", "issue_type": issue_type}
    )
    target["provenance_edges"] = [
        {
            "from": "demo-1a",
            "to": "demo-1",
            "relation": relation,
            "native_relation": relation.replace("_", "-"),
        },
        {
            "from": "outside",
            "to": "demo-1a",
            "relation": "discovered_from",
            "native_relation": "discovered-from",
        },
    ]
    target["provenance_coverage"] = {
        "complete": True,
        "state": "complete",
        "frontier": [],
    }
    result = campaign_scope_delta(baseline, target)
    rows = {row["bead_ref"]: row for row in result["changes"]}
    assert set(rows) == {REF, REF + "a"}
    assert rows[REF + "a"]["kind"] == expected
    assert rows[REF + "a"]["classification_source"] == "owner_relations"
    assert rows[REF]["baseline_obligation"] is True
    assert result["provenance_edges"][1]["from_ref"] is None
    if relation == "split_from":
        assert rows[REF]["kind"] == "decomposed"
        assert rows[REF]["decomposition"] == [REF + "a"]
        assert rows[REF]["decomposition_complete"] is None
    if relation == "supersedes":
        assert rows[REF]["kind"] == "superseded"


def test_gateway_metadata_split_edge_preserves_original_obligation():
    baseline, target = snapshot(status="open"), snapshot(status="open")
    target["nodes"].append({"id": "demo-1a", "ref": REF + "a", "status": "open"})
    edge = {
        "from": "demo-1a",
        "to": "demo-1",
        "relation": "split_from",
        "native_relation": None,
        "metadata_key": "split_from",
        "source": "issue_metadata",
        "target_kind": "bead",
    }
    target["provenance_edges"] = [edge]
    target["provenance_coverage"] = {"complete": True, "state": "complete"}

    result = campaign_scope_delta(baseline, target)
    rows = {row["bead_ref"]: row for row in result["changes"]}

    assert set(rows) == {REF, REF + "a"}
    assert rows[REF]["kind"] == "decomposed"
    assert rows[REF]["baseline_obligation"] is True
    assert rows[REF]["decomposition"] == [REF + "a"]
    assert rows[REF]["decomposition_complete"] is None
    assert rows[REF + "a"]["kind"] == "split"
    assert rows[REF + "a"]["classification_source"] == "owner_relations"
    assert result["provenance_edges"] == [
        {**edge, "from_ref": REF + "a", "to_ref": REF}
    ]


def test_leaf_status_and_creation_counts_keep_baseline_and_target_denominators():
    baseline, target = snapshot(), snapshot()
    baseline["nodes"][0]["metadata"] = '{"closure_role":"leaf"}'
    baseline["nodes"].append(
        {
            "id": "demo-1b",
            "ref": REF + "b",
            "status": "open",
            "metadata": {"closure_role": "leaf"},
        }
    )
    baseline["graph_leaves"] = ["demo-1", "demo-1b"]
    baseline["temporal"].update(
        requested="2026-01-01T00:00:00Z", effective_at="2025-12-30T00:00:00Z"
    )
    target["nodes"] = deepcopy(baseline["nodes"])
    target["nodes"][1]["status"] = "closed"
    target["nodes"].append(
        {
            "id": "demo-1c",
            "ref": REF + "c",
            "status": "open",
            "created_at": "2026-01-01T12:00:00Z",
            "metadata": {"closure_role": "leaf"},
        }
    )
    for row in target["nodes"][:2]:
        row["created_at"] = "2025-12-31T00:00:00Z"
    target["graph_leaves"] = ["demo-1", "demo-1b", "demo-1c"]
    result = campaign_scope_delta(baseline, target)
    assert result["counts"]["baseline_closed_leaves"] == 1
    assert result["counts"]["starting_leaves_closed_at_target"] == 2
    assert result["counts"]["starting_open_leaves_closed_at_target"] == 1
    assert result["counts"]["newly_created_leaves"] == 1
    target["nodes"][2].pop("created_at")
    assert (
        campaign_scope_delta(baseline, target)["counts"]["newly_created_leaves"] is None
    )
    target["complete"] = False
    partial = campaign_scope_delta(baseline, target)
    assert partial["counts"]["baseline_closed_leaves"] == 1
    assert partial["counts"]["starting_leaves_closed_at_target"] is None


def test_unknown_roles_cannot_supply_exact_leaf_counts():
    baseline, target = snapshot(), snapshot()
    baseline["graph_leaves"] = ["demo-1"]
    target["graph_leaves"] = ["demo-1"]
    counts = campaign_scope_delta(baseline, target)["counts"]
    assert counts["baseline_closed_leaves"] is None
    assert counts["newly_created_leaves"] is None


def test_equal_revision_text_in_another_domain_cannot_verify_acceptance():
    tasks = snapshot()
    tasks["nodes"][0]["bead_revision_domain"] = "dolt_commit"
    assert product(tasks)["items"][0]["acceptance"][0]["state"] == "unknown"




def product(tasks=None):
    return campaign_evidence(project="demo", bead_refs=[REF], task_snapshot=tasks or snapshot())


def test_closed_task_is_not_completion_without_acceptance_evidence():
    result = product()
    item = result["items"][0]
    assert item["task_status"] == "closed"
    assert item["evidence_state"] == "unknown"
    assert item["acceptance"][0]["state"] == "unknown"
    assert item["acceptance"][0]["text"] == "Behavior holds"
    assert result["counts"]["task_closed"] == 1
    assert set(result["sources"]) == {"beads"}


def test_campaign_evidence_never_invokes_retired_agentctl_routes(monkeypatch):
    import subprocess

    def refuse(*_args, **_kwargs):
        raise AssertionError("campaign evidence must not shell out")

    monkeypatch.setattr(subprocess, "run", refuse)
    assert product()["items"][0]["evidence_state"] == "unknown"


def test_declared_disposition_is_reported():
    tasks = snapshot()
    tasks["nodes"][0]["metadata"] = {"disposition": "superseded"}
    assert product(tasks)["items"][0]["evidence_state"] == "superseded"


def test_legacy_text_criteria_and_duplicate_ids_are_gaps():
    tasks = snapshot()
    tasks["nodes"][0]["acceptance_criteria"] = "Behavior holds"
    assert product(tasks)["items"][0]["acceptance"] == []
    tasks = snapshot()
    tasks["nodes"][0]["acceptance_criteria"].append({"id": "AC-1", "text": "Another"})
    assert any("Duplicate" in gap for ac in product(tasks)["items"][0]["acceptance"] for gap in ac["gaps"])


@pytest.mark.parametrize("row_revision", [7123456789012345678, "7123456789012345678"])
def test_gateway_row_revision_is_kept_separate_from_dolt_revision(row_revision):
    result = product(snapshot(revision=row_revision))
    item = result["items"][0]
    assert item["task_revision"] == "dolt-snapshot-v3"
    assert item["bead_revision"] == "7123456789012345678"
    assert item["acceptance"][0]["revision_domain"] == "beads_row_revision"


def test_absent_row_revision_never_falls_back_to_snapshot_hash():
    tasks = snapshot()
    tasks["nodes"][0].pop("bead_revision")
    tasks["task_revision"] = "task-v2"
    item = product(tasks)["items"][0]
    assert item["bead_revision"] is None
    assert any("row revision" in gap for gap in item["gaps"])


def test_current_observations_do_not_claim_requested_substrate_generation():
    result = campaign_evidence(
        project="demo", bead_refs=[REF], task_snapshot=snapshot(), refresh_id="old-generation",
    )
    assert result["temporal"]["refresh_id"] is None
    assert result["temporal"]["requested_refresh_id"] == "old-generation"
    assert any("generation" in gap for gap in result["gaps"])


def test_public_campaign_route_reads_only_beads(monkeypatch):
    from lynchpin.mcp.tools.public import lynchpin_project

    monkeypatch.setattr("lynchpin.analysis.projects.owner_products.read_tasks", lambda *a, **kw: snapshot())
    result = lynchpin_project(action="campaign_evidence", project="demo", roots=[REF])
    assert result["ok"] is True
    assert result["data"]["items"][0]["evidence_state"] == "unknown"
