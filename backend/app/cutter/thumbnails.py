"""Thumbnail strips for the cutter timeline."""

import hashlib
import logging
import os
import subprocess
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

from app.cutter.jobs import get_job_dir
from app.cutter.probe import _safe_getmtime, probe_file
from app.cutter.processes import _get_preview_build_lock, _safe_remove_file

logger = logging.getLogger(__name__)


_THUMB_WIDTH = 160
_THUMB_FALLBACK_HEIGHT = 90
_THUMB_MAX_PARALLEL = 4
_THUMB_MAX_HEIGHT = 320
_THUMB_GRAB_TIMEOUT = 30
# Whole strip, so a slow share or a busy slot pool can't hold a request (and
# the threadpool slot behind it) for minutes; positions not reached in time
# become black tiles.
_THUMB_STRIP_DEADLINE = 90
_THUMB_STDERR_TAIL = 300
# Process-wide: concurrent strip requests share these slots, so the number of
# live decoders stays bounded however many users or files are open.
_thumb_grab_slots = threading.BoundedSemaphore(_THUMB_MAX_PARALLEL)


def _thumb_tile_height(
    width: int | None, height: int | None, rotation: int = 0
) -> int:
    """Tile height for a 160 px wide thumbnail, kept even and capped.

    ``width``/``height`` are the stored dimensions; for 90/270 rotation ffmpeg
    autorotates, so they are swapped. The cap keeps a bogus probe (e.g.
    100x10000) from producing huge raw tiles; scale+pad fit the frame inside.
    """
    if not width or not height or width <= 0 or height <= 0:
        return _THUMB_FALLBACK_HEIGHT
    if rotation % 180 == 90:
        width, height = height, width
    tile_h = min(round(_THUMB_WIDTH * height / width), _THUMB_MAX_HEIGHT)
    return max(2, tile_h - tile_h % 2)


def _grab_thumbnail_frame(
    filepath: str, position: float, tile_h: int, deadline: float | None = None
) -> bytes | None:
    """Decode the keyframe at or before ``position`` as a 160 x ``tile_h`` tile.

    ``-noaccurate_seek`` keeps the keyframe the seek lands on; with accurate
    seeking ffmpeg would drop it and, decoding keyframes only, find nothing
    in the last GOP. Returns None when ffmpeg fails, times out, or yields no full frame (e.g. a
    seek past the last keyframe), so the caller can substitute a black tile.
    """
    vf = (
        f"scale={_THUMB_WIDTH}:{tile_h}:force_original_aspect_ratio=decrease,"
        f"pad={_THUMB_WIDTH}:{tile_h}:(ow-iw)/2:(oh-ih)/2,setsar=1"
    )
    cmd = [
        "ffmpeg",
        "-nostdin",
        "-loglevel",
        "error",
        "-noaccurate_seek",
        "-skip_frame",
        "nokey",
        "-threads",
        "1",
        "-ss",
        f"{position:.3f}",
        "-i",
        filepath,
        "-map",
        "0:V:0",
        "-frames:v",
        "1",
        "-vf",
        vf,
        # rawvideo defaults to CFR, which would drop a keyframe whose
        # timestamp lies before the seek point.
        "-fps_mode",
        "passthrough",
        "-f",
        "rawvideo",
        "-pix_fmt",
        "rgb24",
        "pipe:1",
    ]
    def remaining() -> float:
        if deadline is None:
            return float(_THUMB_GRAB_TIMEOUT)
        return min(float(_THUMB_GRAB_TIMEOUT), deadline - time.monotonic())

    if remaining() <= 0 or not _thumb_grab_slots.acquire(timeout=remaining()):
        logger.warning(
            "Thumbnail grab at %.3fs skipped: strip deadline reached for %s",
            position,
            filepath,
        )
        return None
    try:
        timeout = remaining()
        if timeout <= 0:
            return None
        result = subprocess.run(cmd, capture_output=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        logger.warning("Thumbnail grab timed out at %.3fs for %s", position, filepath)
        return None
    finally:
        _thumb_grab_slots.release()
    expected = _THUMB_WIDTH * tile_h * 3
    if result.returncode != 0 or len(result.stdout) != expected:
        tail = result.stderr[-_THUMB_STDERR_TAIL:].decode(errors="replace").strip()
        logger.warning(
            "Thumbnail grab at %.3fs failed for %s (exit %s, %d of %d bytes): %s",
            position,
            filepath,
            result.returncode,
            len(result.stdout),
            expected,
            tail,
        )
        return None
    return result.stdout


def generate_thumbnail_strip(filepath: str, count: int = 30) -> bytes:
    """Generate a horizontal sprite sheet of video thumbnails.

    Each position is grabbed by its own short-lived, single-threaded ffmpeg
    that decodes keyframes only, with at most ``_THUMB_MAX_PARALLEL`` running
    at once across the whole process; the tiles are then stitched into one JPEG.
    Deliberate trade-off: a tile shows the keyframe at or before its position
    (up to one GOP early), not the exact frame. Exact seeking measured ~3x the
    memory per grab for a 160 px navigation strip; frame-accurate cutting is
    done on the video and waveform, not the strip. Opening the file N
    times inside one ffmpeg (one decoder per input) peaked at ~10 GB on a 4K
    AV1 source and got the backend OOM-killed.
    """
    count = min(max(count, 1), 50)
    info = probe_file(filepath)
    duration = info["duration"]
    if duration <= 0:
        raise RuntimeError("Cannot generate thumbnails for zero-duration file")

    tile_h = _thumb_tile_height(
        info.get("width"), info.get("height"), info.get("rotation") or 0
    )
    positions = [(i / count) * duration for i in range(count)]
    deadline = time.monotonic() + _THUMB_STRIP_DEADLINE
    with ThreadPoolExecutor(max_workers=min(_THUMB_MAX_PARALLEL, count)) as pool:
        frames = list(
            pool.map(
                lambda pos: _grab_thumbnail_frame(filepath, pos, tile_h, deadline),
                positions,
            )
        )

    failed = sum(1 for frame in frames if frame is None)
    if failed == count:
        raise RuntimeError(
            f"ffmpeg thumbnail generation failed for every position of {filepath}"
        )
    if failed:
        logger.warning(
            "Thumbnail strip: %d of %d positions failed for %s; using black tiles",
            failed,
            count,
            filepath,
        )
    black = bytes(_THUMB_WIDTH * tile_h * 3)
    raw = b"".join(frame if frame is not None else black for frame in frames)

    cmd = [
        "ffmpeg",
        "-nostdin",
        "-loglevel",
        "error",
        "-f",
        "rawvideo",
        "-pix_fmt",
        "rgb24",
        "-s",
        f"{_THUMB_WIDTH}x{tile_h}",
        "-i",
        "pipe:0",
        "-vf",
        f"tile={count}x1",
        "-frames:v",
        "1",
        "-f",
        "image2",
        "-q:v",
        "5",
        "pipe:1",
    ]
    try:
        result = subprocess.run(
            cmd, input=raw, capture_output=True, timeout=120, check=False
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"ffmpeg thumbnail generation timed out: {exc}") from exc
    if result.returncode != 0:
        raise RuntimeError(
            f"ffmpeg thumbnail generation failed: {result.stderr.decode(errors='replace')}"
        )
    return result.stdout


def _thumbnail_cache_key(filepath: str, count: int) -> str:
    mtime = _safe_getmtime(filepath)
    key = f"{filepath}:{mtime}:thumbs:{count}"
    return hashlib.sha256(key.encode()).hexdigest()[:16]


def generate_thumbnail_strip_cached(filepath: str, count: int, job_id: str) -> bytes:
    """Generate thumbnail strip and cache it under the cutter job directory."""
    job_dir = get_job_dir(job_id)
    cache_name = f"thumbs_{_thumbnail_cache_key(filepath, count)}.jpg"
    cache_path = os.path.join(job_dir, cache_name)

    if os.path.isfile(cache_path):
        with open(cache_path, "rb") as f:
            return f.read()

    with _get_preview_build_lock(cache_path):
        if os.path.isfile(cache_path):
            with open(cache_path, "rb") as f:
                return f.read()

        jpeg = generate_thumbnail_strip(filepath, count=count)
        tmp_path = f"{cache_path}.{uuid.uuid4().hex}.tmp"
        try:
            with open(tmp_path, "wb") as f:
                f.write(jpeg)
            os.replace(tmp_path, cache_path)
        finally:
            if os.path.exists(tmp_path):
                _safe_remove_file(tmp_path)
        return jpeg
