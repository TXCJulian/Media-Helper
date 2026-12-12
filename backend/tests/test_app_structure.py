"""Structure guards for the backend restructure.

Characterisation tests: they describe the public surface (route table, OpenAPI
document, per-feature startup) and must keep passing while modules move.
Regenerate the snapshot with ``python -m tests.test_app_structure`` only when
the API is changed on purpose.
"""

import contextlib
import importlib
import json
import logging
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

APP_DIR = Path(__file__).resolve().parent.parent / "app"
SNAPSHOT = Path(__file__).resolve().parent / "data" / "api_snapshot.json"
ALL_FEATURES = "episodes,music,lyrics,cutter,download,encoder"

# Modules that read config at import time, in dependency order.
RELOAD_CHAIN = [
    "app.core.config",
    "app.auth.session",
    "app.directories.scanner",
    "app.directories.watcher",
    "app.directories.routes",
    "app.rename.routes",
    "app.downloader.ydl",
    "app.downloader.routes",
    "app.encoder.routes",
    "app.cutter.routes",
    "app.main",
]


@contextlib.contextmanager
def _app_env(features: str, root: Path):
    media = root / "media"
    media.mkdir(parents=True, exist_ok=True)
    env = {
        "BASE_PATHS": str(media),
        "TVSHOW_FOLDER_NAME": "TV Shows",
        "MUSIC_FOLDER_NAME": "Music",
        "TMDB_API_KEY": "test_key",
        "AUTH_USERNAME": "",
        "AUTH_PASSWORD": "",
        "SECRET_KEY": "test-secret-key",
        "ENABLED_FEATURES": features,
        "TRANSCRIBER_URL": "http://transcriber.invalid",
        "DOWNLOADS_DIR": str(root / "downloads"),
        "DOWNLOADER_DATA_DIR": str(root / "dl-data"),
        "DOWNLOADER_DB": str(root / "dl-data" / "downloader.db"),
        "YT_DLP_COOKIES": "",
        "ENCODER_DATA_DIR": str(root / "enc-data"),
        "ENCODER_DB": str(root / "enc-data" / "encoder.db"),
    }
    with patch.dict(os.environ, env):
        mods = {}
        for name in RELOAD_CHAIN:
            mod = importlib.import_module(name)
            mods[name] = importlib.reload(mod)
        yield mods["app.main"]


def _flatten(routes, prefix=""):
    """Yield (path, methods) for every route, descending into included routers."""
    for r in routes:
        original = getattr(r, "original_router", None)
        if original is not None:
            yield from _flatten(
                original.routes, prefix + (r.include_context.prefix or "")
            )
        else:
            yield prefix + r.path, tuple(sorted(getattr(r, "methods", None) or ()))


def _routes(app) -> set[tuple[str, tuple[str, ...]]]:
    return set(_flatten(app.routes))


def _current_api(root: Path):
    with _app_env(ALL_FEATURES, root) as main_mod:
        return _routes(main_mod.app), main_mod.app.openapi()


def test_route_table_matches_snapshot(tmp_path):
    snap = json.loads(SNAPSHOT.read_text(encoding="utf-8"))
    routes, _ = _current_api(tmp_path)
    expected = {(p, tuple(m)) for p, m in snap["routes"]}
    assert routes == expected


def test_openapi_matches_snapshot(tmp_path):
    snap = json.loads(SNAPSHOT.read_text(encoding="utf-8"))
    _, openapi = _current_api(tmp_path)
    assert json.loads(json.dumps(openapi)) == snap["openapi"]


def test_new_package_inits_are_empty():
    for init in APP_DIR.glob("*/__init__.py"):
        if init.parent.name in {"encoder", "downloader"}:
            continue
        assert init.read_text(encoding="utf-8").strip() == "", init


@pytest.mark.parametrize(
    "feature", ["episodes", "music", "lyrics", "cutter", "download", "encoder"]
)
def test_app_imports_with_single_feature(feature, tmp_path):
    with _app_env(feature, tmp_path) as main_mod:
        with TestClient(main_mod.app) as c:
            response = c.get("/config")
            assert response.status_code == 200
            assert response.json()["features"] == [feature]


def test_main_is_wiring_only():
    text = (APP_DIR / "main.py").read_text(encoding="utf-8")
    assert len(text.splitlines()) <= 80
    for forbidden in (
        "@app.get",
        "@app.post",
        "@app.put",
        "@app.delete",
        "async def ",
        "class ",
    ):
        assert forbidden not in text, forbidden


@pytest.fixture
def startup_records(monkeypatch, caplog, tmp_path):
    """Log records emitted while the app starts with the default features.

    ffmpeg is reported missing so the cutter and downloader startup steps each
    log a deterministic ERROR line.
    """
    import shutil

    monkeypatch.setattr(shutil, "which", lambda *a, **k: None)
    caplog.set_level(logging.INFO)
    return caplog


def test_lifespan_startup_order(startup_records, client):
    messages = [r.getMessage() for r in startup_records.get_records("setup")]

    def index(fragment):
        hits = [i for i, m in enumerate(messages) if fragment in m]
        assert hits, f"{fragment!r} not logged: {messages}"
        return hits[0]

    watcher = index("Watching ")
    cutter = index("Cutter feature requires ffmpeg and ffprobe on PATH")
    downloader = index("Downloader requires ffmpeg and ffprobe on PATH")
    assert watcher < cutter < downloader


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    with tempfile.TemporaryDirectory() as tmp:
        routes, openapi = _current_api(Path(tmp))
    SNAPSHOT.parent.mkdir(parents=True, exist_ok=True)
    SNAPSHOT.write_text(
        json.dumps(
            {
                "routes": sorted([p, list(m)] for p, m in routes),
                "openapi": json.loads(json.dumps(openapi)),
            },
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )
    print(f"wrote {SNAPSHOT} ({len(routes)} routes)")
