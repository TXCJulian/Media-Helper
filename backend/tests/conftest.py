import os
from unittest.mock import patch

import pytest


@pytest.fixture
def tmp_media_dir(tmp_path):
    """Create a temporary media directory structure."""
    tvshows = tmp_path / "TV Shows"
    music = tmp_path / "Music"
    tvshows.mkdir()
    music.mkdir()
    return tmp_path


@pytest.fixture
def tmp_tvshow_dir(tmp_media_dir):
    """Create a temporary TV show directory with sample video files."""
    show_dir = tmp_media_dir / "TV Shows" / "TestShow" / "Season 01"
    show_dir.mkdir(parents=True)

    for name in ["Episode.One.S01E01.mkv", "Episode.Two.S01E02.mkv", "Episode.Three.S01E03.mkv"]:
        (show_dir / name).write_bytes(b"\x00" * 100)

    return show_dir


@pytest.fixture
def tmp_music_dir(tmp_media_dir):
    """Create a temporary music directory."""
    artist_dir = tmp_media_dir / "Music" / "TestArtist" / "TestAlbum"
    artist_dir.mkdir(parents=True)
    return artist_dir


@pytest.fixture
def tmp_tvshow_pattern_dir(tmp_media_dir):
    """Create a TV show directory with pattern-only filenames (DVD/Blu-ray style)."""
    show_dir = tmp_media_dir / "TV Shows" / "PatternShow" / "Season 01"
    show_dir.mkdir(parents=True)

    for name in ["S01E01.mkv", "S01E02.mkv", "S01E03.mkv"]:
        (show_dir / name).write_bytes(b"\x00" * 100)

    return show_dir


@pytest.fixture
def tmp_tvshow_mixed_dir(tmp_media_dir):
    """Create a TV show directory with mixed filenames - some with titles, some pattern-only."""
    show_dir = tmp_media_dir / "TV Shows" / "MixedShow" / "Season 01"
    show_dir.mkdir(parents=True)

    for name in ["Episode.One.S01E01.mkv", "S01E02.mkv", "Wrong.Name.S01E03.mkv"]:
        (show_dir / name).write_bytes(b"\x00" * 100)

    return show_dir


@pytest.fixture
def base_label(tmp_media_dir):
    """Return the base label for the tmp_media_dir."""
    return os.path.basename(str(tmp_media_dir))


@pytest.fixture
def client(tmp_media_dir, tmp_path):
    """Create a test client with mocked paths."""
    with patch.dict(os.environ, {
        "BASE_PATHS": str(tmp_media_dir),
        "TVSHOW_FOLDER_NAME": "TV Shows",
        "MUSIC_FOLDER_NAME": "Music",
        "TMDB_API_KEY": "test_key",
        "AUTH_USERNAME": "",
        "AUTH_PASSWORD": "",
        "SECRET_KEY": "test-secret-key",
        # The download feature is on by default, so its lifespan startup runs
        # for every test using this fixture. Point its state at tmp_path so the
        # suite never touches the real /downloads or /data/downloader.
        "DOWNLOADS_DIR": str(tmp_path / "downloads"),
        "DOWNLOADER_DATA_DIR": str(tmp_path / "dl-data"),
        "DOWNLOADER_DB": str(tmp_path / "dl-data" / "downloader.db"),
        "YT_DLP_COOKIES": "",
    }):
        import importlib
        import app.core.config as config_mod
        importlib.reload(config_mod)
        import app.auth.session as auth_mod
        importlib.reload(auth_mod)
        import app.directories.scanner as get_dirs_mod
        importlib.reload(get_dirs_mod)
        import app.directories.watcher as dir_watcher_mod
        importlib.reload(dir_watcher_mod)
        import app.directories.routes as dir_routes_mod
        importlib.reload(dir_routes_mod)
        import app.rename.routes as rename_routes_mod
        importlib.reload(rename_routes_mod)
        # routes.py copies config values into its own namespace at import time,
        # so it must be reloaded after config for those paths to take effect.
        import app.downloader.ydl as ydl_mod
        importlib.reload(ydl_mod)
        import app.downloader.routes as routes_mod
        importlib.reload(routes_mod)
        import app.main as main_mod
        import app.cutter.routes as cutter_routes_mod
        importlib.reload(cutter_routes_mod)
        importlib.reload(main_mod)

        # The cutter's startup thread runs real GPU / tone-map detection when
        # ffmpeg is installed; left running, it rewrites hwaccel's module state
        # while later tests patch it. No test needs it.
        with patch("app.core.hwaccel.warm_up", lambda: None), TestClient(
            main_mod.app
        ) as c:
            yield c


from fastapi.testclient import TestClient
