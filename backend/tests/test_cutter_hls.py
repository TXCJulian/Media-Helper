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


def test_needs_hls_true_for_nonzero_start_time():
    # Direct playback uses the raw timestamps; the cut, HLS, waveform and
    # thumbnails count from the file start (I2).
    info = {
        "video_codec": "h264",
        "audio_streams": [{"codec": "aac"}],
        "is_hdr": False,
        "start_time": 1.4,
    }
    assert needs_hls(info) is True


def test_needs_hls_ignores_tiny_start_time():
    info = {
        "video_codec": "h264",
        "audio_streams": [{"codec": "aac"}],
        "is_hdr": False,
        "start_time": 0.023,
    }
    assert needs_hls(info) is False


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
    assert info["video_pix_fmt"] == ""


def test_probe_file_reports_video_pix_fmt(monkeypatch):
    payload = {
        "format": {"duration": "10"},
        "streams": [
            {
                "index": 0,
                "codec_type": "video",
                "codec_name": "av1",
                "pix_fmt": "yuv420p10le",
            }
        ],
    }
    monkeypatch.setattr(subprocess, "run", _fake_run(payload))
    assert probe_file("x.mkv")["video_pix_fmt"] == "yuv420p10le"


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
    assert segment_count(8.1) == 3


def test_segment_count_drops_tail_shorter_than_a_frame():
    # A tail under 0.1 s may hold no frame of some stream at all, which leaves
    # an empty last segment (I3); it is left out of the playlist instead.
    assert segment_count(8.05) == 2
    assert segment_count(8.099) == 2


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


def test_media_playlist_short_real_tail():
    text = build_media_playlist(8.1, "video")
    assert re.findall(r"#EXTINF:([\d.]+),", text) == ["4.000", "4.000", "0.100"]


def test_playlist_end():
    from app.cutter.hls import playlist_end

    assert playlist_end(10.5) == 10.5
    assert playlist_end(8.05) == 8.0
    assert playlist_end(0.0) == 0.0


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


# --- Content length (I2) -----------------------------------------------------

def content_duration(filepath, info):
    from app.cutter.probe import content_duration as measure

    return measure(filepath, info)


def _packets_run(stdout, calls=None, returncode=0):
    def run(cmd, *_args, **_kwargs):
        if calls is not None:
            calls.append(cmd)
        return SimpleNamespace(returncode=returncode, stdout=stdout, stderr="")

    return run


def test_content_duration_without_offset_needs_no_probe(monkeypatch):
    calls = []
    monkeypatch.setattr(subprocess, "run", _packets_run("", calls))
    info = {"duration": 60.0, "start_time": 0.0, "container": "matroska,webm"}
    assert content_duration("x.mkv", info) == 60.0
    assert calls == []


def test_content_duration_mp4_offset_uses_format_duration(monkeypatch):
    # mov/mp4 and mpegts already report the content length.
    calls = []
    monkeypatch.setattr(subprocess, "run", _packets_run("", calls))
    info = {"duration": 10.031, "start_time": 1.377, "container": "mov,mp4,m4a"}
    assert content_duration("x.mp4", info) == 10.031
    assert calls == []


def test_content_duration_matroska_offset_measures_end(monkeypatch):
    # ffmpeg-muxed MKV: Duration is the end timestamp (11.423 for 10 s of
    # content starting at 1.4).
    calls = []
    out = "0,11.360000,0.040000\n1,11.380000,0.021000\n1,N/A,N/A\n"
    monkeypatch.setattr(subprocess, "run", _packets_run(out, calls))
    info = {"duration": 11.423, "start_time": 1.4, "container": "matroska,webm"}
    assert abs(content_duration("x.mkv", info) - 10.001) < 1e-6
    assert len(calls) == 1
    cmd = calls[0]
    assert "-read_intervals" in cmd
    assert cmd[cmd.index("-read_intervals") + 1].endswith("%")


def test_content_duration_mkvmerge_style_length(monkeypatch):
    # mkvmerge writes the length (10.023) instead; the measured end decides.
    out = "0,11.360000,0.040000\n1,11.402000,0.021000\n"
    monkeypatch.setattr(subprocess, "run", _packets_run(out))
    info = {"duration": 10.023, "start_time": 1.4, "container": "matroska,webm"}
    assert abs(content_duration("x.mkv", info) - 10.023) < 1e-6


def test_content_duration_probe_failure_falls_back(monkeypatch):
    monkeypatch.setattr(subprocess, "run", _packets_run("", returncode=1))
    info = {"duration": 11.4, "start_time": 1.4, "container": "matroska,webm"}
    assert content_duration("x.mkv", info) == 11.4


# --- Track remux eligibility (I1) --------------------------------------------


def test_can_remux_tracks(tmp_path, monkeypatch):
    from app.core import config
    from app.cutter.routes import can_remux_tracks

    mp4 = tmp_path / "clip.mp4"
    mp4.write_bytes(b"x" * 100)
    mkv = tmp_path / "clip.mkv"
    mkv.write_bytes(b"x" * 100)
    info = {"audio_codec": "aac", "video_codec": "h264"}
    monkeypatch.setattr(config, "CUTTER_MAX_DIRECT_REMUX_BYTES", 1000)
    assert can_remux_tracks(str(mp4), info, "job") is True
    assert can_remux_tracks(str(mp4), info, "") is False  # needs a job dir
    assert can_remux_tracks(str(mkv), info, "job") is False  # extension
    monkeypatch.setattr(config, "CUTTER_MAX_DIRECT_REMUX_BYTES", 50)
    assert can_remux_tracks(str(mp4), info, "job") is False  # too large


def test_probe_route_reports_can_remux_tracks(client, tmp_path, monkeypatch):
    import app.cutter.routes as routes

    media = tmp_path / "clip.mkv"
    media.write_bytes(b"demo")
    monkeypatch.setattr(
        "app.core.config.ENABLED_FEATURES_SET", {"episodes", "music", "cutter"}
    )
    monkeypatch.setattr(routes, "resolve_cutter_path", lambda *_a, **_k: str(media))
    monkeypatch.setattr(
        routes,
        "probe_file",
        lambda _p: {
            "audio_codec": "aac",
            "video_codec": "h264",
            "audio_streams": [{"codec": "aac"}, {"codec": "aac"}],
            "is_hdr": False,
        },
    )
    resp = client.get("/cutter/probe", params={"path": "clip.mkv", "source": "server"})
    assert resp.status_code == 200
    assert resp.json()["needs_hls"] is False
    assert resp.json()["can_remux_tracks"] is False


def test_content_duration_retries_an_empty_end_probe(monkeypatch):
    # ffprobe 9.1 sometimes prints no packets for -read_intervals with rc 0;
    # one such run must not fall back to the inflated duration.
    calls = []
    outputs = iter(["", "0,11.360000,0.040000\n1,11.380000,0.021000\n"])

    def run(cmd, *_args, **_kwargs):
        calls.append(cmd)
        return SimpleNamespace(returncode=0, stdout=next(outputs), stderr="")

    monkeypatch.setattr(subprocess, "run", run)
    info = {"duration": 11.423, "start_time": 1.4, "container": "matroska,webm"}
    assert abs(content_duration("x.mkv", info) - 10.001) < 1e-6
    assert len(calls) == 2


def test_content_duration_gives_up_after_three_empty_probes(monkeypatch, caplog):
    calls = []
    monkeypatch.setattr(subprocess, "run", _packets_run("", calls))
    info = {"duration": 11.4, "start_time": 1.4, "container": "matroska,webm"}
    assert content_duration("x.mkv", info) == 11.4
    assert len(calls) == 3
    warnings = [r for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 1


def _colour_payload(transfer, primaries):
    return {
        "format": {"duration": "10", "format_name": "matroska"},
        "streams": [
            {
                "index": 0,
                "codec_type": "video",
                "codec_name": "hevc",
                "color_transfer": transfer,
                "color_primaries": primaries,
            }
        ],
    }


def test_probe_file_sdr_wide_gamut_is_not_hdr(monkeypatch):
    # SDR UHD masters use bt2020 primaries with an SDR transfer; tone-mapping
    # them would only darken the picture.
    monkeypatch.setattr(subprocess, "run", _fake_run(_colour_payload("bt2020-10", "bt2020")))
    assert probe_file("x.mkv")["is_hdr"] is False


def test_probe_file_hlg_is_hdr(monkeypatch):
    monkeypatch.setattr(subprocess, "run", _fake_run(_colour_payload("arib-std-b67", "bt2020")))
    assert probe_file("x.mkv")["is_hdr"] is True


def test_probe_route_reports_content_duration_for_hls(client, tmp_path, monkeypatch):
    # An MKV with start_time 10 s: the HLS playlist ends at the measured
    # content length, so the timeline must use it too.
    import app.cutter.routes as routes

    media = tmp_path / "clip.mkv"
    media.write_bytes(b"demo")
    monkeypatch.setattr(
        "app.core.config.ENABLED_FEATURES_SET", {"episodes", "music", "cutter"}
    )
    monkeypatch.setattr(routes, "resolve_cutter_path", lambda *_a, **_k: str(media))
    monkeypatch.setattr(
        routes,
        "probe_file",
        lambda _p: {
            "duration": 110.0,
            "start_time": 10.0,
            "container": "matroska,webm",
            "audio_codec": "aac",
            "video_codec": "h264",
            "audio_streams": [{"codec": "aac"}],
            "is_hdr": False,
        },
    )
    monkeypatch.setattr(routes, "content_duration", lambda _p, _i: 100.0)
    resp = client.get("/cutter/probe", params={"path": "clip.mkv", "source": "server"})
    assert resp.status_code == 200
    assert resp.json()["needs_hls"] is True
    assert resp.json()["duration"] == 100.0


def test_content_duration_is_measured_once_per_file(tmp_path, monkeypatch):
    # /cutter/probe and the HLS session both need it; the slow MKV
    # measurement (up to ~90 s) must not run twice.
    monkeypatch.setattr(probe, "_content_duration_cache", {})
    media = tmp_path / "x.mkv"
    media.write_bytes(b"demo")
    calls = []
    out = "0,11.360000,0.040000\n"
    monkeypatch.setattr(subprocess, "run", _packets_run(out, calls))
    info = {"duration": 11.423, "start_time": 1.4, "container": "matroska,webm"}
    first = content_duration(str(media), info)
    assert content_duration(str(media), dict(info)) == first
    assert len(calls) == 1


def test_content_duration_fallback_is_not_cached(tmp_path, monkeypatch):
    monkeypatch.setattr(probe, "_content_duration_cache", {})
    media = tmp_path / "x.mkv"
    media.write_bytes(b"demo")
    calls = []
    monkeypatch.setattr(subprocess, "run", _packets_run("", calls, returncode=1))
    info = {"duration": 11.4, "start_time": 1.4, "container": "matroska,webm"}
    content_duration(str(media), info)
    first_calls = len(calls)
    content_duration(str(media), info)
    assert len(calls) == 2 * first_calls
