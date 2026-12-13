import json
import subprocess
from types import SimpleNamespace

from app.cutter import probe
from app.cutter.probe import needs_hls, probe_file


def test_needs_hls_false_for_mkv_h264_aac():
    info = {"video_codec": "h264", "audio_streams": [{"codec": "aac"}], "is_hdr": False}
    assert needs_hls(info) is False


def test_needs_hls_true_for_hevc_ac3():
    info = {
        "video_codec": "hevc",
        "audio_streams": [{"codec": "aac"}, {"codec": "ac3"}],
        "is_hdr": False,
    }
    assert needs_hls(info) is True


def test_needs_hls_true_for_unsupported_video():
    info = {
        "video_codec": "mpeg2video",
        "audio_streams": [{"codec": "aac"}],
        "is_hdr": False,
    }
    assert needs_hls(info) is True


def test_needs_hls_true_for_hdr():
    info = {"video_codec": "h264", "audio_streams": [{"codec": "aac"}], "is_hdr": True}
    assert needs_hls(info) is True


def test_needs_hls_audio_only_flac():
    assert "flac" in probe._PASSTHROUGH_CODECS
    info = {"video_codec": None, "audio_streams": [{"codec": "flac"}], "is_hdr": False}
    assert needs_hls(info) is False


def _fake_run(payload):
    def run(*_args, **_kwargs):
        return SimpleNamespace(returncode=0, stdout=json.dumps(payload), stderr="")

    return run


def test_probe_file_reports_hdr(monkeypatch):
    payload = {
        "format": {"duration": "10", "start_time": "1.5", "format_name": "matroska"},
        "streams": [
            {
                "index": 0,
                "codec_type": "video",
                "codec_name": "hevc",
                "width": 3840,
                "height": 2160,
                "color_transfer": "smpte2084",
                "color_primaries": "bt2020",
            }
        ],
    }
    monkeypatch.setattr(subprocess, "run", _fake_run(payload))
    info = probe_file("x.mkv")
    assert info["is_hdr"] is True
    assert info["color_transfer"] == "smpte2084"
    assert info["color_primaries"] == "bt2020"
    assert info["start_time"] == 1.5


def test_probe_file_defaults_without_colour_keys(monkeypatch):
    payload = {
        "format": {"duration": "10"},
        "streams": [{"index": 0, "codec_type": "video", "codec_name": "h264"}],
    }
    monkeypatch.setattr(subprocess, "run", _fake_run(payload))
    info = probe_file("x.mp4")
    assert info["color_transfer"] == ""
    assert info["color_primaries"] == ""
    assert info["is_hdr"] is False
    assert info["start_time"] == 0.0


def test_probe_route_returns_needs_hls(client, tmp_path, monkeypatch):
    import app.cutter.routes as routes

    media = tmp_path / "clip.mkv"
    media.write_bytes(b"demo")
    monkeypatch.setattr(
        "app.core.config.ENABLED_FEATURES_SET", {"episodes", "music", "cutter"}
    )
    monkeypatch.setattr(
        routes, "resolve_cutter_path", lambda *_a, **_k: str(media)
    )
    monkeypatch.setattr(
        routes,
        "probe_file",
        lambda _p: {
            "audio_codec": "ac3",
            "video_codec": "hevc",
            "audio_streams": [{"codec": "ac3"}],
            "is_hdr": False,
        },
    )
    resp = client.get("/cutter/probe", params={"path": "clip.mkv", "source": "server"})
    assert resp.status_code == 200
    assert resp.json()["needs_hls"] is True
