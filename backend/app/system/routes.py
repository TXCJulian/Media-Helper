from fastapi import APIRouter

from app.core import config

router = APIRouter()


@router.get("/health")
def health():
    return {
        "status": "ok",
        "transcriber": bool(config.TRANSCRIBER_URL),
        "features": config.ENABLED_FEATURES,
        "base_paths": list(config.BASE_PATH_LABELS.keys()),
    }


@router.get("/config")
def get_config():
    return {
        "features": config.ENABLED_FEATURES,
        "base_paths": list(config.BASE_PATH_LABELS.keys()),
    }
