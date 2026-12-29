"""DuckDB substrate for Lynchpin's relational data.

Raw evidence stays with the source owner. Promoters write derived tables.
Readers use a single serving generation.
"""

from __future__ import annotations

from lynchpin.substrate.connection import (
    SUBSTRATE_VERSION,
    ServingGeneration,
    connect,
    serving_generation,
    substrate_path,
    apply_schema,
)

__all__ = [
    "SUBSTRATE_VERSION",
    "ServingGeneration",
    "connect",
    "serving_generation",
    "substrate_path",
    "apply_schema",
]
