import logging
import os

from fastapi import APIRouter, Form, HTTPException

from app.core import config
from app.core.paths import require_feature, validate_path
from app.directories.scanner import _get_all_dirs_cached, _get_music_dirs_cached
from app.rename.episodes import rename_episodes
from app.rename.music import LYRICS_ACTIONS, rename_music

logger = logging.getLogger(__name__)

router = APIRouter()


@router.post("/rename/episodes")
async def rename(
    series: str = Form(..., max_length=200),
    season: int = Form(..., ge=0, le=100),
    directory: str = Form(..., max_length=500),
    dry_run: bool = Form(...),
    assign_seq: bool = Form(...),
    threshold: float = Form(..., ge=0.0, le=1.0),
    lang: str = Form(..., max_length=5),
    base: str = Form(..., max_length=200),
):
    require_feature("episodes")
    try:
        base_path = config.resolve_base(base)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Unknown base: '{base}'")
    tvshow_base = os.path.join(base_path, config.TVSHOW_FOLDER_NAME)
    path = validate_path(tvshow_base, directory)
    if not os.path.isdir(path):
        return {
            "success": False,
            "error": "Directory not found",
            "log": [],
            "directories": _get_all_dirs_cached(),
        }

    logger.info(
        "Renaming episodes: series=%s, season=%d, dir=%s, dry_run=%s",
        series,
        season,
        directory,
        dry_run,
    )

    logs, error = rename_episodes(
        series=series,
        season=season,
        directory=path,
        lang=lang,
        dry_run=dry_run,
        threshold=threshold,
        assign_seq=assign_seq,
    )

    if error:
        logger.error("Episode rename failed: %s", error)

    return {
        "success": error is None,
        "error": error,
        "log": logs,
        "directories": _get_all_dirs_cached(),
    }


@router.post("/rename/music")
async def rename_music_route(
    directory: str = Form(..., max_length=500),
    dry_run: bool = Form(...),
    base: str = Form(..., max_length=200),
    lyrics_action: str = Form("rename", max_length=10),
):
    require_feature("music")
    if lyrics_action not in LYRICS_ACTIONS:
        raise HTTPException(
            status_code=422,
            detail=(
                f"Invalid lyrics action '{lyrics_action}'. Must be one of: "
                + ", ".join(sorted(LYRICS_ACTIONS))
            ),
        )
    try:
        base_path = config.resolve_base(base)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Unknown base: '{base}'")
    music_base = os.path.join(base_path, config.MUSIC_FOLDER_NAME)
    path = validate_path(music_base, directory)
    if not os.path.isdir(path):
        return {
            "success": False,
            "error": "Directory not found",
            "log": [],
            "directories": _get_music_dirs_cached(),
        }

    logger.info(
        "Renaming music: dir=%s, dry_run=%s, lyrics_action=%s",
        directory,
        dry_run,
        lyrics_action,
    )

    logs, error = rename_music(
        directory=path, dry_run=dry_run, lyrics_action=lyrics_action
    )

    if error:
        logger.error("Music rename failed: %s", error)

    return {
        "success": error is None,
        "error": error,
        "log": logs,
        "directories": _get_music_dirs_cached(),
    }
