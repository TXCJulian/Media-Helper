"""Cache key shared by the cutter's per-file preview artifacts (HLS sessions, track remuxes)."""

import hashlib

from app.cutter.probe import _safe_getmtime


def _preview_cache_key(filepath: str) -> str:
    """Build a cache key for a source file (path + mtime)."""
    mtime = _safe_getmtime(filepath)
    key = f"{filepath}:{mtime}"
    return hashlib.sha256(key.encode()).hexdigest()[:12]
