"""Isolated special-postcodes package (high-rise building floors, large offices, PO boxes).

Must only be lazily imported from the dedicated ``export-special`` CLI subcommand.
"""

from __future__ import annotations

__all__ = [
    "buildings",
    "export",
    "geocode",
    "jigyosyo",
    "schema",
]
