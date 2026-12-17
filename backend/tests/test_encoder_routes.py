import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel

from app.encoder import routes as routes_mod
from app.encoder import runtime as runtime_mod

PRESET_DOC = {
    "PresetList": [
        {
            "PresetName": "NVENC",
            "VideoEncoder": "nvenc_h265",
            "VideoPreset": "medium",
            "FileFormat": "av_mkv",
        }
    ]
}


class FakeClient:
    def __init__(self, encoders=("x264", "nvenc_h265"), status="ok"):
        self._encoders = list(encoders)
        self._status = status

    def health(self):
        return {
            "status": self._status,
            "handbrake_version": "1.9.2",
            "encoders": self._encoders,
            "allowed_roots": ["/media3"],
            "workers": 1,
        }


class FakeRuntime:
    def __init__(self, watch_paths):
        self.watch_paths = watch_paths
        self.replacements = []

    def replace_watch_paths(self, paths):
        self.replacements.append(paths)
        self.watch_paths = paths
        return paths

    def start_reprocess_all(self):
        return {"run_id": "bulk-run", "status": "started"}

    def stop_reprocess_all(self):
        return {"status": "stopping"}


class FailingRuntime(FakeRuntime):
    def replace_watch_paths(self, paths):
        raise RuntimeError("watcher start failed")


class RuntimeStore:
    """Small settings store for runtime recovery tests.

    The production store's SQLite implementation is exercised elsewhere; these
    fakes isolate the watcher/store failure boundary that must recover without
    starting watchdog threads.
    """

    def __init__(self, paths, *, fail_rollback=False, fail_writes=()):
        import json

        self._value = json.dumps(paths)
        self._fail_rollback = fail_rollback
        self._fail_writes = set(fail_writes)
        self._writes = 0

    def get_setting(self, _key, default):
        return self._value if self._value is not None else default

    def set_setting(self, _key, value):
        self._writes += 1
        if self._writes in self._fail_writes or (
            self._fail_rollback and self._writes == 2
        ):
            raise OSError("database unavailable during rollback")
        self._value = value


class RuntimeWatcher:
    def __init__(self, _store, *, paths, **_kwargs):
        self.paths = paths
        self.started = False
        self.stopped = False

    def start(self):
        self.started = True
        if self.paths == ["/base/new"]:
            raise OSError("observer failed to start")

    def stop(self):
        self.stopped = True


class StableRuntimeWatcher(RuntimeWatcher):
    def start(self):
        self.started = True


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(routes_mod.config, "ENCODER_DB", str(tmp_path / "e.db"))
    monkeypatch.setattr(routes_mod.config, "ENCODER_WATCH_PATHS", ["/media3/Movies"])
    monkeypatch.setattr(routes_mod, "_client", FakeClient())
    routes_mod.reset_state_for_tests()
    routes_mod.register_runtime(FakeRuntime(["/media3/Movies"]))
    app = FastAPI()
    app.include_router(routes_mod.router)
    routes_mod.register_error_handlers(app)
    with TestClient(app) as c:
        yield c
    routes_mod.reset_state_for_tests()


def test_health_derives_a_vendor_label_from_the_encoder_list(client):
    """/health has no gpu_name, so the pill's label is derived from what the
    machine can actually do -- which is truer than a device name anyway."""
    body = client.get("/api/encoder/health").json()
    assert body["status"] == "ok"
    assert body["vendor"] == "NVENC"


def test_vendor_is_cpu_when_no_hardware_encoder_is_present(client, monkeypatch):
    monkeypatch.setattr(routes_mod, "_client", FakeClient(encoders=("x264", "x265")))
    assert client.get("/api/encoder/health").json()["vendor"] == "CPU"


def test_config_reports_the_watch_paths(client):
    assert client.get("/api/encoder/config").json()["watch_paths"] == ["/media3/Movies"]


def test_config_saves_an_explicit_empty_list(client, tmp_path, monkeypatch):
    """An explicit empty configuration pauses watching rather than resetting defaults."""
    movies = tmp_path / "Movies"
    movies.mkdir()
    runtime = FakeRuntime([str(movies)])
    routes_mod.register_runtime(runtime)
    monkeypatch.setattr(routes_mod.config, "BASE_PATHS", [str(tmp_path)])

    response = client.put("/api/encoder/config", json={"watch_paths": []})

    assert response.status_code == 200
    assert response.json()["watch_paths"] == []
    assert runtime.replacements == [[]]


def test_config_rejects_a_path_outside_base_without_replacing(
    client, tmp_path, monkeypatch
):
    """Rejecting an invalid update must leave the active watcher untouched."""
    runtime = FakeRuntime(["/media/Movies"])
    routes_mod.register_runtime(runtime)
    monkeypatch.setattr(routes_mod.config, "BASE_PATHS", [str(tmp_path / "allowed")])

    response = client.put(
        "/api/encoder/config", json={"watch_paths": [str(tmp_path / "outside")]}
    )

    assert response.status_code == 400
    assert response.json()["code"] == "invalid_watch_path"
    assert runtime.replacements == []


def test_config_accepts_a_directory_below_a_configured_base(
    client, tmp_path, monkeypatch
):
    runtime = FakeRuntime([])
    routes_mod.register_runtime(runtime)
    monkeypatch.setattr(routes_mod.config, "BASE_PATHS", [str(tmp_path.parent)])
    visible = tmp_path / "visible"
    visible.mkdir()

    response = client.put("/api/encoder/config", json={"watch_paths": [str(visible)]})

    assert response.status_code == 200
    assert runtime.replacements == [[str(visible.resolve())]]


def test_picker_canonical_path_survives_validation_with_a_symlinked_base(
    client, tmp_path, monkeypatch
):
    real_base = tmp_path / "real-media"
    movies = real_base / "Movies"
    movies.mkdir(parents=True)
    linked_base = tmp_path / "media-link"
    try:
        linked_base.symlink_to(real_base, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks not supported in this environment")
    monkeypatch.setattr(routes_mod.config, "BASE_PATHS", [str(linked_base)])
    runtime = FakeRuntime([])
    routes_mod.register_runtime(runtime)

    listed = client.get("/api/encoder/directories").json()["directories"]
    canonical = next(
        item["path"] for item in listed if item["path"] == str(movies.resolve())
    )
    response = client.put("/api/encoder/config", json={"watch_paths": [canonical]})

    assert response.status_code == 200
    assert runtime.replacements == [[str(movies.resolve())]]


def test_persisted_canonical_watch_path_reloads_with_a_symlinked_base(
    tmp_path, monkeypatch
):
    real_base = tmp_path / "real-media"
    movies = real_base / "Movies"
    movies.mkdir(parents=True)
    linked_base = tmp_path / "media-link"
    try:
        linked_base.symlink_to(real_base, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks not supported in this environment")
    monkeypatch.setattr(routes_mod.config, "BASE_PATHS", [str(linked_base)])
    store = RuntimeStore([str(movies.resolve())])
    runtime = runtime_mod.EncoderRuntime(
        store,
        type("Queue", (), {"plan_new": lambda *_args: None})(),
        default_paths=[],
        settle_seconds=0,
        valid_extensions={".mkv"},
        validate_paths=routes_mod._validate_watch_paths,
    )

    assert runtime.watch_paths == [str(movies.resolve())]


def test_config_replacement_failure_uses_the_encoder_error_envelope(
    client, tmp_path, monkeypatch
):
    watch_path = tmp_path / "Movies"
    watch_path.mkdir()
    routes_mod.register_runtime(FailingRuntime([]))
    monkeypatch.setattr(routes_mod.config, "BASE_PATHS", [str(tmp_path)])

    response = client.put(
        "/api/encoder/config", json={"watch_paths": [str(watch_path)]}
    )

    assert response.status_code == 500
    assert response.json() == {
        "code": "watch_paths_replace_failed",
        "reason": "watcher start failed",
    }


def test_runtime_restarts_old_watcher_when_rollback_persistence_fails(monkeypatch):
    """A failed replacement cannot split persisted and observed folders."""
    store = RuntimeStore(["/base/old"], fail_rollback=True)
    monkeypatch.setattr(runtime_mod, "EncoderWatcher", RuntimeWatcher)
    runtime = runtime_mod.EncoderRuntime(
        store,
        type("Queue", (), {"plan_new": lambda *_args: None})(),
        default_paths=["/base/old"],
        settle_seconds=0,
        valid_extensions={".mkv"},
    )
    runtime.start()

    with pytest.raises(RuntimeError, match="Could not replace"):
        runtime.replace_watch_paths(["/base/new"])

    assert runtime._watcher.paths == ["/base/old"]
    assert runtime._watcher.started is True
    assert runtime.watch_paths == ["/base/old"]


def test_runtime_restarts_old_watcher_when_initial_persistence_fails(monkeypatch):
    """A failed update write must also restore the active observer."""
    store = RuntimeStore(["/base/old"], fail_writes={1})
    monkeypatch.setattr(runtime_mod, "EncoderWatcher", StableRuntimeWatcher)
    runtime = runtime_mod.EncoderRuntime(
        store,
        type("Queue", (), {"plan_new": lambda *_args: None})(),
        default_paths=["/base/old"],
        settle_seconds=0,
        valid_extensions={".mkv"},
    )
    runtime.start()

    with pytest.raises(RuntimeError, match="Could not replace"):
        runtime.replace_watch_paths(["/base/new"])

    assert runtime._watcher.paths == ["/base/old"]
    assert runtime._watcher.started is True


def test_runtime_keeps_the_old_watcher_when_retiring_it_fails(monkeypatch):
    """A failed retirement must not leave both old and new watchers running."""
    watchers = []

    class OldStopFailureWatcher:
        def __init__(self, _store, *, paths, **_kwargs):
            self.paths = paths
            self.started = False
            self.stopped = False
            watchers.append(self)

        def start(self):
            self.started = True

        def stop(self):
            if self.paths == ["/base/old"]:
                raise OSError("old observer would not stop")
            self.stopped = True

    store = RuntimeStore(["/base/old"])
    monkeypatch.setattr(runtime_mod, "EncoderWatcher", OldStopFailureWatcher)
    runtime = runtime_mod.EncoderRuntime(
        store,
        type("Queue", (), {"plan_new": lambda *_args: None})(),
        default_paths=["/base/old"],
        settle_seconds=0,
        valid_extensions={".mkv"},
    )
    runtime.start()

    with pytest.raises(RuntimeError, match="Could not stop"):
        runtime.replace_watch_paths(["/base/new"])

    assert watchers == [runtime._watcher]
    assert runtime._watcher.started is True
    assert runtime._watcher.paths == ["/base/old"]
    assert runtime.watch_paths == ["/base/old"]


def test_runtime_never_overlaps_watchers_when_both_stop_operations_fail(
    monkeypatch,
):
    """A failed update cannot depend on either live watcher stopping cleanly."""
    watchers = []

    class DoubleStopFailureWatcher:
        def __init__(self, _store, *, paths, **_kwargs):
            self.paths = paths
            self.active = False
            self.stop_attempts = 0
            watchers.append(self)

        def start(self):
            self.active = True

        def stop(self):
            self.stop_attempts += 1
            raise OSError(f"{self.paths} observer would not stop")

    store = RuntimeStore(["/base/old"])
    monkeypatch.setattr(runtime_mod, "EncoderWatcher", DoubleStopFailureWatcher)
    runtime = runtime_mod.EncoderRuntime(
        store,
        type("Queue", (), {"plan_new": lambda *_args: None})(),
        default_paths=["/base/old"],
        settle_seconds=0,
        valid_extensions={".mkv"},
    )
    runtime.start()

    with pytest.raises(RuntimeError, match="Could not stop"):
        runtime.replace_watch_paths(["/base/new"])

    assert [watcher.paths for watcher in watchers if watcher.active] == [["/base/old"]]
    assert runtime._watcher is watchers[0]
    assert runtime.watch_paths == ["/base/old"]


def test_runtime_enters_an_error_state_when_the_only_live_watcher_cannot_stop(
    monkeypatch,
):
    """An uncertain sole watcher must not be presented as the durable config."""
    watchers = []

    class PartialStartFailureWatcher:
        def __init__(self, _store, *, paths, **_kwargs):
            self.paths = paths
            self.active = False
            watchers.append(self)

        def start(self):
            self.active = True
            if self.paths == ["/base/new"]:
                raise OSError("new observer only partly started")

        def stop(self):
            if self.paths == ["/base/new"]:
                raise OSError("new observer would not stop")
            self.active = False

    store = RuntimeStore(["/base/old"])
    monkeypatch.setattr(runtime_mod, "EncoderWatcher", PartialStartFailureWatcher)
    runtime = runtime_mod.EncoderRuntime(
        store,
        type("Queue", (), {"plan_new": lambda *_args: None})(),
        default_paths=["/base/old"],
        settle_seconds=0,
        valid_extensions={".mkv"},
    )
    runtime.start()

    with pytest.raises(RuntimeError, match="unavailable until restart"):
        runtime.replace_watch_paths(["/base/new"])

    assert [watcher.paths for watcher in watchers if watcher.active] == [["/base/new"]]
    with pytest.raises(RuntimeError, match="unavailable until restart"):
        _ = runtime.watch_paths


def test_importing_a_preset_document_stores_its_leaves(client):
    r = client.post("/api/encoder/presets", json={"document": PRESET_DOC})
    assert r.status_code == 200
    assert [p["name"] for p in client.get("/api/encoder/presets").json()] == ["NVENC"]


def test_preview_marks_unsupported_without_storing(client, monkeypatch):
    document = {
        "PresetList": [
            {
                "PresetName": "NVENC",
                "VideoEncoder": "nvenc_h265",
                "VideoPreset": "medium",
                "FileFormat": "av_mkv",
                "Custom": {"kept": True},
            },
            {
                "PresetName": "QSV",
                "VideoEncoder": "qsv_h265",
                "VideoPreset": "speed",
                "FileFormat": "av_mp4",
            },
        ]
    }
    monkeypatch.setattr(routes_mod, "_client", FakeClient(encoders=("nvenc_h265",)))

    response = client.post("/api/encoder/presets/preview", json={"document": document})

    assert response.status_code == 200
    assert response.json()["presets"] == [
        {"name": "NVENC", "encoder": "nvenc_h265", "supported": True, "reason": None},
        {
            "name": "QSV",
            "encoder": "qsv_h265",
            "supported": False,
            "reason": "The connected encoder does not provide 'qsv_h265'",
        },
    ]
    assert routes_mod.get_store().list_presets() == []


def test_selected_import_reports_unselected_and_preserves_leaf_fields(
    client, monkeypatch
):
    document = {
        "PresetList": [
            {
                "PresetName": "NVENC",
                "VideoEncoder": "nvenc_h265",
                "VideoPreset": "medium",
                "FileFormat": "av_mkv",
                "Custom": {"kept": True},
            },
            {
                "PresetName": "QSV",
                "VideoEncoder": "qsv_h265",
                "VideoPreset": "speed",
                "FileFormat": "av_mp4",
            },
        ]
    }
    monkeypatch.setattr(routes_mod, "_client", FakeClient(encoders=("nvenc_h265",)))

    response = client.post(
        "/api/encoder/presets",
        json={"document": document, "include_names": ["NVENC"]},
    )

    assert response.status_code == 200
    assert response.json() == {
        "imported": ["NVENC"],
        "skipped": [],
        "unselected": ["QSV"],
    }
    assert routes_mod.get_store().list_presets()[0].body["Custom"] == {"kept": True}


def test_selected_import_rejects_names_absent_from_the_document(client):
    response = client.post(
        "/api/encoder/presets",
        json={"document": PRESET_DOC, "include_names": ["missing"]},
    )

    assert response.status_code == 400
    assert response.json()["code"] == "invalid_preset"
    assert "missing" in response.json()["reason"]


def test_selected_import_rejects_an_explicit_empty_selection(client):
    response = client.post(
        "/api/encoder/presets",
        json={"document": PRESET_DOC, "include_names": []},
    )

    assert response.status_code == 400
    assert response.json() == {
        "code": "invalid_preset_selection",
        "reason": "Select at least one supported preset to import",
    }


def test_selected_import_rejects_selection_when_none_are_usable(client, monkeypatch):
    document = {
        "PresetList": [
            {
                "PresetName": "QSV",
                "VideoEncoder": "qsv_h265",
                "VideoPreset": "speed",
                "FileFormat": "av_mp4",
            },
        ]
    }
    monkeypatch.setattr(routes_mod, "_client", FakeClient(encoders=("nvenc_h265",)))

    response = client.post(
        "/api/encoder/presets",
        json={"document": document, "include_names": ["QSV"]},
    )

    assert response.status_code == 400
    assert response.json()["code"] == "encoder_unavailable"
    assert "None of the selected presets can run" in response.json()["reason"]


def test_individual_preset_round_trips_the_complete_leaf(client):
    """An edit must retain HandBrake fields the app does not model itself."""
    body = {
        "PresetName": "NVENC",
        "VideoEncoder": "nvenc_h265",
        "VideoPreset": "slow",
        "FileFormat": "av_mkv",
        "AudioCopyMask": ["copy:aac"],
        "Custom": {"kept": True},
    }
    assert (
        client.put("/api/encoder/presets/NVENC", json={"body": body}).status_code == 200
    )
    assert client.get("/api/encoder/presets/NVENC").json()["body"] == body


def test_individual_preset_requires_leaf_name_to_match_url(client):
    """Writing the leaf under another key would make rule targets misleading."""
    response = client.put(
        "/api/encoder/presets/other", json={"body": PRESET_DOC["PresetList"][0]}
    )
    assert response.status_code == 400
    assert response.json()["code"] == "invalid_preset"


def test_getting_a_missing_individual_preset_returns_not_found(client):
    response = client.get("/api/encoder/presets/missing")
    assert response.status_code == 404
    assert response.json()["code"] == "preset_not_found"


def test_individual_preset_rejects_an_unreported_encoder(client, monkeypatch):
    """A one-leaf edit cannot use the import endpoint's skip semantics."""
    monkeypatch.setattr(routes_mod, "_client", FakeClient(encoders=("x264",)))
    response = client.put(
        "/api/encoder/presets/NVENC", json={"body": PRESET_DOC["PresetList"][0]}
    )
    assert response.status_code == 400
    assert response.json()["code"] == "encoder_unavailable"


def test_individual_preset_requires_encoder_capability_data(client, monkeypatch):
    monkeypatch.setattr(routes_mod, "_client", FakeClient(encoders=()))
    response = client.put(
        "/api/encoder/presets/NVENC", json={"body": PRESET_DOC["PresetList"][0]}
    )
    assert response.status_code == 503
    assert response.json()["code"] == "encoder_unreachable"


def test_a_document_with_no_usable_preset_at_all_is_rejected(client, monkeypatch):
    """Filtering at upload keeps an unusable preset out of the system entirely,
    rather than surfacing as a failed job an hour later. With nothing left to
    import there is no partial success to report, so this is still a 400."""
    monkeypatch.setattr(routes_mod, "_client", FakeClient(encoders=("x264",)))
    r = client.post("/api/encoder/presets", json={"document": PRESET_DOC})
    assert r.status_code == 400
    assert r.json()["code"] == "encoder_unavailable"
    assert "nvenc_h265" in r.json()["reason"]


def test_unusable_presets_are_skipped_rather_than_failing_the_document(client):
    """A stock HandBrake export describes every vendor's hardware presets --
    QSV, VCN, Media Foundation, VideoToolbox -- and no single machine has them
    all. Rejecting the document over presets the user was never going to use
    made their own HandBrake export un-importable, which is how this was found.
    """
    document = {
        "PresetList": [
            {
                "PresetName": "NVENC",
                "VideoEncoder": "nvenc_h265",
                "VideoPreset": "medium",
                "FileFormat": "av_mkv",
            },
            {
                "PresetName": "QSV",
                "VideoEncoder": "qsv_h265",
                "VideoPreset": "speed",
                "FileFormat": "av_mp4",
            },
        ]
    }
    r = client.post("/api/encoder/presets", json={"document": document})
    assert r.status_code == 200
    body = r.json()
    assert body["imported"] == ["NVENC"]
    assert [s["name"] for s in body["skipped"]] == ["QSV"]
    assert "qsv_h265" in body["skipped"][0]["reason"]

    # Only the usable one is actually stored.
    assert [p["name"] for p in client.get("/api/encoder/presets").json()] == ["NVENC"]


def test_import_says_so_when_the_encoder_list_cannot_be_read(client, monkeypatch):
    """An unreachable encoder must not be reported as one that lacks every
    encoder in the document -- that sends the user to fix their presets when
    the real problem is the service being down."""
    monkeypatch.setattr(routes_mod, "_client", FakeClient(encoders=()))
    r = client.post("/api/encoder/presets", json={"document": PRESET_DOC})
    assert r.status_code == 503
    assert r.json()["code"] == "encoder_unreachable"


def test_a_malformed_document_is_rejected(client):
    r = client.post("/api/encoder/presets", json={"document": {"PresetList": [{}]}})
    assert r.status_code == 400
    assert r.json()["code"] == "invalid_preset"


def test_deleting_a_preset(client):
    client.post("/api/encoder/presets", json={"document": PRESET_DOC})
    assert client.delete("/api/encoder/presets/NVENC").status_code == 204
    assert client.delete("/api/encoder/presets/NVENC").status_code == 404


def test_rules_round_trip(client):
    payload = {
        "rules": [
            {
                "id": "r1",
                "conditions": [{"field": "height", "op": ">=", "value": 2160}],
                "target": "skip",
            }
        ],
        "fallback": "skip",
    }
    assert client.put("/api/encoder/rules", json=payload).status_code == 200
    body = client.get("/api/encoder/rules").json()
    assert body["rules"][0]["id"] == "r1"
    assert body["fallback"] == "skip"


def test_a_rule_naming_an_unknown_field_is_rejected(client):
    """Caught at save time: a typo'd field would otherwise be a rule that
    silently never fires."""
    payload = {
        "rules": [
            {
                "id": "r1",
                "conditions": [{"field": "heigth", "op": ">=", "value": 1}],
                "target": "skip",
            }
        ],
        "fallback": "skip",
    }
    r = client.put("/api/encoder/rules", json=payload)
    assert r.status_code == 400
    assert "heigth" in r.json()["reason"]


def test_a_rule_targeting_an_unknown_preset_is_rejected(client):
    payload = {
        "rules": [{"id": "r1", "conditions": [], "target": "Ghost"}],
        "fallback": "skip",
    }
    assert client.put("/api/encoder/rules", json=payload).status_code == 400


def test_test_endpoint_reports_the_match_without_encoding(
    client, monkeypatch, tmp_path
):
    """Rule-ordering mistakes are otherwise invisible until an hour of 4K
    encoding has been spent."""
    watch_root = tmp_path / "Movies"
    watch_root.mkdir()
    candidate = watch_root / "x.mkv"
    candidate.write_bytes(b"")
    monkeypatch.setattr(routes_mod.config, "ENCODER_WATCH_PATHS", [str(watch_root)])
    routes_mod.register_runtime(FakeRuntime([str(watch_root)]))

    client.post("/api/encoder/presets", json={"document": PRESET_DOC})
    client.put(
        "/api/encoder/rules",
        json={
            "rules": [
                {
                    "id": "r1",
                    "conditions": [{"field": "height", "op": ">=", "value": 4320}],
                    "target": "NVENC",
                },
                {
                    "id": "r2",
                    "conditions": [{"field": "height", "op": ">=", "value": 720}],
                    "target": "NVENC",
                },
            ],
            "fallback": "skip",
        },
    )
    monkeypatch.setattr(
        routes_mod,
        "probe",
        lambda _p: {"height": 1080, "size": 1, "video_codec": "h264"},
    )
    body = client.post("/api/encoder/test", json={"path": str(candidate)}).json()
    assert body["matched_rule"] == "r2"
    assert body["target"] == "NVENC"
    assert body["evaluated"] == ["r1", "r2"]
    assert body["facts"]["height"] == 1080


def test_test_endpoint_reports_a_probe_failure_as_a_400(client, monkeypatch, tmp_path):
    watch_root = tmp_path / "Movies"
    watch_root.mkdir()
    candidate = watch_root / "x.txt"
    candidate.write_bytes(b"")
    monkeypatch.setattr(routes_mod.config, "ENCODER_WATCH_PATHS", [str(watch_root)])
    routes_mod.register_runtime(FakeRuntime([str(watch_root)]))

    def _boom(_p):
        raise routes_mod.ProbeError("not a video")

    monkeypatch.setattr(routes_mod, "probe", _boom)
    r = client.post("/api/encoder/test", json={"path": str(candidate)})
    assert r.status_code == 400
    assert r.json()["code"] == "probe_failed"


# ---- Critical 1: /test is an unauthenticated SSRF and file-existence -----
# ---- oracle without containment/isfile checks -----------------------------


def test_test_endpoint_rejects_a_url_style_path(client, monkeypatch):
    """ffprobe resolves protocols, not just paths -- `ffprobe http://...`
    issues a real HTTP request. Without a containment check this endpoint,
    unauthenticated by default, would let a caller make the server reach
    anything on its network."""
    probed = []
    monkeypatch.setattr(routes_mod, "probe", lambda p: probed.append(p) or {})
    r = client.post("/api/encoder/test", json={"path": "http://10.0.0.5:8080/admin"})
    assert r.status_code == 400
    assert r.json()["code"] == "invalid_path"
    assert probed == []  # probe() must never have been reached


def test_test_endpoint_rejects_a_path_outside_the_watch_roots(
    client, monkeypatch, tmp_path
):
    """An absolute path outside every configured root, even if it happens to
    exist on disk, must not be probed or reveal anything about itself."""
    outside = tmp_path / "outside" / "secret.txt"
    outside.parent.mkdir()
    outside.write_bytes(b"shhh")
    probed = []
    monkeypatch.setattr(routes_mod, "probe", lambda p: probed.append(p) or {})
    r = client.post("/api/encoder/test", json={"path": str(outside)})
    assert r.status_code == 400
    assert r.json()["code"] == "invalid_path"
    assert probed == []


def test_test_endpoint_rejects_a_symlink_escaping_the_watch_root(
    client, monkeypatch, tmp_path
):
    """realpath must run before the containment check, or a symlink inside
    the watch root pointing outside it would bypass the allow-list."""
    watch_root = tmp_path / "Movies"
    watch_root.mkdir()
    outside = tmp_path / "outside.mkv"
    outside.write_bytes(b"real content")
    link = watch_root / "innocent.mkv"
    try:
        link.symlink_to(outside)
    except OSError:
        pytest.skip("symlinks not supported in this environment")
    monkeypatch.setattr(routes_mod.config, "ENCODER_WATCH_PATHS", [str(watch_root)])
    routes_mod.register_runtime(FakeRuntime([str(watch_root)]))
    probed = []
    monkeypatch.setattr(routes_mod, "probe", lambda p: probed.append(p) or {})
    r = client.post("/api/encoder/test", json={"path": str(link)})
    assert r.status_code == 400
    assert r.json()["code"] == "invalid_path"
    assert probed == []


def test_test_endpoint_accepts_a_legitimate_in_root_file(client, monkeypatch, tmp_path):
    watch_root = tmp_path / "Movies"
    watch_root.mkdir()
    candidate = watch_root / "Film.mkv"
    candidate.write_bytes(b"")
    monkeypatch.setattr(routes_mod.config, "ENCODER_WATCH_PATHS", [str(watch_root)])
    routes_mod.register_runtime(FakeRuntime([str(watch_root)]))
    monkeypatch.setattr(routes_mod, "probe", lambda _p: {"height": 1080})
    r = client.post("/api/encoder/test", json={"path": str(candidate)})
    assert r.status_code == 200


def test_test_endpoint_rejects_a_nonexistent_path_inside_the_watch_root(
    client, monkeypatch, tmp_path
):
    """Containment alone is not enough: a path that resolves inside a watch
    root but does not exist must not be handed to probe()."""
    watch_root = tmp_path / "Movies"
    watch_root.mkdir()
    probed = []
    monkeypatch.setattr(routes_mod.config, "ENCODER_WATCH_PATHS", [str(watch_root)])
    monkeypatch.setattr(routes_mod, "probe", lambda p: probed.append(p) or {})
    r = client.post("/api/encoder/test", json={"path": str(watch_root / "ghost.mkv")})
    assert r.status_code == 400
    assert r.json()["code"] == "invalid_path"
    assert probed == []


def test_jobs_list_is_empty_initially(client):
    assert client.get("/api/encoder/jobs").json() == []


def test_jobs_list_keeps_a_pending_job_buried_under_skipped_rows(client):
    """Regression: a re-evaluate-all writes hundreds of `skipped` rows, newer
    than any job awaiting approval. The list (and the SSE snapshot, which uses
    the same query) was a newest-200 window, so those jobs vanished from the
    GUI while still blocking reprocessing as "an active job already exists"."""
    store = routes_mod.get_store()
    pending = store.create_job("/media3/Movies/Old (2001)/Old (2001).mkv")
    store.set_stage(pending.id, "pending")
    with store._lock:
        store._conn.execute(
            "UPDATE jobs SET created_at = '2026-01-01 00:00:00' WHERE id = ?",
            (pending.id,),
        )
        store._conn.commit()
    for i in range(250):
        job = store.create_job(f"/media3/Movies/Skip {i}.mkv")
        store.set_stage(job.id, "skipped")

    ids = [j["job_id"] for j in client.get("/api/encoder/jobs").json()]

    assert pending.id in ids


def test_directories_hide_trickplay_and_top_level_music(client, monkeypatch, tmp_path):
    base = tmp_path / "media"
    (base / "Movies").mkdir(parents=True)
    (base / ".trickplay").mkdir()
    (base / "Movies" / "Film.trickplay").mkdir()
    (base / "Movies" / "Film.trickplay" / "320p").mkdir()
    (base / "Music").mkdir()
    monkeypatch.setattr(routes_mod.config, "BASE_PATHS", [str(base)])
    monkeypatch.setattr(routes_mod.config, "MUSIC_FOLDER_NAME", "Music")
    paths = {
        entry["path"]
        for entry in client.get("/api/encoder/directories").json()["directories"]
    }
    assert str(base / ".trickplay") not in paths
    assert str(base / "Movies" / "Film.trickplay") not in paths
    assert str(base / "Movies" / "Film.trickplay" / "320p") not in paths
    assert str(base / "Music") not in paths
    assert str(base / "Movies") in paths


def test_directories_hide_custom_music_folder(client, monkeypatch, tmp_path):
    base = tmp_path / "media"
    (base / "Movies").mkdir(parents=True)
    (base / "MySongs").mkdir()
    monkeypatch.setattr(routes_mod.config, "BASE_PATHS", [str(base)])
    monkeypatch.setattr(routes_mod.config, "MUSIC_FOLDER_NAME", "MySongs")
    paths = {
        entry["path"]
        for entry in client.get("/api/encoder/directories").json()["directories"]
    }
    assert str(base / "MySongs") not in paths
    assert str(base / "Movies") in paths


def test_config_rejects_watch_paths_inside_trickplay(client, monkeypatch, tmp_path):
    base = tmp_path / "media"
    (base / ".trickplay" / "sub").mkdir(parents=True)
    (base / "Movies" / "Film.trickplay" / "320p").mkdir(parents=True)
    monkeypatch.setattr(routes_mod.config, "BASE_PATHS", [str(base)])
    resp1 = client.put(
        "/api/encoder/config", json={"watch_paths": [str(base / ".trickplay" / "sub")]}
    )
    assert resp1.status_code == 400
    resp2 = client.put(
        "/api/encoder/config",
        json={"watch_paths": [str(base / "Movies" / "Film.trickplay" / "320p")]},
    )
    assert resp2.status_code == 400


def test_config_rejects_watch_paths_inside_music_folder(client, monkeypatch, tmp_path):
    base = tmp_path / "media"
    (base / "Music" / "Rock").mkdir(parents=True)
    monkeypatch.setattr(routes_mod.config, "BASE_PATHS", [str(base)])
    monkeypatch.setattr(routes_mod.config, "MUSIC_FOLDER_NAME", "Music")
    resp = client.put(
        "/api/encoder/config", json={"watch_paths": [str(base / "Music" / "Rock")]}
    )
    assert resp.status_code == 400


def test_files_hide_excluded_roots_and_descendants(client, monkeypatch, tmp_path):
    base = tmp_path / "media"
    (base / "Movies" / ".hidden").mkdir(parents=True)
    (base / "Movies" / ".hidden" / "secret.mkv").write_bytes(b"")
    (base / ".trickplay" / "cache").mkdir(parents=True)
    (base / ".trickplay" / "cache" / "preview.mkv").write_bytes(b"")
    (base / "Music" / "album").mkdir(parents=True)
    (base / "Music" / "album" / "song.mkv").write_bytes(b"")
    (base / "Movies" / "film.mkv").write_bytes(b"")
    monkeypatch.setattr(routes_mod.config, "BASE_PATHS", [str(base)])
    monkeypatch.setattr(routes_mod.config, "MUSIC_FOLDER_NAME", "Music")

    visible = client.get("/api/encoder/files", params={"directory": str(base)}).json()
    assert [entry["path"] for entry in visible["files"]] == [
        str(base / "Movies" / "film.mkv")
    ]
    for excluded in (base / ".trickplay", base / "Music"):
        response = client.get("/api/encoder/files", params={"directory": str(excluded)})
        assert response.json()["files"] == []


def test_files_reject_direct_descendants_of_excluded_trees(
    client, monkeypatch, tmp_path
):
    base = tmp_path / "media"
    for excluded in (
        base / "Music" / "album",
        base / ".hidden" / "nested",
        base / ".trickplay" / "cache",
    ):
        excluded.mkdir(parents=True)
        (excluded / "secret.mkv").write_bytes(b"")
    monkeypatch.setattr(routes_mod.config, "BASE_PATHS", [str(base)])
    monkeypatch.setattr(routes_mod.config, "MUSIC_FOLDER_NAME", "Music")

    for excluded in (
        base / "Music" / "album",
        base / ".hidden" / "nested",
        base / ".trickplay" / "cache",
    ):
        response = client.get("/api/encoder/files", params={"directory": str(excluded)})
        assert response.json()["files"] == []


def test_files_reject_a_hidden_symlink_alias_to_a_visible_directory(
    client, monkeypatch, tmp_path
):
    base = tmp_path / "media"
    visible = base / "Movies"
    visible.mkdir(parents=True)
    (visible / "film.mkv").write_bytes(b"")
    alias = base / ".hidden-link"
    try:
        alias.symlink_to(visible, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks not supported in this environment")
    monkeypatch.setattr(routes_mod.config, "BASE_PATHS", [str(base)])

    response = client.get("/api/encoder/files", params={"directory": str(alias)})

    assert response.json() == {"files": [], "truncated": False}


def test_deleting_an_unknown_job_is_404(client):
    assert client.delete("/api/encoder/jobs/nope").status_code == 404


def test_approving_an_unknown_job_is_404(client):
    assert client.post("/api/encoder/jobs/nope/approve").status_code == 404


# ---- Carry-over A: reject a non-bool value for a bool field at save time ----


def test_a_non_bool_value_for_a_bool_field_is_rejected(client):
    """`bool("false")` is True in Python: a client sending the string "false"
    for a bool field would silently invert the rule's meaning unless this is
    caught at save time."""
    payload = {
        "rules": [
            {
                "id": "r1",
                "conditions": [{"field": "dolby_vision", "op": "==", "value": "false"}],
                "target": "skip",
            }
        ],
        "fallback": "skip",
    }
    r = client.put("/api/encoder/rules", json=payload)
    assert r.status_code == 400
    assert "dolby_vision" in r.json()["reason"]


def test_a_real_bool_value_for_a_bool_field_is_accepted(client):
    payload = {
        "rules": [
            {
                "id": "r1",
                "conditions": [{"field": "dolby_vision", "op": "==", "value": False}],
                "target": "skip",
            }
        ],
        "fallback": "skip",
    }
    assert client.put("/api/encoder/rules", json=payload).status_code == 200


# ---- Carry-over B: reject `contains` on a bool field at save time ----------


def test_contains_on_a_bool_field_is_rejected(client):
    payload = {
        "rules": [
            {
                "id": "r1",
                "conditions": [
                    {"field": "dolby_vision", "op": "contains", "value": "tr"}
                ],
                "target": "skip",
            }
        ],
        "fallback": "skip",
    }
    r = client.put("/api/encoder/rules", json=payload)
    assert r.status_code == 400
    assert "dolby_vision" in r.json()["reason"]


# ---- Carry-over C: approve must not reattach to a terminal remote job -----


def test_approving_a_swap_interrupted_job_is_refused(client):
    """A `blocked` job with error_code `swap_interrupted` carries a
    remote_job_id pointing at an already-completed remote encode. Approving
    it must not dispatch the queue's normal reattach path against that
    terminal job -- it could re-run `_publish_result` on a source that may
    already be the encoded file."""
    store = routes_mod.get_store()
    job = store.create_job("/media3/Movies/x.mkv")
    store.set_remote_job(job.id, "remote-123")
    store.set_stage(
        job.id, "blocked", error="restart mid-swap", error_code="swap_interrupted"
    )

    r = client.post(f"/api/encoder/jobs/{job.id}/approve")
    assert r.status_code == 409
    assert r.json()["code"] == "swap_interrupted"

    # The job must not have been silently requeued.
    assert store.get_job(job.id).stage == "blocked"


def test_approving_an_encoder_unavailable_job_still_works(client):
    """A `blocked` job with no remote_job_id (submit itself failed) is safe
    to approve normally."""
    store = routes_mod.get_store()
    job = store.create_job("/media3/Movies/y.mkv")
    store.set_stage(job.id, "blocked", error="no gpu", error_code="encoder_unavailable")

    r = client.post(f"/api/encoder/jobs/{job.id}/approve")
    assert r.status_code == 200
    assert store.get_job(job.id).stage == "queued"


def test_approve_resets_attempts(client):
    """A human approving a job gives it a fresh budget of encoder losses."""
    store = routes_mod.get_store()
    job = store.create_job("/media3/Movies/z.mkv")
    store.increment_attempts(job.id)
    store.increment_attempts(job.id)
    store.set_stage(job.id, "blocked", error="no gpu", error_code="encoder_unavailable")

    r = client.post(f"/api/encoder/jobs/{job.id}/approve")
    assert r.status_code == 200
    assert store.get_job(job.id).attempts == 1


def test_approve_on_encoding_job_keeps_attempts(client):
    """A stale approve must not reset the loss counter of a job in flight."""
    store = routes_mod.get_store()
    job = store.create_job("/media3/Movies/w.mkv")
    store.increment_attempts(job.id)
    store.set_stage(job.id, "encoding")

    r = client.post(f"/api/encoder/jobs/{job.id}/approve")
    assert r.status_code == 409
    assert store.get_job(job.id).attempts == 2


# ---- Review item 1: FastAPI-native validation errors must use the flat ----
# ---- {code, reason} envelope too, not just the ones routed through -------
# ---- _error(). ------------------------------------------------------------


def test_a_malformed_body_missing_a_required_field_gets_the_flat_envelope(client):
    """A body that fails Pydantic validation (e.g. missing `document`) never
    reaches an endpoint function, so it never goes through `_error()` --
    without `register_error_handlers`, FastAPI's default handler would
    return `{"detail": [...]}` instead, a different shape than every other
    error path in this module."""
    r = client.post("/api/encoder/presets", json={})
    assert r.status_code == 422
    body = r.json()
    assert body["code"] == "invalid_request"
    assert "document" in body["reason"]
    assert "detail" not in body


def test_the_flat_envelope_does_not_leak_into_other_routes():
    """The handler is necessarily registered app-wide (FastAPI cannot attach
    an exception handler to a bare APIRouter), so it must check the request
    path itself and leave every other route's validation-error shape alone
    -- otherwise turning this on for the encoder would silently change the
    downloader's (or any other feature's) error responses too."""
    app = FastAPI()
    routes_mod.register_error_handlers(app)

    class _Body(BaseModel):
        required_field: str

    @app.post("/api/other/thing")
    def _other(body: _Body) -> dict:
        return {"ok": True}

    with TestClient(app) as c:
        r = c.post("/api/other/thing", json={})
        assert r.status_code == 422
        body = r.json()
        # FastAPI's untouched default shape: a "detail" list, no "code".
        assert "detail" in body
        assert "code" not in body


def test_the_flat_envelope_check_is_segment_bounded():
    """A bare `str.startswith(router.prefix)` would also match
    "/api/encoderXYZ" -- a route that doesn't exist today, but a future one
    starting with the same characters must not have its errors silently
    reshaped just because it happens to share a prefix with no path
    separator between them."""
    app = FastAPI()
    routes_mod.register_error_handlers(app)

    class _Body(BaseModel):
        required_field: str

    @app.post("/api/encoderXYZ/thing")
    def _lookalike(body: _Body) -> dict:
        return {"ok": True}

    with TestClient(app) as c:
        r = c.post("/api/encoderXYZ/thing", json={})
        assert r.status_code == 422
        body = r.json()
        assert "detail" in body
        assert "code" not in body


# ---- Review round 2, item 2: a contained startup failure must not leave --
# ---- get_store()/get_queue() handing back a dead singleton silently -----


def test_mark_startup_failed_makes_store_and_queue_fail_loud(client):
    """`main.py`'s lifespan calls this after a contained startup failure.
    Without it, `get_queue()` would keep lazily rebuilding a fresh
    `EncodeQueue` that nobody ever calls `.start()` on again -- `approve`
    would report "queued" for a job that will silently never be dispatched.
    Failing loud here is what makes that impossible."""
    routes_mod.get_store()  # populate the singletons first, non-vacuously
    routes_mod.get_queue()
    assert routes_mod._store is not None
    assert routes_mod._queue is not None

    routes_mod.mark_startup_failed()

    assert routes_mod._store is None
    assert routes_mod._queue is None
    with pytest.raises(RuntimeError):
        routes_mod.get_store()
    with pytest.raises(RuntimeError):
        routes_mod.get_queue()


def test_a_contained_startup_failure_surfaces_at_the_route_not_a_fake_200(client):
    """The caller-observable version of the above: hitting an encoder route
    after a startup failure must not come back as a quiet success."""
    routes_mod.mark_startup_failed()

    response = client.get("/api/encoder/jobs")
    assert response.status_code == 503
    assert response.json()["code"] == "encoder_configuration_unavailable"


# ---- Important 10: /events was the one unguarded accessor -----------------


def test_events_endpoint_fails_loud_after_a_contained_startup_failure(client):
    """`get_events()` had no `_startup_failed` check, and `get_store()` was
    called *inside* the StreamingResponse generator -- after the 200 status
    and SSE headers were already committed. A client hitting /events after a
    contained startup failure got a successful-looking stream that died
    mid-body instead of a normal error status."""
    routes_mod.mark_startup_failed()

    response = client.get("/api/encoder/events")
    assert response.status_code == 503
    assert response.json()["code"] == "encoder_configuration_unavailable"


def test_events_endpoint_resolves_the_store_before_the_streaming_response(
    client, monkeypatch
):
    """get_store() must be called before StreamingResponse is constructed --
    otherwise a failure surfaces after 200 + SSE headers are already sent.

    Calls the route coroutine directly rather than through TestClient: the
    event stream is deliberately endless, and TestClient runs the whole ASGI
    call to completion before returning, so `client.get(...)` here would
    block forever (see test_downloader_routes.py's `_first_sse_chunk`).
    """
    import asyncio

    calls = []
    original_get_store = routes_mod.get_store

    def _spy():
        calls.append(1)
        return original_get_store()

    monkeypatch.setattr(routes_mod, "get_store", _spy)

    async def _drive():
        response = await routes_mod.events()
        # get_store() must already have run by the time the coroutine
        # returns the response -- before any body iteration -- which is
        # exactly what distinguishes "resolved before the StreamingResponse"
        # from "resolved on first read inside the generator".
        assert calls, "get_store() must be called before the response is built"
        await response.body_iterator.aclose()

    asyncio.run(_drive())


def test_test_endpoint_accepts_a_file_under_a_base_path_outside_the_watch_roots(
    client, monkeypatch, tmp_path
):
    """/test only reads, and its question -- "which rule would win for this
    file" -- is exactly what you ask about a folder you are *considering*
    watching. Scoping it to the watch paths made that unanswerable, and made
    an install with no watch paths reject every path, which reads as a broken
    endpoint rather than an unconfigured one. BASE_PATHS is already this
    application's boundary for paths a user may point at.
    """
    media = tmp_path / "media"
    watched = media / "Movies"
    unwatched = media / "Home Videos"
    watched.mkdir(parents=True)
    unwatched.mkdir(parents=True)
    candidate = unwatched / "clip.mkv"
    candidate.write_bytes(b"data")

    monkeypatch.setattr(routes_mod.config, "BASE_PATHS", [str(media)])
    monkeypatch.setattr(routes_mod.config, "ENCODER_WATCH_PATHS", [str(watched)])
    monkeypatch.setattr(routes_mod, "probe", lambda p: {"size": 4, "height": 1080})

    r = client.post("/api/encoder/test", json={"path": str(candidate)})
    assert r.status_code == 200, r.json()
    assert r.json()["target"] == "skip"  # no rules configured


def test_test_endpoint_still_refuses_a_path_outside_every_root(
    client, monkeypatch, tmp_path
):
    """Widening to BASE_PATHS must not become "anything on the filesystem"."""
    media = tmp_path / "media"
    media.mkdir()
    outside = tmp_path / "elsewhere.mkv"
    outside.write_bytes(b"data")

    probed = []
    monkeypatch.setattr(routes_mod.config, "BASE_PATHS", [str(media)])
    monkeypatch.setattr(routes_mod.config, "ENCODER_WATCH_PATHS", [])
    monkeypatch.setattr(routes_mod, "probe", lambda p: probed.append(p) or {})

    r = client.post("/api/encoder/test", json={"path": str(outside)})
    assert r.status_code == 400
    assert r.json()["code"] == "invalid_path"
    assert probed == []


def test_health_fails_loud_after_a_contained_startup_failure(client):
    """/health is the first screen an operator checks. Probing only the remote
    encoder let it report "ok" while the local store and queue were dead --
    green during exactly the failure it exists to reveal."""
    routes_mod.mark_startup_failed()
    response = client.get("/api/encoder/health")
    assert response.status_code == 503
    assert response.json()["code"] == "encoder_configuration_unavailable"


def test_probe_failures_do_not_leak_ffprobe_output_to_the_caller(
    client, monkeypatch, tmp_path
):
    """ffprobe's stderr quotes the path and distinguishes "no such file" from
    "permission denied", which turns this endpoint into a filesystem oracle --
    and auth is off unless credentials are configured. The detail belongs in
    the server log, not the response."""
    from app.encoder.probe import ProbeError

    watch_root = tmp_path / "Movies"
    watch_root.mkdir()
    candidate = watch_root / "x.mkv"
    candidate.write_bytes(b"")
    monkeypatch.setattr(routes_mod.config, "ENCODER_WATCH_PATHS", [str(watch_root)])
    routes_mod.register_runtime(FakeRuntime([str(watch_root)]))

    secret = "/etc/shadow: Permission denied"
    monkeypatch.setattr(
        routes_mod,
        "probe",
        lambda _p: (_ for _ in ()).throw(ProbeError(secret)),
    )

    r = client.post("/api/encoder/test", json={"path": str(candidate)})
    assert r.status_code == 400
    assert r.json()["code"] == "probe_failed"
    assert "shadow" not in r.text
    assert "Permission denied" not in r.text


def test_reprocess_immediately_returns_the_planned_job(client, monkeypatch, tmp_path):
    from app.encoder import queue as queue_mod

    watch_root = tmp_path / "Movies"
    watch_root.mkdir()
    candidate = watch_root / "x.mkv"
    candidate.write_bytes(b"data")
    monkeypatch.setattr(routes_mod.config, "ENCODER_WATCH_PATHS", [str(watch_root)])
    routes_mod.register_runtime(FakeRuntime([str(watch_root)]))
    monkeypatch.setattr(queue_mod, "probe", lambda _path: {})

    store = routes_mod.get_store()
    st = candidate.stat()
    store.mark_seen(str(candidate), st.st_size, st.st_mtime_ns)
    assert str(candidate) in store.seen_fingerprints()

    r = client.post("/api/encoder/reprocess", json={"path": str(candidate)})
    assert r.status_code == 200
    assert r.json() == {
        "job_id": routes_mod.get_store().newest_job_for_source(str(candidate)).id,
        "path": str(candidate),
        "stage": "skipped",
        "created": True,
    }


def test_reprocess_rejects_a_lexically_hidden_alias(client, monkeypatch, tmp_path):
    base = tmp_path / "media"
    visible = base / "Movies"
    visible.mkdir(parents=True)
    (visible / "x.mkv").write_bytes(b"data")
    alias = base / ".hidden-link"
    try:
        alias.symlink_to(visible, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks not supported in this environment")
    monkeypatch.setattr(routes_mod.config, "BASE_PATHS", [str(base)])
    routes_mod.register_runtime(FakeRuntime([str(visible)]))

    response = client.post(
        "/api/encoder/reprocess", json={"path": str(alias / "x.mkv")}
    )

    assert response.status_code == 400
    assert response.json()["code"] == "invalid_path"


def test_job_reprocess_returns_an_existing_active_job(client, monkeypatch, tmp_path):
    """A retry must not create a second active row for the same source."""
    watch_root = tmp_path / "Movies"
    watch_root.mkdir()
    candidate = watch_root / "x.mkv"
    candidate.write_bytes(b"data")
    monkeypatch.setattr(routes_mod.config, "ENCODER_WATCH_PATHS", [str(watch_root)])
    routes_mod.register_runtime(FakeRuntime([str(watch_root)]))

    store = routes_mod.get_store()
    failed_job = store.create_job(str(candidate))
    store.set_stage(failed_job.id, "failed", error="encoder rejected it")
    active_job = store.create_job(str(candidate))

    response = client.post(f"/api/encoder/jobs/{failed_job.id}/reprocess")

    assert response.status_code == 200
    assert response.json() == {
        "job_id": active_job.id,
        "path": str(candidate),
        "stage": "settling",
        "created": False,
    }
    assert len(store.list_jobs()) == 2


def test_failed_job_reprocess_creates_new_history_row(client, monkeypatch, tmp_path):
    """Re-evaluation must preserve the failed row as terminal history."""
    from app.encoder import queue as queue_mod

    watch_root = tmp_path / "Movies"
    watch_root.mkdir()
    candidate = watch_root / "x.mkv"
    candidate.write_bytes(b"data")
    monkeypatch.setattr(routes_mod.config, "ENCODER_WATCH_PATHS", [str(watch_root)])
    routes_mod.register_runtime(FakeRuntime([str(watch_root)]))
    monkeypatch.setattr(queue_mod, "probe", lambda _path: {})

    store = routes_mod.get_store()
    failed_job = store.create_job(str(candidate))
    store.set_stage(failed_job.id, "failed", error="encoder rejected it")

    response = client.post(f"/api/encoder/jobs/{failed_job.id}/reprocess")

    assert response.status_code == 200
    assert response.json()["created"] is True
    assert response.json()["job_id"] != failed_job.id
    assert response.json()["path"] == str(candidate)
    assert response.json()["stage"] == "skipped"
    assert len(store.list_jobs()) == 2
    assert store.get_job(failed_job.id).stage == "failed"


def test_blocked_job_reprocess_creates_new_history_row(client, monkeypatch, tmp_path):
    from app.encoder import queue as queue_mod

    watch_root = tmp_path / "Movies"
    watch_root.mkdir()
    candidate = watch_root / "x.mkv"
    candidate.write_bytes(b"data")
    monkeypatch.setattr(routes_mod.config, "BASE_PATHS", [str(tmp_path)])
    routes_mod.register_runtime(FakeRuntime([str(watch_root)]))
    monkeypatch.setattr(queue_mod, "probe", lambda _path: {})
    store = routes_mod.get_store()
    blocked = store.create_job(str(candidate))
    store.set_stage(
        blocked.id, "blocked", error="encoder unavailable", error_code="offline"
    )

    response = client.post(f"/api/encoder/jobs/{blocked.id}/reprocess")

    assert response.status_code == 200
    assert response.json()["created"] is True
    assert response.json()["job_id"] != blocked.id
    assert store.get_job(blocked.id).stage == "cancelled"
    assert len(store.list_jobs()) == 2


def test_swap_interrupted_blocked_job_cannot_be_reprocessed(
    client, monkeypatch, tmp_path
):
    watch_root = tmp_path / "Movies"
    watch_root.mkdir()
    candidate = watch_root / "x.mkv"
    candidate.write_bytes(b"data")
    monkeypatch.setattr(routes_mod.config, "BASE_PATHS", [str(tmp_path)])
    routes_mod.register_runtime(FakeRuntime([str(watch_root)]))
    store = routes_mod.get_store()
    blocked = store.create_job(str(candidate))
    store.set_stage(
        blocked.id, "blocked", error="unknown publish", error_code="swap_interrupted"
    )

    response = client.post(f"/api/encoder/jobs/{blocked.id}/reprocess")

    assert response.status_code == 409
    assert response.json()["code"] == "swap_interrupted"


def test_blocked_job_with_remote_work_cannot_be_reprocessed(
    client, monkeypatch, tmp_path
):
    watch_root = tmp_path / "Movies"
    watch_root.mkdir()
    candidate = watch_root / "x.mkv"
    candidate.write_bytes(b"data")
    monkeypatch.setattr(routes_mod.config, "BASE_PATHS", [str(tmp_path)])
    routes_mod.register_runtime(FakeRuntime([str(watch_root)]))
    store = routes_mod.get_store()
    blocked = store.create_job(str(candidate))
    store.set_remote_job(blocked.id, "remote-live")
    store.set_stage(
        blocked.id,
        "blocked",
        error="encoder unreachable",
        error_code="encoder_unreachable",
    )

    response = client.post(f"/api/encoder/jobs/{blocked.id}/reprocess")

    assert response.status_code == 409
    assert response.json()["code"] == "remote_job_unresolved"
    assert store.get_job(blocked.id).stage == "blocked"
    assert len(store.list_jobs()) == 1


def test_approve_does_not_resurrect_a_job_transitioned_for_recovery(
    client, monkeypatch
):
    store = routes_mod.get_store()
    job = store.create_job("/media3/Movies/x.mkv")
    store.set_stage(job.id, "blocked", error="offline", error_code="offline")
    encoder_queue = routes_mod.get_queue()
    original = encoder_queue.enqueue_if_stage

    def recover_before_claim(job_id, allowed_stages, **kwargs):
        assert store.cancel_blocked_for_reprocess(job_id)
        return original(job_id, allowed_stages, **kwargs)

    monkeypatch.setattr(encoder_queue, "enqueue_if_stage", recover_before_claim)

    response = client.post(f"/api/encoder/jobs/{job.id}/approve")

    assert response.status_code == 409
    assert response.json()["code"] == "not_awaiting_approval"
    assert store.get_job(job.id).stage == "cancelled"


def test_approve_rejects_and_reprocesses_when_file_modified_on_disk(
    client, monkeypatch, tmp_path
):
    watch_root = tmp_path / "Movies"
    watch_root.mkdir()
    target = watch_root / "x.mkv"
    target.write_bytes(b"initial data")
    st1 = target.stat()
    monkeypatch.setattr(routes_mod.config, "BASE_PATHS", [str(watch_root)])
    monkeypatch.setattr(routes_mod.config, "ENCODER_WATCH_PATHS", [str(watch_root)])

    store = routes_mod.get_store()
    job = store.create_job(str(target), st1.st_size, st1.st_mtime_ns)
    store.set_stage(job.id, "pending")

    # File on disk is modified externally
    target.write_bytes(b"re-encoded smaller file")

    response = client.post(f"/api/encoder/jobs/{job.id}/approve")

    assert response.status_code == 409
    assert response.json()["code"] == "file_modified"
    assert store.get_job(job.id).stage == "cancelled"
    assert store.get_job(job.id).error_code == "file_modified"


def test_job_reprocess_rejects_unknown_and_swapping_jobs(client, monkeypatch, tmp_path):
    """A missing row or a live swap cannot be safely re-evaluated."""
    watch_root = tmp_path / "Movies"
    watch_root.mkdir()
    candidate = watch_root / "x.mkv"
    candidate.write_bytes(b"data")
    monkeypatch.setattr(routes_mod.config, "ENCODER_WATCH_PATHS", [str(watch_root)])
    routes_mod.register_runtime(FakeRuntime([str(watch_root)]))

    missing = client.post("/api/encoder/jobs/nope/reprocess")
    assert missing.status_code == 404
    assert missing.json()["code"] == "job_not_found"

    store = routes_mod.get_store()
    swapping = store.create_job(str(candidate))
    store.set_stage(swapping.id, "swapping")

    response = client.post(f"/api/encoder/jobs/{swapping.id}/reprocess")
    assert response.status_code == 409
    assert response.json()["code"] == "job_swapping"


def test_job_reprocess_refuses_a_source_outside_every_root(
    client, monkeypatch, tmp_path
):
    outside = tmp_path / "elsewhere.mkv"
    outside.write_bytes(b"data")
    monkeypatch.setattr(routes_mod.config, "BASE_PATHS", [])
    monkeypatch.setattr(routes_mod.config, "ENCODER_WATCH_PATHS", [])
    routes_mod.register_runtime(FakeRuntime([]))

    store = routes_mod.get_store()
    failed_job = store.create_job(str(outside))
    store.set_stage(failed_job.id, "failed", error="encoder rejected it")

    response = client.post(f"/api/encoder/jobs/{failed_job.id}/reprocess")

    assert response.status_code == 400
    assert response.json()["code"] == "invalid_path"


def test_reprocess_refuses_a_path_outside_every_root(client, monkeypatch, tmp_path):
    outside = tmp_path / "elsewhere.mkv"
    outside.write_bytes(b"data")
    monkeypatch.setattr(routes_mod.config, "BASE_PATHS", [])
    monkeypatch.setattr(routes_mod.config, "ENCODER_WATCH_PATHS", [])

    r = client.post("/api/encoder/reprocess", json={"path": str(outside)})
    assert r.status_code == 400
    assert r.json()["code"] == "invalid_path"


def test_reprocess_all_starts_the_runtime_scan(client):
    response = client.post("/api/encoder/reprocess-all")

    assert response.status_code == 200
    assert response.json() == {"run_id": "bulk-run", "status": "started"}


def test_stop_reprocess_all_signals_the_runtime(client):
    response = client.delete("/api/encoder/reprocess-all")

    assert response.status_code == 200
    assert response.json() == {"status": "stopping"}


def test_reprocess_status_returns_the_runtime_snapshot(client):
    runtime = FakeRuntime(["/media3/Movies"])
    runtime.reprocess_status = lambda: {
        "active": False,
        "event": {
            "type": "reprocess",
            "run_id": "bulk-run",
            "status": "completed",
            "scanned": 2,
            "created": 1,
            "skipped": 1,
            "failed": 0,
            "path": None,
            "error": None,
        },
    }
    routes_mod.register_runtime(runtime)

    response = client.get("/api/encoder/reprocess-all/status")

    assert response.status_code == 200
    assert response.json()["event"]["status"] == "completed"


def test_reprocess_all_without_a_registered_runtime_uses_the_flat_error_envelope():
    """Runtime lookup is part of route startup and must not escape as a 500 traceback."""
    routes_mod.reset_state_for_tests()
    app = FastAPI()
    app.include_router(routes_mod.router)
    routes_mod.register_error_handlers(app)

    with TestClient(app) as client:
        response = client.post("/api/encoder/reprocess-all")

    assert response.status_code == 500
    assert response.json() == {
        "code": "reprocess_start_failed",
        "reason": "Encoder runtime is unavailable; check the server logs for the cause",
    }


def test_reprocess_all_preserves_the_startup_configuration_error_envelope():
    """The generic start failure must not swallow the established 503 contract."""
    routes_mod.reset_state_for_tests()
    routes_mod.mark_startup_failed("watch path is unavailable")
    app = FastAPI()
    app.include_router(routes_mod.router)
    routes_mod.register_error_handlers(app)

    with TestClient(app) as client:
        response = client.post("/api/encoder/reprocess-all")

    assert response.status_code == 503
    assert response.json() == {
        "code": "encoder_configuration_unavailable",
        "reason": "Encoder configuration is unavailable: watch path is unavailable",
    }


def test_put_config_preserves_the_startup_configuration_error_envelope():
    """PUT /config must return 503 when startup failed instead of being masked as a 500."""
    routes_mod.reset_state_for_tests()
    routes_mod.mark_startup_failed("persisted watch paths are corrupted")
    app = FastAPI()
    app.include_router(routes_mod.router)
    routes_mod.register_error_handlers(app)

    with TestClient(app) as client:
        response = client.put("/api/encoder/config", json={"watch_paths": []})

    assert response.status_code == 503
    assert response.json() == {
        "code": "encoder_configuration_unavailable",
        "reason": "Encoder configuration is unavailable: persisted watch paths are corrupted",
    }


def test_delete_terminal_jobs_succeeds_without_spurious_cancel(client, tmp_path):
    """Deleting jobs in terminal stages (done, failed, skipped, cancelled) must return 204,
    delete the row, and publish only a 'deleted' event (not 'cancelled')."""
    store = routes_mod.get_store()
    events = routes_mod.get_events()
    sub = events.subscribe()

    for terminal_stage in ("done", "failed", "skipped", "cancelled"):
        job = store.create_job(str(tmp_path / f"{terminal_stage}.mkv"))
        store.set_stage(job.id, terminal_stage)

        response = client.delete(f"/api/encoder/jobs/{job.id}")
        assert response.status_code == 204
        assert store.get_job(job.id) is None

        # Check published event
        event = sub.get_nowait()
        assert event == {"type": "deleted", "job_id": job.id}



# ---- Job log endpoint ----


def _attach_job_logs(tmp_path):
    from app.encoder.joblogs import JobLogs

    store = routes_mod.get_store()
    store.logs = JobLogs(str(tmp_path / "logs"))
    return store


def test_job_log_returns_text(client, tmp_path):
    store = _attach_job_logs(tmp_path)
    job = store.create_job(str(tmp_path / "movie.mkv"))
    store.logs.append_attempt(job.id, 1, "done", "encoding finished ok")

    response = client.get(f"/api/encoder/jobs/{job.id}/log")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    assert "=== Attempt 1 (done) ===" in response.text
    assert "encoding finished ok" in response.text


def test_job_log_404_when_missing(client, tmp_path):
    store = _attach_job_logs(tmp_path)

    unknown = client.get("/api/encoder/jobs/nope/log")
    assert unknown.status_code == 404
    assert unknown.json()["code"] == "job_not_found"
    assert unknown.json()["reason"] == "No job 'nope'"

    job = store.create_job(str(tmp_path / "no-log.mkv"))
    missing = client.get(f"/api/encoder/jobs/{job.id}/log")
    assert missing.status_code == 404
    assert missing.json()["code"] == "log_not_found"
    assert missing.json()["reason"] == f"No log for job {job.id!r}"


def test_job_payload_has_log_flag(client, tmp_path):
    store = _attach_job_logs(tmp_path)
    job = store.create_job(str(tmp_path / "flagged.mkv"))
    store.set_stage(job.id, "done")

    def has_log():
        rows = client.get("/api/encoder/jobs").json()
        return next(j["has_log"] for j in rows if j["job_id"] == job.id)

    assert has_log() is False
    store.logs.append_attempt(job.id, 1, "done", "log body")
    assert has_log() is True
