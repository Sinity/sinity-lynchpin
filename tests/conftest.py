"""Repository-wide pytest safety boundary.

Default tests must never discover the operator's live data merely because they
run on the operator's workstation. Tests marked ``slow`` are explicit live or
long-running integrations and retain the caller's environment.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def isolate_operator_data(
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[None]:
    if request.node.get_closest_marker("slow") is not None:
        yield
        return

    monkeypatch.setenv("LYNCHPIN_APPLICATION_HEALTH", "0")
    root = tmp_path / "operator-data"
    data = root / "data"
    local = root / "local"
    root.mkdir(parents=True, exist_ok=True)
    registry = tmp_path_factory.mktemp("capture-registry") / "filesystem-layout.json"
    # Synthetic deployment placement, independent of the operator's registry.
    registry.write_bytes((Path(__file__).parent / "fixtures/capture-layout.json").read_bytes())
    isolated_paths = {
        "LYNCHPIN_FILESYSTEM_LAYOUT": registry,
        "LYNCHPIN_DATA_ROOT": data,
        "LYNCHPIN_CAPTURES_ROOT": data / "captures",
        "LYNCHPIN_ACCOUNTS_ROOT": data / "accounts",
        "LYNCHPIN_COMMS_ROOT": data / "comms",
        "LYNCHPIN_HEALTH_ROOT": data / "health",
        "LYNCHPIN_DERIVED_ROOT": data / "derived/lynchpin",
        "LYNCHPIN_LIBRARIES_ROOT": data / "libraries",
        "LYNCHPIN_LOCAL_ROOT": local,
        "LYNCHPIN_ACTIVITYWATCH_DB": root / "activitywatch.sqlite",
        "LYNCHPIN_ACTIVITYWATCH_ARCHIVE_DB_DIR": root / "activitywatch-archives",
        "LYNCHPIN_ACTIVITYWATCH_RAW_DIR": root / "activitywatch-raw",
        "LYNCHPIN_ATUIN_DB": root / "atuin.sqlite",
        "LYNCHPIN_CLIPBOARD_LIVE_FILE": root / "clipboard.json",
        "LYNCHPIN_RAW_LOG_FILE": root / "raw-log.md",
        "LYNCHPIN_DENDRON_ROOT": root / "knowledgebase",
        "LYNCHPIN_SUBSTACK_ROOT": root / "substack",
        "LYNCHPIN_SUBSTACK_DOWNLOADER": root / "substack/sbstck-dl",
        "LYNCHPIN_SINNIX_RUNTIME_INVENTORY_JSON": root / "runtime-inventory.json",
        "LYNCHPIN_XTASK_HISTORY_DB": root / "xtask-history.db",
        "XDG_DATA_HOME": root / "xdg-data",
    }
    for name, path in isolated_paths.items():
        monkeypatch.setenv(name, str(path))
    monkeypatch.setenv("LYNCHPIN_CLIPBOARD_EXPORT_FILES", "")
    monkeypatch.setenv("LYNCHPIN_XTASK_HISTORY_ARCHIVE_DBS", "")
    # Live Chromium profiles are discovered under $HOME, not a data root.
    monkeypatch.setenv("LYNCHPIN_CHROME_PROFILE_DBS", "")

    import lynchpin.core.config as config_module

    monkeypatch.setattr(config_module, "_CONFIG", None)
    yield
    config_module._CONFIG = None


@pytest.fixture(autouse=True)
def _no_live_convergence(request, monkeypatch):
    """Stale reads in tests must never start a real AgentCTL converge job.

    Tests marked ``convergence_request`` patch the subprocess boundary themselves.
    """
    if request.node.get_closest_marker("convergence_request"):
        return
    from lynchpin import materialization

    monkeypatch.setattr(
        materialization,
        "request_convergence",
        lambda: {"requested": False, "error": "convergence disabled in tests"},
    )
