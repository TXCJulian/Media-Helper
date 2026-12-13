"""HLS preview with a real ffmpeg: timestamps must splice across encoder restarts.

Software encoding is forced (HWACCEL=off); GPU paths are verified on the cluster.
"""

import hashlib
import json
import os
import shutil
import subprocess

import pytest

from app.core import config, hwaccel
from app.cutter import hls
from app.cutter.hls import (
    get_init_path,
    get_segment_path,
    get_session,
    list_renditions,
    stop_job_sessions,
)
from app.cutter.jobs import create_job
from app.cutter.probe import probe_file

pytestmark = pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
    reason="needs ffmpeg",
)

VIDEO_TOLERANCE = 0.01
AUDIO_TOLERANCE = 0.025  # one AAC frame
AV_SKEW = 0.03


def _run(cmd):
    subprocess.run(cmd, check=True, capture_output=True, timeout=180)


def _has_encoder(name):
    out = subprocess.run(
        ["ffmpeg", "-hide_banner", "-encoders"], capture_output=True, text=True
    ).stdout
    return f" {name} " in out


@pytest.fixture(autouse=True)
def software_only(monkeypatch):
    """Force the software encoder and a fresh tone-map probe."""
    monkeypatch.setattr(config, "HWACCEL", "off")
    monkeypatch.setattr(hwaccel, "_detected", False)
    monkeypatch.setattr(hwaccel, "_backend", "off")
    monkeypatch.setattr(hwaccel, "_tonemap_route", None)


@pytest.fixture
def jobs(tmp_path, monkeypatch):
    jobs_dir = tmp_path / "jobs"
    jobs_dir.mkdir()
    monkeypatch.setattr(config, "CUTTER_JOBS_DIR", str(jobs_dir))
    created = []

    def make():
        job_id = create_job("test", "", "x.mkv")
        created.append(job_id)
        return job_id

    yield make
    for job_id in created:
        stop_job_sessions(job_id)


@pytest.fixture(scope="module")
def media(tmp_path_factory):
    d = tmp_path_factory.mktemp("media")
    vcodec = ["-c:v", "libx265"] if _has_encoder("libx265") else ["-c:v", "mpeg4"]
    main = d / "main.mkv"
    _run(
        [
            "ffmpeg", "-y", "-loglevel", "error",
            "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=25:duration=30",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=30",
            "-f", "lavfi", "-i", "sine=frequency=880:duration=30",
            "-map", "0:v", "-map", "1:a", "-map", "2:a",
            *vcodec, "-pix_fmt", "yuv420p", "-c:a", "ac3",
            "-output_ts_offset", "1.4", str(main),
        ]
    )
    audio = d / "audio.mka"
    _run(
        [
            "ffmpeg", "-y", "-loglevel", "error",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=10",
            "-c:a", "ac3", str(audio),
        ]
    )
    hdr = d / "hdr.mkv"
    if _has_encoder("libx265"):
        _run(
            [
                "ffmpeg", "-y", "-loglevel", "error",
                "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=25:duration=2",
                "-vf", "format=yuv420p10le", "-c:v", "libx265",
                "-x265-params",
                "colorprim=bt2020:transfer=smpte2084:colormatrix=bt2020nc"
                ":log-level=error",
                str(hdr),
            ]
        )
    return {"main": str(main), "audio": str(audio), "hdr": str(hdr)}


def _probe_segment(tmp_path, session, rendition, n, stream, entries):
    init = get_init_path(session, rendition)
    seg = get_segment_path(session, rendition, n)
    joined = tmp_path / f"{rendition}-{n}.mp4"
    with open(joined, "wb") as out:
        for part in (init, seg):
            with open(part, "rb") as f:
                out.write(f.read())
    result = subprocess.run(
        [
            "ffprobe", "-v", "error", "-select_streams", stream,
            "-show_entries", entries, "-of", "json", str(joined),
        ],
        capture_output=True, text=True, check=True,
    )
    return json.loads(result.stdout)


def _first_pts(tmp_path, session, rendition, n, kind):
    data = _probe_segment(
        tmp_path, session, rendition, n, kind, "packet=pts_time"
    )
    return min(float(p["pts_time"]) for p in data["packets"])


def _session(jobs, path):
    job_id = jobs()
    info = probe_file(path)
    return get_session(job_id, path, info), info


def test_source_has_nonzero_start_time(media):
    info = probe_file(media["main"])
    assert info["start_time"] == pytest.approx(1.4, abs=0.05)


def test_segment_timestamps_splice_across_restart(media, jobs, tmp_path, monkeypatch):
    spawned = []
    real_spawn = hls._spawn

    def spy(cmd):
        spawned.append(int(cmd[cmd.index("-start_number") + 1]))
        return real_spawn(cmd)

    monkeypatch.setattr(hls, "_spawn", spy)
    session, _ = _session(jobs, media["main"])
    first5 = _first_pts(tmp_path, session, "video", 5, "v:0")
    assert first5 == pytest.approx(20.0, abs=VIDEO_TOLERANCE)
    first1 = _first_pts(tmp_path, session, "video", 1, "v:0")
    assert first1 == pytest.approx(4.0, abs=VIDEO_TOLERANCE)
    print("video pts: seg5", first5, "seg1", first1, "spawns", spawned)
    assert spawned == [0, 5, 1]  # init starts at 0; 5 and 1 restart


def test_audio_segments_align_with_video(media, jobs, tmp_path):
    session, info = _session(jobs, media["main"])
    audio = [r for r in list_renditions(info) if r.startswith("audio")]
    assert len(audio) == 2
    get_segment_path(session, "video", 5)
    for rendition in audio:
        pts = _first_pts(tmp_path, session, rendition, 5, "a:0")
        print("audio pts", rendition, pts)
        assert pts == pytest.approx(20.0, abs=AUDIO_TOLERANCE)


def test_video_and_audio_start_together(media, jobs, tmp_path):
    session, info = _session(jobs, media["main"])
    audio = [r for r in list_renditions(info) if r.startswith("audio")][0]
    v = _first_pts(tmp_path, session, "video", 5, "v:0")
    a = _first_pts(tmp_path, session, audio, 5, "a:0")
    print("A/V skew", v - a)
    assert abs(v - a) <= AV_SKEW


def test_init_segment_identical_across_runs(media, tmp_path):
    from app.cutter.hls_encode import build_hls_command

    info = probe_file(media["main"])
    digests = {}
    for start in (0, 5):
        out = tmp_path / f"run{start}"
        for r in list_renditions(info):
            (out / r).mkdir(parents=True)
        subprocess.run(
            build_hls_command(media["main"], info, start, str(out)),
            check=True, capture_output=True, timeout=180,
        )
        digests[start] = {
            r: hashlib.md5((out / r / "init.mp4").read_bytes()).hexdigest()
            for r in list_renditions(info)
        }
    assert digests[0] == digests[5]


def test_segment_is_h264_and_aac(media, jobs, tmp_path):
    session, info = _session(jobs, media["main"])
    v = _probe_segment(tmp_path, session, "video", 2, "v:0", "stream=codec_name")
    assert v["streams"][0]["codec_name"] == "h264"
    audio = [r for r in list_renditions(info) if r.startswith("audio")][0]
    a = _probe_segment(tmp_path, session, audio, 2, "a:0", "stream=codec_name")
    assert a["streams"][0]["codec_name"] == "aac"


def test_audio_only_source_segments(media, jobs, tmp_path):
    session, info = _session(jobs, media["audio"])
    renditions = list_renditions(info)
    assert "video" not in renditions
    assert len(renditions) == 1
    pts = _first_pts(tmp_path, session, renditions[0], 1, "a:0")
    print("audio-only pts seg1", pts)
    assert pts == pytest.approx(4.0, abs=AUDIO_TOLERANCE)


def test_hdr_source_tonemapped(media, jobs, tmp_path):
    if not os.path.exists(media["hdr"]):
        pytest.skip("needs libx265 to build the HDR fixture")
    route = hwaccel.get_tonemap_route()
    print("tonemap route", route)
    if route == "none":
        pytest.skip("no tone-map route available")
    session, info = _session(jobs, media["hdr"])
    assert info["is_hdr"]
    data = _probe_segment(
        tmp_path, session, "video", 0, "v:0", "stream=color_transfer,pix_fmt"
    )
    stream = data["streams"][0]
    print("hdr stream", stream)
    assert stream.get("color_transfer") != "smpte2084"
    assert stream["pix_fmt"] == "yuv420p"
