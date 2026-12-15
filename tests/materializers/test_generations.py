from __future__ import annotations

import pytest

from lynchpin.materializers.generations import retain_selected_generation


def test_retains_only_the_selected_generation(tmp_path):
    store = tmp_path / ".product.generations"
    for name in ("gen-old", "gen-new", "legacy-x", "gen-interrupted"):
        (store / name).mkdir(parents=True)
        (store / name / "rows.ndjson").write_text("{}\n")
    (store / "preimage-y-rows.ndjson").write_text("{}\n")
    (store / "writer.lock").write_text("")
    (store / "current").symlink_to("gen-new", target_is_directory=True)

    removed = retain_selected_generation(store)

    assert set(removed) == {"gen-old", "legacy-x", "gen-interrupted", "preimage-y-rows.ndjson"}
    assert sorted(p.name for p in store.iterdir()) == ["current", "gen-new", "writer.lock"]
    assert (store / "current" / "rows.ndjson").exists()


def test_keeps_the_replaced_generation_for_in_flight_readers(tmp_path):
    tmp_path = tmp_path / "store"
    for name in ("gen-a", "gen-b", "gen-c"):
        (tmp_path / name).mkdir(parents=True)
    (tmp_path / "current").symlink_to("gen-c", target_is_directory=True)
    assert retain_selected_generation(tmp_path, previous="gen-b") == ("gen-a",)


def test_without_pointer_nothing_is_removed(tmp_path):
    (tmp_path / "gen-a").mkdir()
    assert retain_selected_generation(tmp_path) == ()
    assert (tmp_path / "gen-a").exists()


def test_rejects_pointer_outside_store(tmp_path):
    (tmp_path / "current").symlink_to("../elsewhere")
    with pytest.raises(ValueError):
        retain_selected_generation(tmp_path)
