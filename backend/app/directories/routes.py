import logging

from fastapi import APIRouter, HTTPException, Query

from app.core import config
from app.core.paths import require_feature
from app.directories.scanner import (
    _get_all_dirs_cached,
    _get_cutter_dirs_cached,
    _get_download_dirs_cached,
    _get_music_dirs_cached,
)
from app.directories.watcher import clear_directory_caches

logger = logging.getLogger(__name__)

router = APIRouter()


@router.get("/directories/tvshows")
def list_directories(
    series: str | None = Query(None, description="Series filter", max_length=200),
    season: int | None = Query(None, description="Season number", ge=0, le=100),
):
    require_feature("episodes")
    all_dirs = _get_all_dirs_cached()

    # nach Serie filtern
    filtered = all_dirs
    if series:
        series_lc = series.lower()
        filtered = [d for d in filtered if series_lc in d["path"].lower()]

    # nach Staffel filtern
    if season is not None:
        season_str = f"{season:02d}"
        pattern = f"/season {season_str}"
        filtered = [d for d in filtered if d["path"].lower().endswith(pattern)]

    return {"directories": filtered}


@router.get("/directories/music")
def list_music_directories(
    artist: str | None = Query(None, description="Artist filter", max_length=200),
    album: str | None = Query(None, description="Album filter", max_length=200),
):
    if "music" not in config.ENABLED_FEATURES_SET and "lyrics" not in config.ENABLED_FEATURES_SET:
        raise HTTPException(status_code=404, detail="No music features enabled")
    all_dirs = _get_music_dirs_cached()

    filtered = all_dirs
    if artist:
        artist_lc = artist.lower()
        filtered = [d for d in filtered if artist_lc in d["path"].lower()]

    if album:
        album_lc = album.lower()
        result = []
        for d in filtered:
            parts = d["path"].split("/")
            if len(parts) >= 2:
                rest_path = "/".join(parts[1:]).lower()
                if album_lc in rest_path:
                    result.append(d)
        filtered = result

    return {"directories": filtered}


@router.post("/directories/refresh")
def refresh_directories():
    clear_directory_caches()
    logger.info("Directory cache refreshed manually.")
    return {"status": "ok"}


@router.get("/directories/media")
def list_media_directories(
    search: str | None = Query(None, description="Text filter", max_length=200),
):
    require_feature("cutter")
    all_dirs = _get_cutter_dirs_cached()

    filtered = all_dirs
    if search:
        search_lc = search.lower()
        filtered = [d for d in filtered if search_lc in d["path"].lower()]

    return {"directories": filtered}


@router.get("/directories/download")
def list_download_directories(
    search: str | None = Query(None, description="Text filter", max_length=200),
):
    require_feature("download")
    all_dirs = _get_download_dirs_cached()

    filtered = all_dirs
    if search:
        search_lc = search.lower()
        filtered = [d for d in all_dirs if search_lc in d["path"].lower()]

    return {"directories": filtered}
