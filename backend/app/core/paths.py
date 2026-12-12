import os

from fastapi import HTTPException

from app.core import config


def require_feature(name: str):
    """Raise 404 if feature is not enabled."""
    if name not in config.ENABLED_FEATURES_SET:
        raise HTTPException(status_code=404, detail=f"Feature '{name}' is not enabled")


def validate_path(base: str, user_input: str) -> str:
    """Validate that resolved path stays within base directory."""
    resolved = os.path.realpath(os.path.join(base, user_input))
    base_resolved = os.path.realpath(base)
    if not resolved.startswith(base_resolved + os.sep) and resolved != base_resolved:
        raise HTTPException(status_code=400, detail="Invalid directory path")
    return resolved
