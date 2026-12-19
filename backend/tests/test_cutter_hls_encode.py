"""Unit tests for the HLS preview ffmpeg command (no real ffmpeg)."""

import logging
import os
import subprocess

import pytest

from app.core import hwaccel

_REAL_HW_DECODE_WORKS = hwaccel.hw_decode_works


@pytest.fixture(autouse=True)
def _cpu_backend(monkeypatch):
    """Detection is done and no GPU is present unless a test says otherwise."""
    monkeypatch.setattr(hwaccel, "_detected", True)
    monkeypatch.setattr(hwaccel, "_backend", "off")
    monkeypatch.setattr(hwaccel, "_available_encoders", set())
    monkeypatch.setattr(hwaccel, "_tonemap_route", "zscale")
    # Hardware decode works unless a test says otherwise (no real ffmpeg).
    monkeypatch.setattr(hwaccel, "hw_decode_works", lambda *_a: True)


def _info(**overrides):
    info = {
        "video_codec": "hevc",
        "width": 1920,
        "height": 1080,
        "rotation": 0,
        "is_hdr": False,
        "color_transfer": "bt709",
        "color_primaries": "bt709",
        "start_time": 0.0,
        "duration": 600.0,
        "audio_streams": [
            {"index": 1, "codec": "ac3", "channels": 6, "language": "eng", "title": ""}
        ],
    }
    info.update(overrides)
    return info


def _build(info=None, start_segment=0, out_dir="/jobs/j1/hls/abc", **kwargs):
    from app.cutter.hls_encode import build_hls_command

    return build_hls_command(
        "/media/movie.mkv", info or _info(), start_segment, out_dir, **kwargs
    )


def _value(cmd, flag):
    return cmd[cmd.index(flag) + 1]


def _video_filter(cmd):
    return _value(cmd, "-vf") if "-vf" in cmd else ""


def _use_gpu(monkeypatch, backend, encoder):
    monkeypatch.setattr(hwaccel, "_backend", backend)
    monkeypatch.setattr(hwaccel, "_available_encoders", {encoder})
    monkeypatch.setattr(hwaccel, "resolve_video_encoder", lambda _cpu: encoder)


def test_segment_seconds_is_four():
    from app.cutter.hls_encode import SEGMENT_SECONDS

    assert SEGMENT_SECONDS == 4


def test_command_seeks_to_segment_start():
    cmd = _build(start_segment=10)
    assert cmd.index("-ss") < cmd.index("-i")
    assert _value(cmd, "-ss") == "40.000"
    assert _value(cmd, "-output_ts_offset") == "40"
    assert cmd.index("-output_ts_offset") > cmd.index("-i")
    assert _value(cmd, "-start_number") == "10"


def test_keyframes_forced_every_4s():
    cmd = _build()
    assert _value(cmd, "-force_key_frames") == "expr:gte(t,n_forced*4)"


def test_scales_4k_down_to_1080():
    cmd = _build(_info(width=3840, height=2160))
    assert "scale=w=1920:h=1080" in _video_filter(cmd)


def test_scales_odd_aspect_to_even_width():
    cmd = _build(_info(width=4096, height=1716))
    vf = _video_filter(cmd)
    # 4096 * 1080 / 1716 = 2577.6 -> nearest even 2578
    assert "scale=w=2578:h=1080" in vf


def test_no_upscale_for_720p():
    cmd = _build(_info(width=1280, height=720))
    assert "scale" not in _video_filter(cmd)


def test_rotated_portrait_scales_by_display_height():
    # Stored 3840x2160, rotated 90 -> displayed 2160x3840 (portrait); ffmpeg's
    # autorotate runs before our filters, so the cap applies to the display height.
    cmd = _build(_info(width=3840, height=2160, rotation=90))
    assert "scale=w=608:h=1080" in _video_filter(cmd)


def test_hdr_uses_selected_tonemap_route(monkeypatch, caplog):
    hdr = _info(is_hdr=True, color_transfer="smpte2084", color_primaries="bt2020")

    monkeypatch.setattr(hwaccel, "get_tonemap_route", lambda: "libplacebo")
    vf = _video_filter(_build(hdr))
    assert "libplacebo" in vf
    assert "tonemapping=" in vf
    assert "colorspace=bt709" in vf
    assert "color_primaries=bt709" in vf
    assert "color_trc=bt709" in vf

    monkeypatch.setattr(hwaccel, "get_tonemap_route", lambda: "zscale")
    vf = _video_filter(_build(hdr))
    assert "zscale" in vf
    assert "tonemap=" in vf
    assert "libplacebo" not in vf

    monkeypatch.setattr(hwaccel, "get_tonemap_route", lambda: "none")
    with caplog.at_level(logging.WARNING, logger="app.cutter.hls_encode"):
        vf = _video_filter(_build(hdr))
    assert "tonemap" not in vf
    assert "libplacebo" not in vf
    assert any("tone" in r.getMessage().lower() for r in caplog.records)


def test_hdr_libplacebo_scales_itself():
    from app.cutter import hls_encode

    hwaccel._tonemap_route = "libplacebo"
    cmd = hls_encode.build_hls_command(
        "/m.mkv", _info(width=3840, height=2160, is_hdr=True), 0, "/out"
    )
    vf = _video_filter(cmd)
    assert "libplacebo=w=1920:h=1080" in vf
    assert "scale=" not in vf.replace("libplacebo", "")


def test_sdr_never_tonemaps(monkeypatch):
    called = []
    monkeypatch.setattr(hwaccel, "get_tonemap_route", lambda: called.append(1) or "zscale")
    vf = _video_filter(_build(_info(is_hdr=False)))
    assert "tonemap" not in vf
    assert called == []


def test_cpu_encoder_when_no_gpu():
    cmd = _build()
    assert _value(cmd, "-c:v") == "libx264"
    assert _value(cmd, "-pix_fmt") == "yuv420p"
    assert "-hwaccel" not in cmd
    assert "-hwaccel_output_format" not in cmd


def test_gpu_encoder_adds_hw_decode(monkeypatch):
    _use_gpu(monkeypatch, "nvidia", "h264_nvenc")
    cmd = _build()
    hw_args = hwaccel.get_hwaccel_input_args()
    assert hw_args
    i = cmd.index("-i")
    joined = cmd[:i]
    assert any(
        joined[k : k + len(hw_args)] == hw_args for k in range(len(joined))
    ), cmd
    assert _value(cmd, "-c:v") == "h264_nvenc"
    assert _value(cmd, "-forced-idr") == "1"


def test_nvidia_scales_on_gpu(monkeypatch):
    _use_gpu(monkeypatch, "nvidia", "h264_nvenc")
    cmd = _build(_info(width=3840, height=2160))
    vf = _video_filter(cmd)
    assert "scale_cuda=w=1920:h=1080" in vf
    assert _value(cmd, "-hwaccel_output_format") == "cuda"
    assert cmd.index("-hwaccel_output_format") < cmd.index("-i")
    # CUDA frames go straight to NVENC; a software pix_fmt would break it.
    assert "-pix_fmt" not in cmd


def test_nvidia_hdr_tonemaps_on_downloaded_frames(monkeypatch):
    _use_gpu(monkeypatch, "nvidia", "h264_nvenc")
    monkeypatch.setattr(hwaccel, "get_tonemap_route", lambda: "libplacebo")
    cmd = _build(_info(width=3840, height=2160, is_hdr=True))
    assert "-hwaccel_output_format" not in cmd
    assert "libplacebo=w=1920:h=1080" in _video_filter(cmd)


def test_vaapi_scales_and_tonemaps_on_gpu(monkeypatch):
    _use_gpu(monkeypatch, "vaapi", "h264_vaapi")
    monkeypatch.setattr(hwaccel, "get_tonemap_route", lambda: "vaapi")
    cmd = _build(_info(width=3840, height=2160, is_hdr=True))
    vf = _video_filter(cmd)
    assert vf.startswith("tpad=stop_mode=clone:stop=-1,tonemap_vaapi=")
    assert "scale_vaapi=w=1920:h=1080" in vf
    assert _value(cmd, "-hwaccel_output_format") == "vaapi"
    assert cmd.count("-vf") == 1


def test_vaapi_sdr_without_scaling_uploads_for_encoder(monkeypatch):
    _use_gpu(monkeypatch, "vaapi", "h264_vaapi")
    cmd = _build(_info(width=1280, height=720))
    assert cmd.count("-vf") == 1
    assert _video_filter(cmd) == "tpad=stop_mode=clone:stop=-1,format=nv12,hwupload"


def test_opencl_route_inits_device(monkeypatch):
    monkeypatch.setattr(hwaccel, "get_tonemap_route", lambda: "opencl")
    cmd = _build(_info(is_hdr=True))
    assert _value(cmd, "-init_hw_device") == "opencl=ocl"
    assert _value(cmd, "-filter_hw_device") == "ocl"
    assert cmd.index("-init_hw_device") < cmd.index("-i")
    assert "tonemap_opencl=" in _video_filter(cmd)


def test_audio_renditions_per_stream():
    info = _info(
        audio_streams=[
            {"index": 1, "codec": "ac3", "channels": 6, "language": "eng"},
            {"index": 2, "codec": "dts", "channels": 8, "language": "ger"},
        ]
    )
    cmd = _build(info)
    maps = [cmd[k + 1] for k, v in enumerate(cmd) if v == "-map"]
    assert maps == ["0:V:0", "0:1", "0:2"]
    for i in range(2):
        assert _value(cmd, f"-c:a:{i}") == "aac"
        assert _value(cmd, f"-ac:a:{i}") == "2"
        assert _value(cmd, f"-b:a:{i}") == "160k"
    assert _value(cmd, "-var_stream_map") == (
        "v:0,agroup:aud,name:video "
        "a:0,agroup:aud,name:audio1 "
        "a:1,agroup:aud,name:audio2"
    )


def test_tail_padded_and_cut_at_playlist_end():
    # Every rendition must have media up to the playlist end, whichever
    # stream ends first and whatever the muxer does with an empty tail (I3):
    # the shorter streams are padded and all are cut at the playlist end.
    cmd = _build(start_segment=10, end=50.5)
    assert _video_filter(cmd).startswith("tpad=stop_mode=clone:stop=-1")
    assert _value(cmd, "-filter:a:0") == "apad"
    assert _value(cmd, "-t") == "10.500"
    assert cmd.index("-t") > cmd.index("-i")


def test_end_defaults_to_the_playlist_end_of_the_probed_duration():
    cmd = _build(_info(duration=600.05))
    assert _value(cmd, "-t") == "600.000"


def test_video_without_other_filters_still_padded():
    cmd = _build(_info(width=1280, height=720))
    assert _video_filter(cmd) == "tpad=stop_mode=clone:stop=-1"


def test_audio_only_source():
    info = _info(video_codec=None, width=0, height=0)
    cmd = _build(info)
    assert _value(cmd, "-filter:a:0") == "apad"
    maps = [cmd[k + 1] for k, v in enumerate(cmd) if v == "-map"]
    assert maps == ["0:1"]
    assert "-c:v" not in cmd
    assert "-vf" not in cmd
    assert "-force_key_frames" not in cmd
    assert _value(cmd, "-var_stream_map") == "a:0,agroup:aud,name:audio1"
    # A single rendition gets no %v substitution in the init name.
    assert _value(cmd, "-hls_fmp4_init_filename") == "audio1/init.mp4"


def test_output_is_fmp4_hls():
    out_dir = os.path.join("jobs", "j1", "hls", "abc")
    cmd = _build(out_dir=out_dir)
    assert _value(cmd, "-f") == "hls"
    assert _value(cmd, "-hls_segment_type") == "fmp4"
    assert _value(cmd, "-hls_time") == "4"
    assert _value(cmd, "-hls_playlist_type") == "event"
    base = out_dir.replace(os.sep, "/")
    assert _value(cmd, "-hls_segment_filename") == f"{base}/%v/%d.m4s"
    assert _value(cmd, "-hls_fmp4_init_filename") == "%v/init.mp4"
    # Playlists sit directly in out_dir, so the init path resolves to <out_dir>/<rendition>/init.mp4
    assert cmd[-1] == f"{base}/ffmpeg_%v.m3u8"
    assert "-master_pl_name" not in cmd


def test_fmp4_segments_carry_absolute_time_without_edit_list():
    # The init segment is shared between encoder runs, so a run's start offset
    # must be in the fragments (tfdt), not in the init's edit list.
    options = _value(_build(start_segment=5), "-hls_segment_options")
    assert "use_editlist=0" in options
    assert "frag_discont" in options
    assert "negative_cts_offsets" in options
    for default in ("frag_custom", "dash", "delay_moov"):
        assert default in options


# ---------------------------------------------------------------------------
# Tone-map route detection (hwaccel)
# ---------------------------------------------------------------------------


def _fake_probe_run(working: set[str], calls: list):
    def run(cmd, **_kwargs):
        calls.append(cmd)
        vf = cmd[cmd.index("-vf") + 1]
        route = (
            "libplacebo" if "libplacebo" in vf
            else "vaapi" if "tonemap_vaapi" in vf
            else "opencl" if "tonemap_opencl" in vf
            else "zscale"
        )
        return subprocess.CompletedProcess(cmd, 0 if route in working else 1, b"", b"")

    return run


def test_tonemap_route_prefers_libplacebo(monkeypatch):
    calls = []
    monkeypatch.setattr(hwaccel, "_tonemap_route", None)
    monkeypatch.setattr(hwaccel.subprocess, "run", _fake_probe_run({"libplacebo", "zscale"}, calls))
    assert hwaccel.get_tonemap_route() == "libplacebo"
    assert len(calls) == 1
    src = calls[0][calls[0].index("-i") + 1]
    assert src == (
        "color=c=black:s=64x64,format=yuv420p10le,"
        "setparams=color_trc=smpte2084:colorspace=bt2020nc:color_primaries=bt2020"
    )
    # Cached: no second probe.
    assert hwaccel.get_tonemap_route() == "libplacebo"
    assert len(calls) == 1


def test_tonemap_route_vaapi_only_for_vaapi_or_intel(monkeypatch):
    calls = []
    monkeypatch.setattr(hwaccel, "_tonemap_route", None)
    monkeypatch.setattr(hwaccel, "_backend", "nvidia")
    monkeypatch.setattr(hwaccel.subprocess, "run", _fake_probe_run({"vaapi", "zscale"}, calls))
    assert hwaccel.get_tonemap_route() == "zscale"
    assert not any("tonemap_vaapi" in " ".join(c) for c in calls)

    calls.clear()
    monkeypatch.setattr(hwaccel, "_tonemap_route", None)
    monkeypatch.setattr(hwaccel, "_backend", "intel")
    assert hwaccel.get_tonemap_route() == "vaapi"


def test_tonemap_route_falls_back_and_never_raises(monkeypatch):
    def boom(cmd, **_kwargs):
        if "zscale" in " ".join(cmd):
            raise subprocess.TimeoutExpired(cmd, 20)
        raise FileNotFoundError("ffmpeg")

    monkeypatch.setattr(hwaccel, "_tonemap_route", None)
    monkeypatch.setattr(hwaccel.subprocess, "run", boom)
    assert hwaccel.get_tonemap_route() == "none"


def test_tonemap_probe_uses_timeout(monkeypatch):
    seen = []

    def run(cmd, **kwargs):
        seen.append(kwargs.get("timeout"))
        return subprocess.CompletedProcess(cmd, 0, b"", b"")

    monkeypatch.setattr(hwaccel, "_tonemap_route", None)
    monkeypatch.setattr(hwaccel.subprocess, "run", run)
    hwaccel.get_tonemap_route()
    assert seen and all(t is not None and t <= 30 for t in seen)


def test_hwaccel_off_only_probes_cpu_route(monkeypatch):
    from app.core import config

    calls = []
    monkeypatch.setattr(config, "HWACCEL", "off")
    monkeypatch.setattr(hwaccel, "_tonemap_route", None)
    monkeypatch.setattr(hwaccel.subprocess, "run", _fake_probe_run({"libplacebo", "zscale"}, calls))
    assert hwaccel.get_tonemap_route() == "zscale"
    assert len(calls) == 1


def test_warm_up_detects_gpu_then_tonemap_route(monkeypatch):
    order = []
    monkeypatch.setattr(hwaccel, "_ensure_detected", lambda: order.append("gpu"))
    monkeypatch.setattr(hwaccel, "get_tonemap_route", lambda: order.append("tonemap") or "none")
    hwaccel.warm_up()
    assert order == ["gpu", "tonemap"]


def test_no_b_frames_software_and_gpu(monkeypatch):
    # Without B-frames the first video pts sits on the segment grid.
    assert _value(_build(), "-bf") == "0"
    for backend, encoder in (
        ("nvidia", "h264_nvenc"),
        ("intel", "h264_qsv"),
        ("vaapi", "h264_vaapi"),
        ("amd", "h264_amf"),
    ):
        _use_gpu(monkeypatch, backend, encoder)
        cmd = _build()
        assert _value(cmd, "-bf") == "0", encoder
        assert cmd.index("-bf") > cmd.index("-c:v"), encoder


def test_start_at_or_after_the_end_is_refused():
    # Padding never ends by itself; without a cut ffmpeg would run forever.
    with pytest.raises(ValueError):
        _build(start_segment=10, end=40.0)
    with pytest.raises(ValueError):
        _build(_info(duration=0))


# ---------------------------------------------------------------------------
# Hardware decode check: a GPU that can't decode the source (e.g. AV1 on a
# Pascal card) must not get -hwaccel, or ffmpeg decodes no video at all.
# ---------------------------------------------------------------------------
@pytest.fixture
def _decode_cache(monkeypatch):
    monkeypatch.setattr(hwaccel, "_hw_decode_ok", {})
    monkeypatch.setattr(hwaccel, "hw_decode_works", _REAL_HW_DECODE_WORKS)


def _decode_run(returncode=0, calls=None, raises=None):
    def run(cmd, *_args, **_kwargs):
        if calls is not None:
            calls.append(cmd)
        if raises is not None:
            raise raises
        return subprocess.CompletedProcess(cmd, returncode, "", "")

    return run


def test_hw_decode_works_probes_one_frame_and_caches(monkeypatch, _decode_cache):
    monkeypatch.setattr(hwaccel, "_backend", "nvidia")
    calls = []
    monkeypatch.setattr(hwaccel.subprocess, "run", _decode_run(0, calls))
    assert hwaccel.hw_decode_works("/m/a.mkv", "hevc", "yuv420p10le") is True
    assert hwaccel.hw_decode_works("/m/b.mkv", "hevc", "yuv420p10le") is True
    assert len(calls) == 1
    cmd = calls[0]
    assert "-xerror" in cmd
    assert cmd[cmd.index("-frames:v") + 1] == "1"
    assert cmd.index("-hwaccel") < cmd.index("-i")
    assert cmd[cmd.index("-i") + 1] == "/m/a.mkv"


def _hw_fails_sw_result(sw_returncode, calls):
    """Hardware decode fails; software decode of the same file returns *sw_returncode*."""

    def run(cmd, *_args, **_kwargs):
        calls.append(cmd)
        rc = 218 if "-hwaccel" in cmd else sw_returncode
        return subprocess.CompletedProcess(cmd, rc, "", "")

    return run


def test_hw_decode_fails_on_error_exit(monkeypatch, _decode_cache):
    monkeypatch.setattr(hwaccel, "_backend", "nvidia")
    calls = []
    monkeypatch.setattr(hwaccel.subprocess, "run", _hw_fails_sw_result(0, calls))
    assert hwaccel.hw_decode_works("/m/a.mkv", "av1", "yuv420p10le") is False
    assert hwaccel.hw_decode_works("/m/b.mkv", "av1", "yuv420p10le") is False
    # The software check confirmed the GPU is at fault: cached after one probe.
    assert sum("-hwaccel" in c for c in calls) == 1


def test_hw_decode_failure_on_a_broken_file_is_not_cached(monkeypatch, _decode_cache):
    # The first frame of this file is broken: software decoding fails too, so
    # it says nothing about the GPU.
    monkeypatch.setattr(hwaccel, "_backend", "nvidia")
    calls = []
    monkeypatch.setattr(hwaccel.subprocess, "run", _hw_fails_sw_result(1, calls))
    assert hwaccel.hw_decode_works("/m/broken.mkv", "hevc", "yuv420p") is False
    monkeypatch.setattr(hwaccel.subprocess, "run", _decode_run(0, calls))
    assert hwaccel.hw_decode_works("/m/good.mkv", "hevc", "yuv420p") is True


def test_hw_decode_key_includes_pix_fmt(monkeypatch, _decode_cache):
    monkeypatch.setattr(hwaccel, "_backend", "nvidia")
    calls = []
    monkeypatch.setattr(hwaccel.subprocess, "run", _decode_run(0, calls))
    hwaccel.hw_decode_works("/m/a.mkv", "h264", "yuv420p")
    hwaccel.hw_decode_works("/m/b.mkv", "h264", "yuv420p10le")
    assert len(calls) == 2


def test_hw_decode_fails_closed_on_timeout(monkeypatch, _decode_cache):
    monkeypatch.setattr(hwaccel, "_backend", "nvidia")
    monkeypatch.setattr(
        hwaccel.subprocess,
        "run",
        _decode_run(raises=subprocess.TimeoutExpired("ffmpeg", 15)),
    )
    assert hwaccel.hw_decode_works("/m/a.mkv", "hevc", "yuv420p") is False


def test_hw_decode_never_probes_without_gpu(monkeypatch, _decode_cache):
    calls = []
    monkeypatch.setattr(hwaccel.subprocess, "run", _decode_run(0, calls))
    assert hwaccel.hw_decode_works("/m/a.mkv", "hevc", "yuv420p") is False
    assert calls == []


def test_unsupported_hw_decode_drops_hwaccel(monkeypatch):
    _use_gpu(monkeypatch, "nvidia", "h264_nvenc")
    seen = []
    monkeypatch.setattr(
        hwaccel,
        "hw_decode_works",
        lambda path, codec, pix_fmt: seen.append((path, codec, pix_fmt)) or False,
    )
    cmd = _build(_info(video_codec="av1", video_pix_fmt="yuv420p10le"))
    assert seen == [("/media/movie.mkv", "av1", "yuv420p10le")]
    assert "-hwaccel" not in cmd
    assert "-hwaccel_output_format" not in cmd
    assert "scale_cuda" not in _video_filter(cmd)
    assert _value(cmd, "-c:v") == "h264_nvenc"  # still encodes on the GPU


def test_unsupported_hw_decode_keeps_vaapi_upload_device(monkeypatch):
    _use_gpu(monkeypatch, "vaapi", "h264_vaapi")
    monkeypatch.setattr(hwaccel, "hw_decode_works", lambda *_a: False)
    cmd = _build(_info(video_codec="av1"))
    assert "-hwaccel" not in cmd
    assert "-vaapi_device" in cmd
    assert cmd.index("-vaapi_device") < cmd.index("-i")
    assert "hwupload" in _video_filter(cmd)
    assert "scale_vaapi" not in _video_filter(cmd)


def test_nvidia_hw_decode_probe_keeps_frames_on_the_gpu(monkeypatch, _decode_cache):
    # Plain -hwaccel cuda falls back to software decoding for H.264 High 10 or
    # HEVC 4:2:2, so the probe would pass while the real encode (cuda frames +
    # scale_cuda) fails. Probe with the same input arguments.
    monkeypatch.setattr(hwaccel, "_backend", "nvidia")
    calls = []
    monkeypatch.setattr(hwaccel.subprocess, "run", _decode_run(0, calls))
    hwaccel.hw_decode_works("/m/a.mkv", "h264", "yuv420p10le")
    cmd = calls[0]
    assert cmd[cmd.index("-hwaccel_output_format") + 1] == "cuda"
    assert cmd.index("-hwaccel_output_format") < cmd.index("-i")
    assert "scale_cuda" in cmd[cmd.index("-vf") + 1]


def test_hw_decode_timeout_is_not_cached(monkeypatch, _decode_cache):
    # A slow first file (network storage) must not turn hardware decoding off
    # for every file of its kind until restart.
    monkeypatch.setattr(hwaccel, "_backend", "nvidia")
    monkeypatch.setattr(
        hwaccel.subprocess,
        "run",
        _decode_run(raises=subprocess.TimeoutExpired("ffmpeg", 15)),
    )
    assert hwaccel.hw_decode_works("/m/a.mkv", "hevc", "yuv420p") is False
    calls = []
    monkeypatch.setattr(hwaccel.subprocess, "run", _decode_run(0, calls))
    assert hwaccel.hw_decode_works("/m/b.mkv", "hevc", "yuv420p") is True
    assert len(calls) == 1


def test_hw_decode_probe_does_not_block_other_kinds(monkeypatch, _decode_cache):
    import threading

    monkeypatch.setattr(hwaccel, "_backend", "nvidia")
    release = threading.Event()
    entered = threading.Event()

    def run(cmd, *_a, **_k):
        if "/m/slow.mkv" in cmd:
            entered.set()
            release.wait(5)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(hwaccel.subprocess, "run", run)
    slow = threading.Thread(
        target=hwaccel.hw_decode_works, args=("/m/slow.mkv", "hevc", "yuv420p10le")
    )
    slow.start()
    try:
        assert entered.wait(2)
        done = threading.Event()
        threading.Thread(
            target=lambda: (hwaccel.hw_decode_works("/m/a.mkv", "h264", "yuv420p"), done.set()),
            daemon=True,
        ).start()
        assert done.wait(1), "a probe for another codec waited behind the slow one"
    finally:
        release.set()
        slow.join(2)


def test_vaapi_hw_decode_probe_keeps_frames_on_the_gpu(monkeypatch, _decode_cache):
    monkeypatch.setattr(hwaccel, "_backend", "vaapi")
    calls = []
    monkeypatch.setattr(hwaccel.subprocess, "run", _decode_run(0, calls))
    hwaccel.hw_decode_works("/m/a.mkv", "hevc", "yuv422p10le")
    cmd = calls[0]
    assert cmd[cmd.index("-hwaccel") + 1] == "vaapi"
    assert "-vaapi_device" in cmd
    assert cmd[cmd.index("-hwaccel_output_format") + 1] == "vaapi"
    assert cmd.index("-hwaccel_output_format") < cmd.index("-i")
    assert "scale_vaapi" in cmd[cmd.index("-vf") + 1]
