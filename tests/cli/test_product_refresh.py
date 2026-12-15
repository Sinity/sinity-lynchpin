from __future__ import annotations

from pathlib import Path


def test_nightly_descriptor_uses_candidate_incremental_publication() -> None:
    import tomllib

    descriptor = tomllib.loads((Path(__file__).parents[2] / ".agentctl/project.toml").read_text())
    nightly = descriptor["operations"]["converge"]
    assert nightly["exec"] == descriptor["operations"]["promote_incremental"]["exec"]
    assert nightly["result"] == "exit"


def test_descriptor_has_one_convergence_route() -> None:
    import tomllib

    descriptor = tomllib.loads((Path(__file__).parents[2] / ".agentctl/project.toml").read_text())
    operations = descriptor["operations"]
    assert "materialize_node" not in operations and "promote_node" not in operations
    assert not any("agentctl_plan" in " ".join(op["exec"]) for op in operations.values())
    assert operations["refresh_keylog"]["exec"][:3] == ["python", "-m", "lynchpin.cli.product_refresh"]
