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


# --- HLS playlist generation -------------------------------------------------

import re

from app.cutter.hls import (
    build_master_playlist,
    build_media_playlist,
    list_renditions,
    segment_count,
)


def _streams():
    return [
        {"index": 1, "codec": "ac3", "language": "ger", "title": "Deutsch 5.1"},
        {"index": 2, "codec": "aac", "language": "eng", "title": ""},
    ]


def test_segment_count():
    assert segment_count(0.0) == 0
    assert segment_count(3.2) == 1
    assert segment_count(8.0) == 2
    assert segment_count(8.01) == 3


def test_media_playlist_vod():
    text = build_media_playlist(10.5, "video")
    assert "#EXT-X-PLAYLIST-TYPE:VOD" in text
    assert "#EXT-X-TARGETDURATION:4" in text
    assert '#EXT-X-MAP:URI="video/init.mp4"' in text
    assert "#EXT-X-ENDLIST" in text
    assert re.findall(r"#EXTINF:([\d.]+),", text) == ["4.000", "4.000", "2.500"]
    uris = [line for line in text.splitlines() if line.endswith(".m4s")]
    assert uris == ["video/0.m4s", "video/1.m4s", "video/2.m4s"]


def test_media_playlist_exact_multiple():
    text = build_media_playlist(8.0, "video")
    assert re.findall(r"#EXTINF:([\d.]+),", text) == ["4.000", "4.000"]
    assert text.count(".m4s") == 2


def test_media_playlist_short_file():
    text = build_media_playlist(1.2, "audio1")
    assert re.findall(r"#EXTINF:([\d.]+),", text) == ["1.200"]
    assert "audio1/0.m4s" in text


def test_master_playlist_audio_renditions():
    info = {"video_codec": "h264", "audio_streams": _streams()}
    text = build_master_playlist(info)
    media = [l for l in text.splitlines() if l.startswith("#EXT-X-MEDIA:")]
    assert len(media) == 2
    assert all('TYPE=AUDIO,GROUP-ID="aud"' in l for l in media)
    assert "DEFAULT=YES,AUTOSELECT=YES" in media[0]
    assert "DEFAULT=NO,AUTOSELECT=YES" in media[1]
    assert 'LANGUAGE="ger"' in media[0] and 'NAME="Deutsch 5.1"' in media[0]
    assert 'LANGUAGE="eng"' in media[1] and 'NAME="Track 2 (eng)"' in media[1]
    assert 'URI="audio1.m3u8"' in media[0]
    assert 'URI="audio2.m3u8"' in media[1]
    inf = [l for l in text.splitlines() if l.startswith("#EXT-X-STREAM-INF:")]
    assert len(inf) == 1
    assert 'AUDIO="aud"' in inf[0]
    assert "avc1" in inf[0] and "mp4a.40.2" in inf[0]
    assert "BANDWIDTH=" in inf[0]
    assert "video.m3u8" in text


def test_master_playlist_name_fallback_without_language():
    info = {
        "video_codec": "h264",
        "audio_streams": [{"index": 3, "language": "", "title": ""}],
    }
    assert 'NAME="Track 1"' in build_master_playlist(info)


def test_master_playlist_audio_only():
    info = {"video_codec": None, "audio_streams": _streams()}
    text = build_master_playlist(info)
    assert "video" not in text
    media = [l for l in text.splitlines() if l.startswith("#EXT-X-MEDIA:")]
    assert len(media) == 2
    assert "DEFAULT=YES" in media[0] and "DEFAULT=NO" in media[1]
    inf = [l for l in text.splitlines() if l.startswith("#EXT-X-STREAM-INF:")]
    assert len(inf) == 1
    assert 'CODECS="mp4a.40.2"' in inf[0] and 'AUDIO="aud"' in inf[0]
    assert text.splitlines()[text.splitlines().index(inf[0]) + 1] == "audio1.m3u8"


def test_media_playlist_float_noise_has_no_empty_segment():
    for duration in (8.0004, 12.000000000000002):
        text = build_media_playlist(duration, "video")
        extinf = re.findall(r"#EXTINF:([\d.]+),", text)
        assert "0.000" not in extinf
        assert extinf[-1] == "4.000"
    assert segment_count(8.0004) == 2


def test_media_playlist_tiny_real_tail():
    text = build_media_playlist(8.01, "video")
    assert re.findall(r"#EXTINF:([\d.]+),", text) == ["4.000", "4.000", "0.010"]


def test_segment_count_non_finite():
    assert segment_count(float("nan")) == 0
    assert segment_count(float("inf")) == 0
    assert segment_count(-1.0) == 0


def test_master_playlist_no_audio():
    info = {"video_codec": "h264", "audio_streams": []}
    text = build_master_playlist(info)
    assert "#EXT-X-MEDIA" not in text
    assert "AUDIO=" not in text
    assert "video.m3u8" in text


def test_list_renditions():
    info = {"video_codec": "h264", "audio_streams": _streams()}
    assert list_renditions(info) == ["video", "audio1", "audio2"]
    assert list_renditions({"video_codec": None, "audio_streams": _streams()}) == [
        "audio1",
        "audio2",
    ]
