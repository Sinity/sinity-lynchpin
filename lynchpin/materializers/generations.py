"""Retention for regenerable product generation stores."""

from __future__ import annotations

import os
import shutil
from pathlib import Path

__all__ = ["retain_selected_generation"]


def retain_selected_generation(
    store: Path, *, previous: str | None = None, pointer: str = "current"
) -> tuple[str, ...]:
    """Remove every entry of ``store`` except the selected generation.

    Product generations are regenerable from retained owner inputs, so only the
    generation the pointer selects is kept, plus ``previous`` (the generation it
    replaced) because a reader may have resolved that path just before the
    switch. Callers hold the product writer lock; lock files stay. Returns the
    removed entry names.
    """
    link = store / pointer
    if not link.is_symlink():
        return ()
    selected = os.readlink(link)
    if "/" in selected or not (store / selected).is_dir():
        raise ValueError(f"generation pointer does not select a local generation: {link}")
    removed: list[str] = []
    for entry in sorted(store.iterdir()):
        if entry.name in {pointer, selected, previous} or entry.name.endswith(".lock"):
            continue
        if entry.is_dir() and not entry.is_symlink():
            shutil.rmtree(entry)
        else:
            entry.unlink()
        removed.append(entry.name)
    if removed:
        descriptor = os.open(store, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    return tuple(removed)
