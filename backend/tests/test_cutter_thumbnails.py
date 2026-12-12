"""Thumbnail strip: one small ffmpeg per position, bounded concurrency.

The old implementation opened the source N times inside one ffmpeg process,
so N decoders were alive at once; on a 4K AV1 file that peaked at ~10 GB and
got the backend pod OOM-killed.
"""

import json
import logging
import shutil
import subprocess
import threading
import time
import types

import pytest

from app.cutter import probe, thumbnails

TILE_BYTES = 160 * 90 * 3


def _arg_after(cmd, flag):
    return cmd[cmd.index(flag) + 1]


def _is_grab(cmd):
    return "rawvideo" in cmd and "pipe:0" not in cmd


def _is_final(cmd):
    return "pipe:0" in cmd


class FakeFfmpeg:
    """Stands in for subprocess.run; records grab and final-encode calls."""

    def __init__(self, fail_positions=(), all_fail=False, final_rc=0, delay=0.0):
        self.lock = threading.Lock()
        self.grab_cmds = []
        self.grab_kwargs = []
        self.final_calls = []
        self.fail_positions = set(fail_positions)
        self.all_fail = all_fail
        self.final_rc = final_rc
        self.delay = delay
        self.in_flight = 0
        self.max_in_flight = 0
        self.tile_bytes = TILE_BYTES

    @staticmethod
    def fill_for(position):
        return bytes([int(float(position)) % 251 + 1]) * TILE_BYTES

    def __call__(self, cmd, **kwargs):
        if _is_final(cmd):
            self.final_calls.append((cmd, kwargs))
            return types.SimpleNamespace(
                returncode=self.final_rc,
                stdout=b"JPEG" if self.final_rc == 0 else b"",
                stderr=b"" if self.final_rc == 0 else b"boom",
            )
        assert _is_grab(cmd), cmd
        with self.lock:
            self.grab_cmds.append(cmd)
            self.grab_kwargs.append(kwargs)
            self.in_flight += 1
            self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            if self.delay:
                time.sleep(self.delay)
            position = _arg_after(cmd, "-ss")
            if self.all_fail or position in self.fail_positions:
                return types.SimpleNamespace(returncode=1, stdout=b"", stderr=b"x")
            return types.SimpleNamespace(
                returncode=0,
                stdout=self.fill_for(position)[:1] * self.tile_bytes,
                stderr=b"",
            )
        finally:
            with self.lock:
                self.in_flight -= 1


@pytest.fixture
def probe_4k(monkeypatch):
    monkeypatch.setattr(
        thumbnails,
        "probe_file",
        lambda _path: {"duration": 100.0, "width": 3840, "height": 2160},
    )


def test_tile_height_keeps_aspect():
    assert thumbnails._thumb_tile_height(3840, 2160) == 90
    assert thumbnails._thumb_tile_height(1080, 1920) == 284
    assert thumbnails._thumb_tile_height(None, 1080) == 90
    assert thumbnails._thumb_tile_height(0, 0) == 90
    for w, h in [(1920, 1080), (720, 576), (1000, 333), (1440, 1080)]:
        assert thumbnails._thumb_tile_height(w, h) % 2 == 0


def test_tile_height_swaps_for_rotated_video():
    # Stored 1920x1080 with 90/270 rotation: ffmpeg autorotates to portrait.
    assert thumbnails._thumb_tile_height(1920, 1080, rotation=90) == 284
    assert thumbnails._thumb_tile_height(1920, 1080, rotation=270) == 284
    assert thumbnails._thumb_tile_height(1920, 1080, rotation=180) == 90
    assert thumbnails._thumb_tile_height(1920, 1080, rotation=0) == 90


def test_tile_height_is_capped():
    # A broken probe (100x10000) must not produce 160x16000 tiles.
    assert thumbnails._thumb_tile_height(100, 10000) == 320
    assert thumbnails._thumb_tile_height(1080, 1920) == 284


def _probe_json(video_stream):
    return json.dumps(
        {
            "format": {"duration": "10.0", "bit_rate": "1000", "format_name": "mov"},
            "streams": [
                {"index": 0, "codec_type": "video", "codec_name": "h264", **video_stream}
            ],
        }
    )


@pytest.mark.parametrize(
    ("extra", "expected"),
    [
        ({"side_data_list": [{"rotation": -90}]}, 270),
        ({"side_data_list": [{"rotation": 90}]}, 90),
        ({"tags": {"rotate": "180"}}, 180),
        ({}, 0),
    ],
)
def test_probe_file_reports_rotation(monkeypatch, extra, expected):
    stdout = _probe_json({"width": 1920, "height": 1080, **extra})
    monkeypatch.setattr(
        probe.subprocess,
        "run",
        lambda cmd, **kw: types.SimpleNamespace(returncode=0, stdout=stdout, stderr=""),
    )
    assert probe.probe_file("/media/x.mp4")["rotation"] == expected


def test_strip_uses_rotation_for_tile_height(monkeypatch):
    monkeypatch.setattr(
        thumbnails,
        "probe_file",
        lambda _p: {"duration": 100.0, "width": 1920, "height": 1080, "rotation": 90},
    )
    fake = FakeFfmpeg()
    fake.tile_bytes = 160 * 284 * 3
    monkeypatch.setattr(thumbnails.subprocess, "run", fake)

    thumbnails.generate_thumbnail_strip("/media/x.mp4", count=2)

    assert _arg_after(fake.final_calls[0][0], "-s") == "160x284"


def test_grab_uses_low_memory_decoder_flags(monkeypatch):
    fake = FakeFfmpeg()
    monkeypatch.setattr(thumbnails.subprocess, "run", fake)

    frame = thumbnails._grab_thumbnail_frame("/media/x.webm", 50.0, 90)

    assert frame == FakeFfmpeg.fill_for("50.000")
    cmd = fake.grab_cmds[0]
    input_at = cmd.index("-i")
    before_input = cmd[:input_at]
    assert _arg_after(before_input, "-skip_frame") == "nokey"
    # Without it, accurate seek drops the keyframe before the position and
    # nokey decoding then finds nothing in the last GOP -> black tiles.
    assert "-noaccurate_seek" in before_input
    assert _arg_after(before_input, "-threads") == "1"
    assert _arg_after(before_input, "-ss") == "50.000"
    assert cmd[input_at + 1] == "/media/x.webm"
    # Capital V skips attached pictures (cover art), matching probe_file.
    assert _arg_after(cmd, "-map") == "0:V:0"
    assert _arg_after(cmd, "-vf") == (
        "scale=160:90:force_original_aspect_ratio=decrease,"
        "pad=160:90:(ow-iw)/2:(oh-ih)/2,setsar=1"
    )
    assert _arg_after(cmd, "-frames:v") == "1"
    # rawvideo defaults to CFR, which drops a keyframe whose timestamp lies
    # before the seek point (exactly what -noaccurate_seek returns).
    assert _arg_after(cmd, "-fps_mode") == "passthrough"
    assert _arg_after(cmd, "-f") == "rawvideo"
    assert _arg_after(cmd, "-pix_fmt") == "rgb24"
    assert cmd[-1] == "pipe:1"
    assert fake.grab_kwargs[0]["timeout"] == 30


def test_grab_returns_none_on_short_output(monkeypatch):
    monkeypatch.setattr(
        thumbnails.subprocess,
        "run",
        lambda cmd, **kw: types.SimpleNamespace(returncode=0, stdout=b"", stderr=b""),
    )
    assert thumbnails._grab_thumbnail_frame("/media/x.webm", 99.0, 90) is None


def test_grab_logs_exit_code_and_stderr_tail(monkeypatch, caplog):
    monkeypatch.setattr(
        thumbnails.subprocess,
        "run",
        lambda cmd, **kw: types.SimpleNamespace(
            returncode=183, stdout=b"", stderr=b"x" * 2000 + b"Invalid data found"
        ),
    )
    with caplog.at_level(logging.WARNING, logger="app.cutter"):
        assert thumbnails._grab_thumbnail_frame("/media/x.webm", 12.0, 90) is None
    text = caplog.text
    assert "183" in text
    assert "Invalid data found" in text
    assert "x" * 1000 not in text


def test_grab_skips_when_deadline_passed(monkeypatch):
    fake = FakeFfmpeg()
    monkeypatch.setattr(thumbnails.subprocess, "run", fake)

    frame = thumbnails._grab_thumbnail_frame(
        "/media/x.webm", 1.0, 90, deadline=time.monotonic() - 1
    )

    assert frame is None
    assert fake.grab_cmds == []


def test_grab_timeout_is_capped_by_deadline(monkeypatch):
    fake = FakeFfmpeg()
    monkeypatch.setattr(thumbnails.subprocess, "run", fake)

    thumbnails._grab_thumbnail_frame("/media/x.webm", 1.0, 90, deadline=time.monotonic() + 5)

    assert 0 < fake.grab_kwargs[0]["timeout"] <= 5


def test_grab_gives_up_waiting_for_a_slot_at_deadline(monkeypatch):
    slots = threading.BoundedSemaphore(1)
    monkeypatch.setattr(thumbnails, "_thumb_grab_slots", slots)
    fake = FakeFfmpeg()
    monkeypatch.setattr(thumbnails.subprocess, "run", fake)

    slots.acquire()  # someone else holds the only slot
    try:
        started = time.monotonic()
        frame = thumbnails._grab_thumbnail_frame(
            "/media/x.webm", 1.0, 90, deadline=time.monotonic() + 0.2
        )
        waited = time.monotonic() - started
    finally:
        slots.release()

    assert frame is None
    assert fake.grab_cmds == []
    assert waited < 1.0


def test_strip_stops_grabbing_at_overall_deadline(monkeypatch, probe_4k):
    monkeypatch.setattr(thumbnails, "_THUMB_STRIP_DEADLINE", 0.12)
    fake = FakeFfmpeg(delay=0.05)
    monkeypatch.setattr(thumbnails.subprocess, "run", fake)

    result = thumbnails.generate_thumbnail_strip("/media/x.webm", count=40)

    assert result == b"JPEG"
    assert 0 < len(fake.grab_cmds) < 40
    raw = fake.final_calls[0][1]["input"]
    assert raw[-TILE_BYTES:] == bytes(TILE_BYTES)  # never reached -> black


def test_grab_returns_none_on_timeout(monkeypatch):
    def hang(cmd, **kw):
        raise subprocess.TimeoutExpired(cmd, 30)

    monkeypatch.setattr(thumbnails.subprocess, "run", hang)
    assert thumbnails._grab_thumbnail_frame("/media/x.webm", 10.0, 90) is None


def test_strip_runs_one_grab_per_position_and_encodes_tile(monkeypatch, probe_4k):
    fake = FakeFfmpeg()
    monkeypatch.setattr(thumbnails.subprocess, "run", fake)

    result = thumbnails.generate_thumbnail_strip("/media/x.webm", count=5)

    assert result == b"JPEG"
    positions = sorted(_arg_after(c, "-ss") for c in fake.grab_cmds)
    assert positions == ["0.000", "20.000", "40.000", "60.000", "80.000"]
    assert len(fake.final_calls) == 1
    final_cmd, final_kwargs = fake.final_calls[0]
    assert _arg_after(final_cmd, "-f") == "rawvideo"
    assert _arg_after(final_cmd, "-pix_fmt") == "rgb24"
    assert _arg_after(final_cmd, "-s") == "160x90"
    assert _arg_after(final_cmd, "-i") == "pipe:0"
    assert _arg_after(final_cmd, "-vf") == "tile=5x1"
    assert _arg_after(final_cmd, "-frames:v") == "1"
    assert _arg_after(final_cmd, "-q:v") == "5"
    expected = b"".join(
        FakeFfmpeg.fill_for(p) for p in ["0.000", "20.000", "40.000", "60.000", "80.000"]
    )
    assert final_kwargs["input"] == expected


def test_strip_never_exceeds_parallel_cap(monkeypatch, probe_4k):
    fake = FakeFfmpeg(delay=0.05)
    monkeypatch.setattr(thumbnails.subprocess, "run", fake)

    thumbnails.generate_thumbnail_strip("/media/x.webm", count=12)

    assert len(fake.grab_cmds) == 12
    assert 1 < fake.max_in_flight <= 4


def test_parallel_cap_is_shared_across_concurrent_strips(monkeypatch, probe_4k):
    """Several strip requests at once (fast file switching, several users)
    must not multiply the number of live decoders."""
    fake = FakeFfmpeg(delay=0.05)
    monkeypatch.setattr(thumbnails.subprocess, "run", fake)

    threads = [
        threading.Thread(
            target=thumbnails.generate_thumbnail_strip, args=(f"/media/{i}.webm", 8)
        )
        for i in range(3)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(fake.grab_cmds) == 24
    assert fake.max_in_flight <= 4


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")
def test_real_ffmpeg_long_gop_positions_get_previous_keyframe(tmp_path):
    """20 s clip with keyframes only at 0 s and 10 s: every position must get
    a frame, namely the keyframe at or before it."""
    src = tmp_path / "gop.mp4"
    subprocess.run(
        [
            "ffmpeg", "-nostdin", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=25:duration=20",
            "-c:v", "libx264", "-g", "250", "-keyint_min", "250",
            "-sc_threshold", "0", "-pix_fmt", "yuv420p", str(src),
        ],
        check=True,
    )

    at = {pos: thumbnails._grab_thumbnail_frame(str(src), pos, 90) for pos in (0, 3, 10, 15, 19)}

    assert all(frame is not None for frame in at.values()), {
        pos: frame is None for pos, frame in at.items()
    }
    assert at[3] == at[0]
    assert at[15] == at[10] and at[19] == at[10]
    assert at[10] != at[0]


def test_failed_position_becomes_black_tile(monkeypatch, probe_4k):
    fake = FakeFfmpeg(fail_positions={"40.000"})
    monkeypatch.setattr(thumbnails.subprocess, "run", fake)

    thumbnails.generate_thumbnail_strip("/media/x.webm", count=5)

    raw = fake.final_calls[0][1]["input"]
    tiles = [raw[i * TILE_BYTES : (i + 1) * TILE_BYTES] for i in range(5)]
    assert tiles[2] == bytes(TILE_BYTES)
    assert tiles[1] == FakeFfmpeg.fill_for("20.000")
    assert tiles[3] == FakeFfmpeg.fill_for("60.000")


def test_all_positions_failed_raises(monkeypatch, probe_4k):
    fake = FakeFfmpeg(all_fail=True)
    monkeypatch.setattr(thumbnails.subprocess, "run", fake)

    with pytest.raises(RuntimeError, match="thumbnail"):
        thumbnails.generate_thumbnail_strip("/media/x.webm", count=5)
    assert fake.final_calls == []


def test_final_encode_failure_raises(monkeypatch, probe_4k):
    fake = FakeFfmpeg(final_rc=1)
    monkeypatch.setattr(thumbnails.subprocess, "run", fake)

    with pytest.raises(RuntimeError, match="boom"):
        thumbnails.generate_thumbnail_strip("/media/x.webm", count=5)


def test_zero_duration_still_raises(monkeypatch):
    monkeypatch.setattr(
        thumbnails, "probe_file", lambda _p: {"duration": 0.0, "width": 1920, "height": 1080}
    )
    with pytest.raises(RuntimeError):
        thumbnails.generate_thumbnail_strip("/media/x.webm", count=5)
