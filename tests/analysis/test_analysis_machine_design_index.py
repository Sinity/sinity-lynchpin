"""Reports that cite a matched design resolve its ID to the same evidence."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from lynchpin.analysis.machine.attribution_claims import analyze_machine_attribution_claims
from lynchpin.analysis.machine.matched_designs import matched_designs_by_id
from lynchpin.analysis.machine.negative_controls import negative_controls_by_design
from lynchpin.analysis.machine.support_assessment import (
    analyze_machine_support_assessment,
    write_machine_support_assessment,
)
from lynchpin.core.io import save_json

DESIGN = {
    "design_id": "d1", "boundary_id": "b1", "identification_status": "design_ready",
    "support_ceiling": "natural_experiment_design", "difference_in_differences": 5.0,
}


def test_index_keeps_the_last_design_and_every_control() -> None:
    first, last = {"design_id": "d1", "v": 1}, {"design_id": "d1", "v": 2}
    passed, failed = {"design_id": "d1", "status": "passed"}, {"design_id": "d1", "status": "failed"}
    orphan = {"design_id": "absent-design", "status": "passed"}
    malformed: list[Any] = ["text", None, {}, {"design_id": None}, {"design_id": ""}]

    assert matched_designs_by_id({"designs": [first, *malformed, last]}) == {"d1": last}
    assert negative_controls_by_design({"controls": [passed, *malformed, orphan, failed]}) == {
        "d1": [passed, failed], "absent-design": [orphan],
    }


@pytest.mark.parametrize("rows", [None, {}, [], "text"])
def test_index_of_nothing_is_empty(rows: Any) -> None:
    # A null container used to raise TypeError in both reports.
    assert matched_designs_by_id({"designs": rows}) == {} == matched_designs_by_id(None)
    assert negative_controls_by_design({"controls": rows}) == {} == negative_controls_by_design(None)


def _reports(tmp_path: Path, designs: Any, controls: Any) -> tuple[Any, dict[str, Any]]:
    paths = {name: tmp_path / f"{name}.json" for name in ("candidates", "plans", "bundle", "claims", "data", "designs", "controls")}
    save_json(paths["candidates"], {"candidates": [{
        "candidate_id": "c1", "metric": "stage.duration_s", "suspected_factor": "git_boundary:check",
        "mechanism_family": "natural_experiment_boundary",
        "support_ceiling": "natural_experiment_design", "source_ids": ["d1", "b1"],
    }]})
    save_json(paths["plans"], {"plans": []})
    save_json(paths["bundle"], {})
    save_json(paths["claims"], {})
    save_json(paths["data"], {})
    save_json(paths["designs"], {"designs": designs})
    save_json(paths["controls"], {"controls": controls})
    inputs = {
        "candidates_path": paths["candidates"], "plans_path": paths["plans"],
        "manifest_bundle_path": paths["bundle"], "claims_path": paths["claims"],
        "dataset_diagnostics_path": paths["data"], "matched_designs_path": paths["designs"],
        "negative_controls_path": paths["controls"],
    }
    support = tmp_path / "support.json"
    write_machine_support_assessment(support, **inputs)
    claims = analyze_machine_attribution_claims(
        support_assessment_path=support, experiment_claims_path=paths["claims"],
        matched_designs_path=paths["designs"], negative_controls_path=paths["controls"],
    )
    return analyze_machine_support_assessment(**inputs).assessments[0], claims.claims[0]


def test_two_reports_cite_the_same_design_and_controls(tmp_path: Path) -> None:
    stale = {**DESIGN, "identification_status": "underpowered", "boundary_id": "stale"}
    controls = [
        {"design_id": "d1", "control_id": "n1", "status": "passed"},
        {"design_id": "d1", "control_id": "n2", "status": "failed"},
        {"design_id": "other", "control_id": "n3", "status": "passed"},
    ]
    assessment, claim = _reports(tmp_path, [stale, "malformed", DESIGN], controls)

    estimate = claim["payload"]["estimate"]
    assert "d1" in assessment.source_ids and "d1" in claim["source_ids"]
    # Support judged the surviving design ready; the claim describes that row.
    assert not any("identification is" in reason for reason in assessment.refusal_reasons)
    assert estimate["boundary"]["boundary_id"] == "b1"
    assert [row["control_id"] for row in estimate["negative_controls"]] == ["n1", "n2"]
    # Each report still says its own thing about the shared evidence.
    assert any("checks failed" in reason for reason in assessment.refusal_reasons)
    assert estimate["negative_control_sensitivity"]["passed_count"] == 1
    assert estimate["negative_control_sensitivity"]["failed_count"] == 1


def test_two_reports_agree_that_a_design_is_absent(tmp_path: Path) -> None:
    assessment, claim = _reports(tmp_path, None, None)

    assert any("no matched natural-experiment design" in reason for reason in assessment.refusal_reasons)
    assert "boundary" not in claim["payload"]["estimate"]
