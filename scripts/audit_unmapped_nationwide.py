"""Thin CLI wrapper re-exporting ``jp_postal_polygons.unmapped_audit``."""

from __future__ import annotations

from jp_postal_polygons import unmapped_audit as _impl

globals().update({k: v for k, v in vars(_impl).items() if not k.startswith("__")})

if __name__ == "__main__":
    _impl.main()
