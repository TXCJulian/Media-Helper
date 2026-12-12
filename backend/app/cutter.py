import base64
import functools
import hashlib
import hmac
import json
import logging
import os
import re
import shutil
import struct
import subprocess
import threading
import time
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

from app.core.config import BASE_PATH_LABELS, CUTTER_JOB_TTL, CUTTER_JOBS_DIR, resolve_base
from app.core.fs_utils import collision_safe_path
from app.core.hwaccel import (
    blacklist_encoder,
    build_video_encode_args,
    get_hwaccel_input_args,
    resolve_video_encoder,
)

logger = logging.getLogger(__name__)

# Codecs that need transcoding for browser preview playback
_TRANSCODE_CODECS = {"ac3", "eac3", "dts", "dts_hd", "truehd"}
_PASSTHROUGH_CODECS = {
    "aac",
    "mp3",
    "opus",
    "vorbis",
    "flac",
    "pcm_s16le",
    "pcm_s24le",
    "pcm_s32le",
    "pcm_f32le",
}
# Subset of _PASSTHROUGH_CODECS that can be muxed into MP4 (used for previews)
_MP4_AUDIO_PASSTHROUGH = {"aac", "mp3"}
_BROWSER_VIDEO_CODECS = {"h264", "hevc", "h265", "vp8", "vp9", "av1"}
_PREVIEW_X264_PRESET = "superfast"
_PREVIEW_MAX_THREADS = "2"

# File extensions browsers can play natively
_BROWSER_EXTENSIONS = {
    ".mp4",
    ".m4a",
    ".m4v",
    ".mov",
    ".webm",
    ".ogg",
    ".mp3",
    ".wav",
    ".aac",
    ".flac",
}
_FFMPEG_TIME_RE = re.compile(r"time=(\d+):(\d+):(\d+(?:\.\d+)?)")
_FFMPEG_PROGRESS_RE = re.compile(r"^frame=\s*\d+")
_DELETE_WAIT_SECONDS = 15.0
_DELETE_RETRY_ATTEMPTS = 8
_DELETE_RETRY_DELAY = 0.2


def _monitor_cancel(proc, cancel_event):
    """Monitor cancel event and terminate process if triggered."""
    while proc.poll() is None:
        if cancel_event.is_set():
            proc.terminate()
            return
        try:
            cancel_event.wait(timeout=0.25)
        except (OSError, RuntimeError):
            # A mocked or already-closed event can reject the wait; the
            # monitor should continue polling the process in that case.
            continue


class _JobActivityState:
    """Mutable synchronization state for long-running operations per cutter job."""

    def __init__(self) -> None:
        self.condition = threading.Condition()
        self.active_operations = 0
        self.deleting = False
        self.cancel_events: set[threading.Event] = set()
        self.processes: set[object] = set()


def _audio_relative_index(audio_streams: list[dict], absolute_index: int) -> int:
    """Convert an absolute ffprobe stream index to an audio-type-relative index.

    e.g. if streams are [video(0), audio(1), sub(2), audio(3)],
    absolute_index=3 → audio-relative index 1 (second audio stream).
    """
    for i, s in enumerate(audio_streams):
        if int(s.get("index", -1)) == absolute_index:
            return i
    raise RuntimeError(
        f"Audio stream index {absolute_index} not found in "
        f"{[s.get('index') for s in audio_streams]}"
    )


# Map user-facing codec names to ffmpeg encoder names
_CODEC_TO_ENCODER = {
    "copy": "copy",
    "aac": "aac",
    "flac": "flac",
    "opus": "libopus",
    "ac3": "ac3",
    "eac3": "eac3",
    "mp3": "libmp3lame",
    "vorbis": "libvorbis",
    "pcm_s16le": "pcm_s16le",
    "pcm_s24le": "pcm_s24le",
    "dts": "dca",
    "truehd": "truehd",
}

_VIDEO_ENCODERS = {"libx264", "libx265", "libvpx-vp9", "libsvtav1"}

_VALID_CONTAINERS = {
    "mp4",
    "mkv",
    "mov",
    "avi",
    "webm",
    "ogg",
    "mp3",
    "flac",
    "wav",
    "aac",
    "ac3",
    "opus",
    "m4a",
    "mka",
    "ts",
    "mts",
}

# ffmpeg muxer names that differ from the common file extension
_CONTAINER_TO_FFMPEG_FORMAT: dict[str, str] = {
    "mkv": "matroska",
    "mka": "matroska",
    "m4a": "ipod",
    "mts": "mpegts",
    "ts": "mpegts",
    "aac": "adts",
}


def _safe_getmtime(filepath: str) -> float:
    """Get file mtime, raising RuntimeError instead of OSError for cleaner error messages."""
    try:
        return os.path.getmtime(filepath)
    except OSError as e:
        raise RuntimeError(f"Cannot access file {filepath}: {e}") from e


_FFMPEG_VERSION_RE = re.compile(r"^ffmpeg version (\S+)", re.IGNORECASE)


def _parse_ffmpeg_version(banner: str) -> str:
    """Pull the version token out of the first line of ``ffmpeg -version``.

    Jellyfin's build reports e.g. ``ffmpeg version 7.1.1-Jellyfin`` while a
    distro build reports ``ffmpeg version 7.1.6-0+deb13u1``.
    """
    for line in banner.splitlines():
        match = _FFMPEG_VERSION_RE.match(line.strip())
        if match:
            return match.group(1)
    return ""


@functools.lru_cache(maxsize=1)
def get_ffmpeg_info() -> dict:
    """Describe the ffmpeg binary on PATH: version and which build it is.

    Cached for the process lifetime — the binary cannot change under a running
    container, and shelling out per request would be wasteful. Never raises:
    a missing or unrunnable ffmpeg is reported as ``available: False``.

    The build is identified from the version banner (Jellyfin stamps
    ``-Jellyfin`` into its version string) with the resolved binary path as a
    second signal (``/usr/lib/jellyfin-ffmpeg/``). The published image ships
    Debian's FFmpeg ("standard"); the Jellyfin label covers custom images that
    put jellyfin-ffmpeg on PATH.
    """
    path = shutil.which("ffmpeg")
    if path is None:
        return {"available": False, "version": "", "build": "", "path": ""}

    try:
        resolved = os.path.realpath(path)
    except OSError:
        resolved = path

    # Being on PATH is not the same as being runnable: a truncated download, a
    # missing shared library or a wrong-architecture binary all resolve fine and
    # then fail to execute. Reporting those as available would put a build label
    # and an empty version in front of the user for an ffmpeg that cannot run.
    try:
        result = subprocess.run(
            ["ffmpeg", "-version"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        logger.warning("Could not run 'ffmpeg -version'", exc_info=True)
        return {"available": False, "version": "", "build": "", "path": resolved}

    if result.returncode != 0:
        logger.warning(
            "'ffmpeg -version' exited with %s; treating ffmpeg as unavailable",
            result.returncode,
        )
        return {"available": False, "version": "", "build": "", "path": resolved}

    banner = result.stdout or result.stderr or ""
    version = _parse_ffmpeg_version(banner)
    is_jellyfin = "jellyfin" in version.lower() or "jellyfin-ffmpeg" in resolved.lower()
    return {
        "available": True,
        "version": version,
        "build": "jellyfin" if is_jellyfin else "standard",
        "path": resolved,
    }


def _extract_window(filepath: str, position: float, window_secs: float = 5.0) -> bytes:
    """Extract a short audio window from a file using fast seek."""
    cmd = [
        "ffmpeg",
        "-loglevel",
        "error",
        "-ss",
        str(position),
        "-t",
        str(window_secs),
        "-i",
        filepath,
        "-ac",
        "1",
        "-ar",
        "8000",
        "-f",
        "f32le",
        "pipe:1",
    ]
    try:
        result = subprocess.run(cmd, capture_output=True, timeout=30, check=False)
    except subprocess.TimeoutExpired:
        logger.warning(
            "Waveform sample timed out at %.2fs for %s",
            position,
            filepath,
        )
        return b""
    if result.returncode != 0:
        logger.warning(
            "Waveform extraction failed at %.2fs for %s: %s",
            position,
            filepath,
            result.stderr.decode(errors="replace").strip(),
        )
        return b""  # Skip failed windows gracefully
    return result.stdout


@functools.lru_cache(maxsize=50)
def _waveform_cached(filepath: str, mtime: float, num_peaks: int) -> list[float]:
    """Cached waveform generator using sampling windows for large files."""
    info = probe_file(filepath)
    duration = info["duration"]

    if duration <= 0:
        return [0.0] * num_peaks

    # For short files (<= 120s), decode the whole thing directly
    if duration <= 120:
        cmd = [
            "ffmpeg",
            "-loglevel",
            "warning",
            "-i",
            filepath,
            "-ac",
            "1",
            "-ar",
            "8000",
            "-f",
            "f32le",
            "pipe:1",
        ]
        try:
            result = subprocess.run(cmd, capture_output=True, timeout=120, check=False)
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(f"ffmpeg waveform timed out for {filepath}") from exc
        if result.returncode != 0:
            raise RuntimeError(
                f"ffmpeg waveform failed: {result.stderr.decode(errors='replace')}"
            )
        raw = result.stdout
    else:
        # Sample N windows spread across the file using fast seek
        num_windows = 20
        window_secs = 5.0
        raw = b""
        for i in range(num_windows):
            position = (i / num_windows) * duration
            raw += _extract_window(filepath, position, window_secs)

    num_samples = len(raw) // 4
    if num_samples == 0:
        return [0.0] * num_peaks

    samples = struct.unpack(f"<{num_samples}f", raw[: num_samples * 4])

    bucket_size = max(1, num_samples // num_peaks)
    peaks: list[float] = []
    for i in range(num_peaks):
        start = i * bucket_size
        end = min(start + bucket_size, num_samples)
        if start >= num_samples:
            peaks.append(0.0)
        else:
            peak = max(abs(s) for s in samples[start:end])
            peaks.append(peak)

    # Normalize to 0.0-1.0
    max_peak = max(peaks) if peaks else 1.0
    if max_peak > 0:
        peaks = [p / max_peak for p in peaks]

    return peaks


def _estimate_video_bitrate(
    video_stream: dict, fmt: dict, audio_streams: list[dict]
) -> int:
    """Return the video bitrate, falling back to container bitrate minus audio."""
    vbr = int(video_stream.get("bit_rate", 0))
    if vbr > 0:
        return vbr
    # MKV/WebM often lack per-stream bit_rate; estimate from container total.
    total = int(fmt.get("bit_rate", 0))
    if total <= 0:
        return 0
    audio_total = sum(int(s.get("bit_rate", 0)) for s in audio_streams)
    return max(0, total - audio_total)


def _stream_rotation(stream: dict) -> int:
    """Clockwise display rotation in degrees (0/90/180/270) of a video stream.

    Newer ffprobe reports it as display-matrix side data, older builds as the
    ``rotate`` tag; ffmpeg autorotates decoded frames by this amount.
    """
    raw = None
    for side_data in stream.get("side_data_list") or []:
        if "rotation" in side_data:
            raw = side_data["rotation"]
            break
    if raw is None:
        raw = (stream.get("tags") or {}).get("rotate")
    try:
        degrees = round(float(raw)) if raw is not None else 0
    except (TypeError, ValueError):
        return 0
    return degrees % 360


def probe_file(filepath: str) -> dict:
    """Run ffprobe and return parsed media info."""
    cmd = [
        "ffprobe",
        "-loglevel",
        "warning",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        filepath,
    ]
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"ffprobe timed out for {filepath}") from exc
    if result.returncode != 0:
        raise RuntimeError(f"ffprobe failed for {filepath}: {result.stderr}")

    if not result.stdout:
        raise RuntimeError(f"ffprobe produced no output for {filepath}")

    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError as e:
        raise RuntimeError(
            f"ffprobe returned malformed JSON for {filepath}: {e}"
        ) from e
    fmt = data.get("format", {})
    streams = data.get("streams", [])

    video_stream = next(
        (
            s
            for s in streams
            if s.get("codec_type") == "video"
            and not s.get("disposition", {}).get("attached_pic", 0)
        ),
        None,
    )

    display_aspect_ratio = None
    if video_stream:
        raw_dar = str(video_stream.get("display_aspect_ratio") or "").strip()
        if raw_dar and raw_dar not in {"0:1", "N/A"}:
            parts = raw_dar.split(":", 1)
            if len(parts) == 2:
                try:
                    dar_width = int(parts[0])
                    dar_height = int(parts[1])
                except ValueError:
                    display_aspect_ratio = None
                else:
                    if dar_width > 0 and dar_height > 0:
                        display_aspect_ratio = f"{dar_width} / {dar_height}"

    rotation = _stream_rotation(video_stream) if video_stream else 0

    audio_streams = [
        {
            "index": int(s["index"]),
            "codec": s.get("codec_name", "unknown"),
            "channels": int(s.get("channels", 0)),
            "sample_rate": int(s.get("sample_rate", 0)),
            "bit_rate": int(s.get("bit_rate", 0)),
            "language": s.get("tags", {}).get("language", ""),
            "title": s.get("tags", {}).get("title", ""),
        }
        for s in streams
        if s.get("codec_type") == "audio"
    ]
    first_audio = audio_streams[0] if audio_streams else None

    info: dict = {
        "duration": float(fmt.get("duration", 0)),
        "video_codec": video_stream.get("codec_name") if video_stream else None,
        "audio_codec": first_audio["codec"] if first_audio else "unknown",
        "container": fmt.get("format_name", "unknown"),
        "bitrate": int(fmt.get("bit_rate", 0)),
        "width": (
            int(video_stream["width"])
            if video_stream and "width" in video_stream
            else None
        ),
        "height": (
            int(video_stream["height"])
            if video_stream and "height" in video_stream
            else None
        ),
        "display_aspect_ratio": display_aspect_ratio,
        "rotation": rotation,
        "sample_rate": first_audio["sample_rate"] if first_audio else 0,
        "video_bitrate": (
            _estimate_video_bitrate(video_stream, fmt, audio_streams)
            if video_stream
            else None
        ),
        "audio_streams": audio_streams,
    }
    return info


def generate_waveform(filepath: str, num_peaks: int = 2000) -> list[float]:
    """Generate a normalized waveform peak list from an audio/video file.

    Uses ffmpeg to extract mono PCM f32le audio at 8kHz,
    then buckets samples and takes the max absolute value per bucket. Results
    are cached (bounded LRU, max 50 entries) by (filepath, mtime) to avoid
    regeneration.
    """
    mtime = _safe_getmtime(filepath)
    return _waveform_cached(filepath, mtime, num_peaks)


def needs_transcoding(
    audio_codec: str, filepath: str = "", video_codec: str = ""
) -> bool:
    """Return True if the file needs transcoding for browser preview.

    Checks file extension plus audio/video codecs. Browsers only
    support a limited set of containers (MP4, WebM, etc.) - files in
    unsupported containers (MKV, AVI, etc.) must always be transcoded.
    """
    # Check file extension - more reliable than ffprobe format_name
    if filepath:
        ext = os.path.splitext(filepath)[1].lower()
        if ext and ext not in _BROWSER_EXTENSIONS:
            return True
    # Check audio codec
    codec = audio_codec.lower()
    if codec in _TRANSCODE_CODECS:
        return True
    if codec in _PASSTHROUGH_CODECS:
        pass
    else:
        return True

    if video_codec:
        vcodec = video_codec.lower()
        if vcodec and vcodec not in _BROWSER_VIDEO_CODECS:
            return True

    return False


def transcode_for_preview(
    filepath: str, audio_stream_index: int | None = None
) -> subprocess.Popen:
    """Remux/transcode into fragmented MP4 for browser-compatible streaming.

    Video is stream-copied only when browser-compatible, otherwise re-encoded
    to H.264. Audio is copied when browser-compatible, or transcoded to AAC.
    Subtitle streams are dropped (often incompatible with MP4).
    """
    info = probe_file(filepath)
    has_video = info.get("video_codec") is not None

    # Determine audio codec and channel count for the selected stream
    audio_streams = info.get("audio_streams", [])
    audio_channels = 0
    if audio_stream_index is not None and audio_streams:
        sel = next((s for s in audio_streams if s["index"] == audio_stream_index), None)
        audio_codec = (
            sel["codec"] if sel else info.get("audio_codec", "unknown")
        ).lower()
        audio_channels = sel.get("channels", 0) if sel else 0
    else:
        audio_codec = info.get("audio_codec", "unknown").lower()
        first_audio = audio_streams[0] if audio_streams else None
        audio_channels = first_audio.get("channels", 0) if first_audio else 0

    video_codec = str(info.get("video_codec") or "").lower()
    needs_video_reencode = has_video and video_codec not in _BROWSER_VIDEO_CODECS

    # Check if GPU encoder is actually available before adding HW decode args
    _uses_gpu = needs_video_reencode and resolve_video_encoder("libx264") != "libx264"

    cmd = ["ffmpeg", "-nostdin", "-loglevel", "warning"]
    if _uses_gpu:
        cmd += get_hwaccel_input_args()
    cmd += ["-i", filepath]

    # Map specific streams when audio stream is selected
    if audio_stream_index is not None:
        if has_video:
            cmd += ["-map", "0:v:0"]
        rel = _audio_relative_index(audio_streams, audio_stream_index)
        cmd += ["-map", f"0:a:{rel}"]
    elif has_video:
        pass  # default mapping picks first video + first audio

    if has_video:
        if video_codec in _BROWSER_VIDEO_CODECS:
            cmd += ["-c:v", "copy"]
        else:
            cmd += build_video_encode_args(
                "libx264",
                crf="23",
                preset=_PREVIEW_X264_PRESET,
                pix_fmt="yuv420p",
            )
            cmd += ["-threads", _PREVIEW_MAX_THREADS]
    else:
        cmd += ["-vn"]

    # Copy audio if MP4-muxable, otherwise transcode to AAC
    if audio_codec in _MP4_AUDIO_PASSTHROUGH:
        cmd += ["-c:a", "copy"]
    else:
        cmd += ["-c:a", "aac", "-b:a", "192k"]
        # AAC doesn't support height/object channels (e.g. 5.1.2 Atmos
        # layouts), so downmix to stereo when channels > 6.
        if audio_channels > 6:
            cmd += ["-ac", "2"]

    cmd += [
        "-sn",  # Drop subtitles (ASS/SSA not MP4-compatible)
        "-f",
        "mp4",
        "-movflags",
        "frag_keyframe+empty_moov+default_base_moof",
        "pipe:1",
    ]

    return subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )


def _preview_cache_key(filepath: str) -> str:
    """Build a cache key for the master preview (includes all audio tracks)."""
    mtime = _safe_getmtime(filepath)
    key = f"{filepath}:{mtime}"
    return hashlib.sha256(key.encode()).hexdigest()[:12]


def _preview_status_key(filepath: str, job_id: str) -> str:
    return f"{job_id}:{_preview_cache_key(filepath)}"


def _audio_transcode_status_key(
    filepath: str, job_id: str, audio_stream_index: int
) -> str:
    """Status key for audio-only transcode - distinct from master preview key."""
    return f"{job_id}:{_preview_cache_key(filepath)}:srcaudio{audio_stream_index}"


def _compact_process_error(stderr: str, stdout: str) -> str:
    merged = "\n".join(
        part for part in ((stderr or ""), (stdout or "")) if part
    ).strip()
    if not merged:
        return "no stderr/stdout output from ffmpeg"

    lines = [line.strip() for line in merged.splitlines() if line.strip()]

    # Drop ffmpeg -stats progress spam to keep actual warnings/errors visible.
    meaningful = [
        line
        for line in lines
        if not _FFMPEG_PROGRESS_RE.match(line)
        and "bitrate=" not in line
        and "speed=" not in line
        and "elapsed=" not in line
    ]

    if meaningful:
        return " | ".join(meaningful[-6:])[-1200:]
    return merged[-1200:]


def _seconds_from_ffmpeg_time(line: str) -> float | None:
    match = _FFMPEG_TIME_RE.search(line)
    if not match:
        return None
    hours, minutes, seconds = match.groups()
    return int(hours) * 3600 + int(minutes) * 60 + float(seconds)


def _safe_remove_file(path: str) -> None:
    try:
        os.remove(path)
    except FileNotFoundError:
        return
    except OSError:
        return


def _close_pipe(pipe: object) -> None:
    close = getattr(pipe, "close", None)
    if callable(close):
        try:
            close()
        except OSError:
            pass


def _preview_file_path(filepath: str, job_id: str) -> str:
    suffix = _preview_cache_key(filepath)
    job_dir = os.path.join(CUTTER_JOBS_DIR, job_id)
    return os.path.join(job_dir, f"preview_{suffix}.mp4")


def _prune_job_activity_state(job_id: str, state: _JobActivityState) -> None:
    with _job_activity_guard:
        current = _job_activity.get(job_id)
        if current is not state:
            return
        if (
            state.active_operations == 0
            and not state.cancel_events
            and not state.processes
            and not state.deleting
        ):
            _job_activity.pop(job_id, None)


def _get_job_activity_state(
    job_id: str, create: bool = False
) -> _JobActivityState | None:
    with _job_activity_guard:
        state = _job_activity.get(job_id)
        if state is None and create:
            state = _JobActivityState()
            _job_activity[job_id] = state
        return state


def _begin_job_operation(
    job_id: str, cancel_event: threading.Event | None = None
) -> None:
    state = _get_job_activity_state(job_id, create=True)
    assert state is not None
    with state.condition:
        if state.deleting:
            raise RuntimeError(f"Job {job_id} is being deleted")
        state.active_operations += 1
        if cancel_event is not None:
            state.cancel_events.add(cancel_event)


def _end_job_operation(
    job_id: str, cancel_event: threading.Event | None = None
) -> None:
    state = _get_job_activity_state(job_id)
    if state is None:
        return
    with state.condition:
        if cancel_event is not None:
            state.cancel_events.discard(cancel_event)
        if state.active_operations > 0:
            state.active_operations -= 1
        state.condition.notify_all()
    _prune_job_activity_state(job_id, state)


def _register_job_process(job_id: str, proc: object) -> None:
    state = _get_job_activity_state(job_id, create=True)
    assert state is not None
    with state.condition:
        state.processes.add(proc)
        state.condition.notify_all()


def _unregister_job_process(job_id: str, proc: object) -> None:
    state = _get_job_activity_state(job_id)
    if state is None:
        return
    with state.condition:
        state.processes.discard(proc)
        state.condition.notify_all()
    _prune_job_activity_state(job_id, state)


def _stop_process(proc: object, kill: bool = False) -> None:
    poll = getattr(proc, "poll", None)
    if callable(poll):
        try:
            if poll() is not None:
                return
        except ProcessLookupError:
            return
        except Exception:
            logger.debug("Error polling process %s state", proc, exc_info=True)
    action = getattr(proc, "kill" if kill else "terminate", None)
    if callable(action):
        try:
            action()
        except ProcessLookupError:
            pass
        except Exception:
            logger.warning("Error stopping process %s", proc, exc_info=True)


def _wait_for_process_shutdown(proc: object, timeout: float) -> None:
    wait = getattr(proc, "wait", None)
    if callable(wait):
        try:
            wait(timeout=timeout)
        except ProcessLookupError:
            pass
        except Exception:
            logger.warning("Error waiting for process %s shutdown", proc, exc_info=True)


def _job_has_active_operations(job_id: str) -> bool:
    state = _get_job_activity_state(job_id)
    if state is None:
        return False
    with state.condition:
        return state.active_operations > 0 or bool(state.processes)


def _clear_job_runtime_state(job_id: str) -> None:
    with _job_activity_guard:
        _job_activity.pop(job_id, None)

    job_dir_prefix = os.path.normcase(os.path.join(CUTTER_JOBS_DIR, job_id) + os.sep)
    with _preview_build_lock_guard:
        stale_lock_keys = [
            key
            for key in _preview_build_locks
            if os.path.normcase(key).startswith(job_dir_prefix)
        ]
        for key in stale_lock_keys:
            _preview_build_locks.pop(key, None)

    status_prefix = f"{job_id}:"
    with _preview_status_guard:
        stale_keys = [key for key in _preview_status if key.startswith(status_prefix)]
        for key in stale_keys:
            _preview_status.pop(key, None)

    with _job_meta_lock_guard:
        _job_meta_locks.pop(job_id, None)


def _cancel_job_operations(job_id: str, timeout: float = _DELETE_WAIT_SECONDS) -> None:
    state = _get_job_activity_state(job_id)
    if state is None:
        return

    with state.condition:
        state.deleting = True
        cancel_events = list(state.cancel_events)
        processes = list(state.processes)
        state.condition.notify_all()

    for event in cancel_events:
        event.set()
    for proc in processes:
        _stop_process(proc)

    deadline = time.monotonic() + timeout
    while True:
        with state.condition:
            if state.active_operations == 0 and not state.processes:
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            state.condition.wait(timeout=min(0.25, remaining))

    with state.condition:
        processes = list(state.processes)

    for proc in processes:
        _stop_process(proc, kill=True)
        _wait_for_process_shutdown(proc, timeout=1.0)

    deadline = time.monotonic() + 2.0
    while True:
        with state.condition:
            if state.active_operations == 0 and not state.processes:
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RuntimeError(
                    f"Job {job_id} is still busy and could not be deleted"
                )
            state.condition.wait(timeout=min(0.25, remaining))


def _remove_tree_with_retries(job_dir: str) -> None:
    for attempt in range(_DELETE_RETRY_ATTEMPTS):
        try:
            shutil.rmtree(job_dir)
            return
        except FileNotFoundError:
            return
        except OSError as exc:
            if attempt == _DELETE_RETRY_ATTEMPTS - 1:
                raise RuntimeError(f"Failed to delete {job_dir}: {exc}") from exc
            time.sleep(_DELETE_RETRY_DELAY * (attempt + 1))


def get_or_transcode_preview(
    filepath: str,
    job_id: str,
) -> str:
    """Return path to a seekable transcoded master preview, creating it if needed.

    The master preview includes ALL audio tracks so that per-track remuxes
    can be created instantly without re-encoding.  Stored in the job directory
    so it gets cleaned up with the job.
    """
    cancel_event = threading.Event()
    _begin_job_operation(job_id, cancel_event)
    try:
        job_dir = os.path.join(CUTTER_JOBS_DIR, job_id)
        os.makedirs(job_dir, exist_ok=True)

        suffix = _preview_cache_key(filepath)
        status_key = _preview_status_key(filepath, job_id)
        preview_path = os.path.join(job_dir, f"preview_{suffix}.mp4")

        if os.path.isfile(preview_path):
            _set_preview_status(
                status_key,
                {
                    "state": "done",
                    "ready": True,
                    "percent": 100.0,
                    "eta_seconds": 0.0,
                    "elapsed_seconds": 0.0,
                    "message": "",
                    "updated_at": time.time(),
                },
            )
            return preview_path

        with _get_preview_build_lock(preview_path):
            if os.path.isfile(preview_path):
                return preview_path
            if cancel_event.is_set():
                raise RuntimeError(f"Preview transcode cancelled for job {job_id}")

            info = probe_file(filepath)
            has_video = info.get("video_codec") is not None
            duration = max(0.0, float(info.get("duration", 0.0) or 0.0))

            video_codec = str(info.get("video_codec") or "").lower()
            needs_video_reencode = (
                has_video and video_codec not in _BROWSER_VIDEO_CODECS
            )

            # Check if GPU encoder is actually available before adding HW decode args
            _uses_gpu = (
                needs_video_reencode and resolve_video_encoder("libx264") != "libx264"
            )

            cmd = ["ffmpeg", "-nostdin", "-loglevel", "warning", "-stats", "-y"]
            if _uses_gpu:
                cmd += get_hwaccel_input_args()
            cmd += ["-i", filepath]

            if has_video:
                cmd += ["-map", "0:v:0", "-map", "0:a?"]
                if video_codec in _BROWSER_VIDEO_CODECS:
                    cmd += ["-c:v", "copy"]
                else:
                    cmd += build_video_encode_args(
                        "libx264",
                        crf="23",
                        preset=_PREVIEW_X264_PRESET,
                        pix_fmt="yuv420p",
                    )
                    cmd += ["-threads", _PREVIEW_MAX_THREADS]
            else:
                cmd += ["-map", "0:a", "-vn"]

            audio_streams = info.get("audio_streams", [])
            for i, stream in enumerate(audio_streams):
                codec = stream.get("codec", "unknown").lower()
                if codec in _MP4_AUDIO_PASSTHROUGH:
                    cmd += [f"-c:a:{i}", "copy"]
                else:
                    cmd += [f"-c:a:{i}", "aac", f"-b:a:{i}", "192k"]
                    # AAC doesn't support height/object channels (e.g. 5.1.2
                    # Atmos layouts), so downmix to stereo when channels > 6.
                    channels = stream.get("channels", 0)
                    if channels > 6:
                        cmd += [f"-ac:a:{i}", "2"]

            if not audio_streams:
                audio_codec = info.get("audio_codec", "unknown").lower()
                if audio_codec in _MP4_AUDIO_PASSTHROUGH:
                    cmd += ["-c:a", "copy"]
                else:
                    cmd += ["-c:a", "aac", "-b:a", "192k"]

            tmp_path = f"{preview_path}.{uuid.uuid4().hex}.tmp"
            cmd += [
                "-sn",
                "-f",
                "mp4",
                "-movflags",
                "frag_keyframe+empty_moov+default_base_moof",
                tmp_path,
            ]

            start_ts = time.monotonic()
            _set_preview_status(
                status_key,
                {
                    "state": "running",
                    "ready": False,
                    "percent": 0.0,
                    "eta_seconds": None,
                    "elapsed_seconds": 0.0,
                    "message": "Starting preview transcode...",
                    "updated_at": time.time(),
                },
            )

            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                errors="replace",
            )
            _register_job_process(job_id, proc)

            stderr_lines: list[str] = []
            stdout_lines: list[str] = []

            try:
                while True:
                    if cancel_event.is_set() and proc.poll() is None:
                        proc.terminate()
                    line = proc.stderr.readline() if proc.stderr else ""
                    if not line:
                        if proc.poll() is not None:
                            break
                        continue
                    stderr_lines.append(line.rstrip())
                    out_seconds = _seconds_from_ffmpeg_time(line)
                    if out_seconds is None or duration <= 0:
                        continue
                    elapsed = max(0.001, time.monotonic() - start_ts)
                    speed = out_seconds / elapsed
                    progress_ratio = max(0.0, min(1.0, out_seconds / duration))

                    # ffmpeg can report media time at/near full duration before mux/finalize
                    # work is complete; keep ETA and percent conservative until done is real.
                    if progress_ratio >= 0.995:
                        eta_seconds = None
                        percent = 99.0
                        message = "Finalizing preview file"
                    else:
                        remaining = max(0.0, duration - out_seconds)
                        eta_seconds = remaining / speed if speed > 0 else None
                        percent = max(0.0, min(98.9, progress_ratio * 100.0))
                        message = "Transcoding preview"

                    _set_preview_status(
                        status_key,
                        {
                            "state": "running",
                            "ready": False,
                            "percent": percent,
                            "eta_seconds": eta_seconds,
                            "elapsed_seconds": elapsed,
                            "message": message,
                            "updated_at": time.time(),
                        },
                    )
                if proc.stderr:
                    remaining_stderr = proc.stderr.read()
                    if remaining_stderr:
                        stderr_lines.append(remaining_stderr.rstrip())
                if proc.stdout:
                    stdout_blob = proc.stdout.read()
                    if stdout_blob:
                        stdout_lines.append(stdout_blob.rstrip())
                proc.wait(timeout=600)
            except subprocess.TimeoutExpired as exc:
                proc.kill()
                _set_preview_status(
                    status_key,
                    {
                        "state": "error",
                        "ready": False,
                        "percent": 0.0,
                        "eta_seconds": None,
                        "elapsed_seconds": time.monotonic() - start_ts,
                        "message": f"Preview transcode timed out: {exc}",
                        "updated_at": time.time(),
                    },
                )
                _safe_remove_file(tmp_path)
                raise RuntimeError(f"Preview transcode timed out: {exc}") from exc
            finally:
                _unregister_job_process(job_id, proc)
                _close_pipe(proc.stdout)
                _close_pipe(proc.stderr)

            if cancel_event.is_set():
                _safe_remove_file(tmp_path)
                message = (
                    f"Preview transcode cancelled because job {job_id} is being deleted"
                )
                _set_preview_status(
                    status_key,
                    {
                        "state": "error",
                        "ready": False,
                        "percent": 0.0,
                        "eta_seconds": None,
                        "elapsed_seconds": time.monotonic() - start_ts,
                        "message": message,
                        "updated_at": time.time(),
                    },
                )
                raise RuntimeError(message)

            if proc.returncode != 0:
                _safe_remove_file(tmp_path)
                detail = _compact_process_error(
                    "\n".join(stderr_lines), "\n".join(stdout_lines)
                )
                logger.error(
                    "Preview transcode failed (exit %d): %s\nCommand: %s",
                    proc.returncode,
                    detail,
                    subprocess.list2cmdline(cmd),
                )
                message = f"Preview transcode failed (exit {proc.returncode}): {detail}"
                _set_preview_status(
                    status_key,
                    {
                        "state": "error",
                        "ready": False,
                        "percent": 0.0,
                        "eta_seconds": None,
                        "elapsed_seconds": time.monotonic() - start_ts,
                        "message": message,
                        "updated_at": time.time(),
                    },
                )
                raise RuntimeError(message)

            _set_preview_status(
                status_key,
                {
                    "state": "running",
                    "ready": False,
                    "percent": 99.5,
                    "eta_seconds": None,
                    "elapsed_seconds": time.monotonic() - start_ts,
                    "message": "Finalizing preview file",
                    "updated_at": time.time(),
                },
            )

            for attempt in range(5):
                try:
                    os.replace(tmp_path, preview_path)
                    _set_preview_status(
                        status_key,
                        {
                            "state": "done",
                            "ready": True,
                            "percent": 100.0,
                            "eta_seconds": 0.0,
                            "elapsed_seconds": time.monotonic() - start_ts,
                            "message": "",
                            "updated_at": time.time(),
                        },
                    )
                    return preview_path
                except PermissionError as exc:
                    if os.path.isfile(preview_path):
                        _safe_remove_file(tmp_path)
                        _set_preview_status(
                            status_key,
                            {
                                "state": "done",
                                "ready": True,
                                "percent": 100.0,
                                "eta_seconds": 0.0,
                                "elapsed_seconds": time.monotonic() - start_ts,
                                "message": "",
                                "updated_at": time.time(),
                            },
                        )
                        return preview_path
                    if attempt == 4:
                        _safe_remove_file(tmp_path)
                        _set_preview_status(
                            status_key,
                            {
                                "state": "error",
                                "ready": False,
                                "percent": 0.0,
                                "eta_seconds": None,
                                "elapsed_seconds": time.monotonic() - start_ts,
                                "message": f"Preview finalize failed for {preview_path}: {exc}",
                                "updated_at": time.time(),
                            },
                        )
                        raise RuntimeError(
                            f"Preview finalize failed for {preview_path}: {exc}"
                        ) from exc
                    time.sleep(0.1 * (attempt + 1))

        return preview_path
    finally:
        _end_job_operation(job_id, cancel_event)


def get_track_preview(
    master_path: str,
    audio_stream_index: int,
    filepath: str,
    job_id: str,
) -> str:
    """Fast stream-copy remux selecting a single audio track from the master preview.

    Returns a cached per-track file.  Since the master already contains
    browser-compatible codecs this is a pure remux (no re-encoding).
    """
    cancel_event = threading.Event()
    _begin_job_operation(job_id, cancel_event)
    try:
        suffix = _preview_cache_key(filepath)
        info = probe_file(filepath)
        rel = _audio_relative_index(info.get("audio_streams", []), audio_stream_index)
        job_dir = os.path.join(CUTTER_JOBS_DIR, job_id)
        os.makedirs(job_dir, exist_ok=True)
        track_path = os.path.join(
            job_dir, f"preview_{suffix}_trackabs{audio_stream_index}.mp4"
        )

        if os.path.isfile(track_path):
            return track_path

        with _get_preview_build_lock(track_path):
            # Avoid duplicate expensive remuxes when multiple browser range requests
            # arrive before the first remux has finished.
            if os.path.isfile(track_path):
                return track_path

            tmp_path = f"{track_path}.{uuid.uuid4().hex}.tmp.mp4"
            cmd = [
                "ffmpeg",
                "-loglevel",
                "warning",
                "-y",
                "-i",
                master_path,
                "-map",
                "0:v?",
                "-map",
                f"0:a:{rel}",
                "-c",
                "copy",
                "-movflags",
                "frag_keyframe+empty_moov",
                "-f",
                "mp4",
                tmp_path,
            ]

            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            _register_job_process(job_id, proc)
            try:
                monitor = threading.Thread(
                    target=_monitor_cancel, args=(proc, cancel_event), daemon=True
                )
                monitor.start()
                try:
                    _stdout_blob, stderr_blob = proc.communicate(timeout=300)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    _stdout_blob, stderr_blob = proc.communicate(timeout=10)
            finally:
                _unregister_job_process(job_id, proc)
                _close_pipe(proc.stdout)
                _close_pipe(proc.stderr)

            if cancel_event.is_set():
                _safe_remove_file(tmp_path)
                raise RuntimeError(
                    f"Track preview remux cancelled because job {job_id} is being deleted"
                )

            if proc.returncode != 0:
                _safe_remove_file(tmp_path)
                raise RuntimeError(
                    f"Track remux failed: {stderr_blob.decode(errors='replace')}"
                )

            for attempt in range(5):
                try:
                    os.replace(tmp_path, track_path)
                    return track_path
                except PermissionError as exc:
                    if os.path.isfile(track_path):
                        _safe_remove_file(tmp_path)
                        return track_path
                    if attempt == 4:
                        _safe_remove_file(tmp_path)
                        raise RuntimeError(
                            f"Track preview finalize failed for {track_path}: {exc}"
                        ) from exc
                    time.sleep(0.1 * (attempt + 1))

        return track_path
    finally:
        _end_job_operation(job_id, cancel_event)


def get_audio_track_preview(
    master_path: str,
    audio_stream_index: int,
    filepath: str,
    job_id: str,
) -> str:
    """Extract a single audio track from the master preview (no video).

    Returns a cached audio-only MP4 file.  Much faster than
    ``get_track_preview`` because it skips the multi-GB video stream copy.
    """
    cancel_event = threading.Event()
    _begin_job_operation(job_id, cancel_event)
    try:
        suffix = _preview_cache_key(filepath)
        info = probe_file(filepath)
        rel = _audio_relative_index(info.get("audio_streams", []), audio_stream_index)
        job_dir = os.path.join(CUTTER_JOBS_DIR, job_id)
        os.makedirs(job_dir, exist_ok=True)
        audio_path = os.path.join(
            job_dir, f"preview_{suffix}_audioabs{audio_stream_index}.mp4"
        )

        if os.path.isfile(audio_path):
            return audio_path

        with _get_preview_build_lock(audio_path):
            if os.path.isfile(audio_path):
                return audio_path

            tmp_path = f"{audio_path}.{uuid.uuid4().hex}.tmp.mp4"
            cmd = [
                "ffmpeg",
                "-loglevel",
                "warning",
                "-y",
                "-i",
                master_path,
                "-map",
                f"0:a:{rel}",
                "-vn",
                "-c",
                "copy",
                "-f",
                "mp4",
                "-movflags",
                "+faststart",
                tmp_path,
            ]

            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            _register_job_process(job_id, proc)
            try:
                monitor = threading.Thread(
                    target=_monitor_cancel, args=(proc, cancel_event), daemon=True
                )
                monitor.start()
                try:
                    _stdout_blob, stderr_blob = proc.communicate(timeout=120)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    _stdout_blob, stderr_blob = proc.communicate(timeout=10)
            finally:
                _unregister_job_process(job_id, proc)
                _close_pipe(proc.stdout)
                _close_pipe(proc.stderr)

            if cancel_event.is_set():
                _safe_remove_file(tmp_path)
                raise RuntimeError(
                    f"Audio track extraction cancelled because job {job_id} is being deleted"
                )

            if proc.returncode != 0:
                _safe_remove_file(tmp_path)
                raise RuntimeError(
                    f"Audio track extraction failed: {stderr_blob.decode(errors='replace')}"
                )

            for attempt in range(5):
                try:
                    os.replace(tmp_path, audio_path)
                    return audio_path
                except PermissionError as exc:
                    if os.path.isfile(audio_path):
                        _safe_remove_file(tmp_path)
                        return audio_path
                    if attempt == 4:
                        _safe_remove_file(tmp_path)
                        raise RuntimeError(
                            f"Audio track finalize failed for {audio_path}: {exc}"
                        ) from exc
                    time.sleep(0.1 * (attempt + 1))

        return audio_path
    finally:
        _end_job_operation(job_id, cancel_event)


def get_or_create_audio_master(
    filepath: str,
    job_id: str,
    cancel_event: threading.Event,
    status_key: str,
    start_ts: float,
    duration: float,
) -> tuple[str, bool]:
    """Extract all audio streams from source into a cached MKA file.

    Uses stream copy (no decode/encode) - pure I/O, much faster than
    transcoding.  The result is cached per source file in the job directory.
    Callers should NOT call ``_begin_job_operation`` - this function uses
    the caller's existing ``cancel_event``.

    Returns ``(audio_master_path, was_extracted)`` where *was_extracted*
    is ``True`` when the file was freshly created and ``False`` on cache hit.
    """
    suffix = _preview_cache_key(filepath)
    job_dir = os.path.join(CUTTER_JOBS_DIR, job_id)
    os.makedirs(job_dir, exist_ok=True)
    audio_master_path = os.path.join(job_dir, f"preview_{suffix}_audio_master.mka")

    if os.path.isfile(audio_master_path):
        return audio_master_path, False

    with _get_preview_build_lock(audio_master_path):
        if os.path.isfile(audio_master_path):
            return audio_master_path, False
        if cancel_event.is_set():
            raise RuntimeError(f"Audio master extraction cancelled for job {job_id}")

        tmp_path = f"{audio_master_path}.{uuid.uuid4().hex}.tmp.mka"
        cmd = [
            "ffmpeg",
            "-nostdin",
            "-loglevel",
            "warning",
            "-stats",
            "-y",
            "-i",
            filepath,
            "-map",
            "0:a",
            "-vn",
            "-c",
            "copy",
            "-f",
            "matroska",
            tmp_path,
        ]

        _set_preview_status(
            status_key,
            {
                "state": "running",
                "ready": False,
                "percent": 0.0,
                "eta_seconds": None,
                "elapsed_seconds": 0.0,
                "message": "Extracting audio streams...",
                "updated_at": time.time(),
            },
        )

        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            errors="replace",
        )
        _register_job_process(job_id, proc)

        stderr_lines: list[str] = []

        try:
            while True:
                if cancel_event.is_set() and proc.poll() is None:
                    proc.terminate()
                line = proc.stderr.readline() if proc.stderr else ""
                if not line:
                    if proc.poll() is not None:
                        break
                    continue
                stderr_lines.append(line.rstrip())
                out_seconds = _seconds_from_ffmpeg_time(line)
                if out_seconds is None or duration <= 0:
                    continue
                elapsed = max(0.001, time.monotonic() - start_ts)
                speed = out_seconds / elapsed
                progress_ratio = max(0.0, min(1.0, out_seconds / duration))
                # Extraction phase: 0% → 90%
                percent = max(0.0, min(89.9, progress_ratio * 90.0))
                remaining = max(0.0, duration - out_seconds)
                eta_seconds = remaining / speed if speed > 0 else None

                _set_preview_status(
                    status_key,
                    {
                        "state": "running",
                        "ready": False,
                        "percent": percent,
                        "eta_seconds": eta_seconds,
                        "elapsed_seconds": elapsed,
                        "message": "Extracting audio streams...",
                        "updated_at": time.time(),
                    },
                )
            if proc.stderr:
                remaining_stderr = proc.stderr.read()
                if remaining_stderr:
                    stderr_lines.append(remaining_stderr.rstrip())
            proc.wait(timeout=300)
        except subprocess.TimeoutExpired as exc:
            proc.kill()
            _safe_remove_file(tmp_path)
            message = f"Audio extraction timed out: {exc}"
            _set_preview_status(
                status_key,
                {
                    "state": "error",
                    "ready": False,
                    "percent": 0.0,
                    "eta_seconds": None,
                    "elapsed_seconds": time.monotonic() - start_ts,
                    "message": message,
                    "updated_at": time.time(),
                },
            )
            raise RuntimeError(message) from exc
        finally:
            _unregister_job_process(job_id, proc)
            _close_pipe(proc.stdout)
            _close_pipe(proc.stderr)

        if cancel_event.is_set():
            _safe_remove_file(tmp_path)
            message = (
                f"Audio extraction cancelled because job {job_id} is being deleted"
            )
            _set_preview_status(
                status_key,
                {
                    "state": "error",
                    "ready": False,
                    "percent": 0.0,
                    "eta_seconds": None,
                    "elapsed_seconds": time.monotonic() - start_ts,
                    "message": message,
                    "updated_at": time.time(),
                },
            )
            raise RuntimeError(message)

        if proc.returncode != 0:
            _safe_remove_file(tmp_path)
            detail = _compact_process_error("\n".join(stderr_lines), "")
            message = f"Audio extraction failed (exit {proc.returncode}): {detail}"
            logger.error(
                "Audio extraction failed (exit %d): %s\nCommand: %s",
                proc.returncode,
                detail,
                subprocess.list2cmdline(cmd),
            )
            _set_preview_status(
                status_key,
                {
                    "state": "error",
                    "ready": False,
                    "percent": 0.0,
                    "eta_seconds": None,
                    "elapsed_seconds": time.monotonic() - start_ts,
                    "message": message,
                    "updated_at": time.time(),
                },
            )
            raise RuntimeError(message)

        for attempt in range(5):
            try:
                os.replace(tmp_path, audio_master_path)
                break
            except PermissionError as exc:
                if os.path.isfile(audio_master_path):
                    _safe_remove_file(tmp_path)
                    break
                if attempt == 4:
                    _safe_remove_file(tmp_path)
                    message = (
                        f"Audio master finalize failed for {audio_master_path}: {exc}"
                    )
                    _set_preview_status(
                        status_key,
                        {
                            "state": "error",
                            "ready": False,
                            "percent": 0.0,
                            "eta_seconds": None,
                            "elapsed_seconds": time.monotonic() - start_ts,
                            "message": message,
                            "updated_at": time.time(),
                        },
                    )
                    raise RuntimeError(message) from exc
                time.sleep(0.1 * (attempt + 1))

        return audio_master_path, True


def transcode_audio_track_from_source(
    filepath: str,
    audio_stream_index: int,
    job_id: str,
) -> str:
    """Transcode a single audio track from the source file to AAC MP4.

    Unlike ``get_audio_track_preview`` (which extracts from a master preview),
    this works directly on the source file - no master preview needed.
    Returns the path to the cached audio-only MP4.
    """
    cancel_event = threading.Event()
    _begin_job_operation(job_id, cancel_event)
    try:
        info = probe_file(filepath)
        duration = max(0.0, float(info.get("duration", 0.0) or 0.0))
        audio_streams = info.get("audio_streams", [])
        rel = _audio_relative_index(audio_streams, audio_stream_index)

        # Find channel count for this stream
        channels = 0
        for s in audio_streams:
            if s.get("index") == audio_stream_index:
                channels = s.get("channels", 0)
                break

        suffix = _preview_cache_key(filepath)
        job_dir = os.path.join(CUTTER_JOBS_DIR, job_id)
        os.makedirs(job_dir, exist_ok=True)
        audio_path = os.path.join(
            job_dir, f"preview_{suffix}_srcaudio{audio_stream_index}.mp4"
        )
        status_key = _audio_transcode_status_key(filepath, job_id, audio_stream_index)

        if os.path.isfile(audio_path):
            _set_preview_status(
                status_key,
                {
                    "state": "done",
                    "ready": True,
                    "percent": 100.0,
                    "eta_seconds": 0.0,
                    "elapsed_seconds": 0.0,
                    "message": "",
                    "updated_at": time.time(),
                },
            )
            # Ensure metadata reflects the cached track (may be missing after
            # a crash or migration that left the file but not the metadata).
            try:
                with get_job_meta_lock(job_id):
                    meta = load_job_metadata(job_id)
                    if meta is not None:
                        tracks = meta.get("audio_transcoded_tracks", [])
                        if audio_stream_index not in tracks:
                            tracks.append(audio_stream_index)
                            meta["audio_transcoded_tracks"] = tracks
                            save_job_metadata(job_id, meta)
            except Exception:
                logger.debug(
                    "Could not update audio_transcoded_tracks for job %s",
                    job_id,
                    exc_info=True,
                )
            return audio_path

        with _get_preview_build_lock(audio_path):
            if os.path.isfile(audio_path):
                return audio_path
            if cancel_event.is_set():
                raise RuntimeError(f"Audio transcode cancelled for job {job_id}")

            # Assign start_ts BEFORE extraction so progress tracking works.
            start_ts = time.monotonic()

            # Step 1: Extract all audio streams into a cached intermediate file.
            # This reads the full source once (stream copy, no decode) and
            # produces a small MKA with all audio tracks.
            audio_master, extraction_needed = get_or_create_audio_master(
                filepath,
                job_id,
                cancel_event,
                status_key,
                start_ts,
                duration,
            )

            cmd = [
                "ffmpeg",
                "-nostdin",
                "-loglevel",
                "warning",
                "-stats",
                "-y",
                "-i",
                audio_master,
                "-map",
                f"0:a:{rel}",
                "-vn",
                "-c:a",
                "aac",
                "-b:a",
                "192k",
            ]
            if channels > 6:
                cmd += ["-ac", "2"]

            tmp_path = f"{audio_path}.{uuid.uuid4().hex}.tmp"
            cmd += ["-f", "mp4", "-movflags", "+faststart", tmp_path]

            # After extraction, set status for transcode phase.
            # When extraction ran, progress continues from 90%; on cache hit, starts at 0%.
            _set_preview_status(
                status_key,
                {
                    "state": "running",
                    "ready": False,
                    "percent": 90.0 if extraction_needed else 0.0,
                    "eta_seconds": None,
                    "elapsed_seconds": time.monotonic() - start_ts,
                    "message": "Transcoding audio track...",
                    "updated_at": time.time(),
                },
            )

            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                errors="replace",
            )
            _register_job_process(job_id, proc)

            stderr_lines: list[str] = []

            try:
                while True:
                    if cancel_event.is_set() and proc.poll() is None:
                        proc.terminate()
                    line = proc.stderr.readline() if proc.stderr else ""
                    if not line:
                        if proc.poll() is not None:
                            break
                        continue
                    stderr_lines.append(line.rstrip())
                    out_seconds = _seconds_from_ffmpeg_time(line)
                    if out_seconds is None or duration <= 0:
                        continue
                    elapsed = max(0.001, time.monotonic() - start_ts)
                    speed = out_seconds / elapsed
                    progress_ratio = max(0.0, min(1.0, out_seconds / duration))

                    # When extraction was needed, transcode phase is 90-100%.
                    # On cache hit, transcode phase is 0-100%.
                    if extraction_needed:
                        pct_lo, pct_hi = 90.0, 100.0
                    else:
                        pct_lo, pct_hi = 0.0, 100.0

                    if progress_ratio >= 0.995:
                        eta_seconds = None
                        percent = pct_hi - 0.1
                        message = "Finalizing audio file"
                    else:
                        remaining = max(0.0, duration - out_seconds)
                        eta_seconds = remaining / speed if speed > 0 else None
                        percent = max(
                            pct_lo,
                            min(
                                pct_hi - 0.1,
                                pct_lo + progress_ratio * (pct_hi - pct_lo),
                            ),
                        )
                        message = "Transcoding audio"

                    _set_preview_status(
                        status_key,
                        {
                            "state": "running",
                            "ready": False,
                            "percent": percent,
                            "eta_seconds": eta_seconds,
                            "elapsed_seconds": elapsed,
                            "message": message,
                            "updated_at": time.time(),
                        },
                    )
                if proc.stderr:
                    remaining_stderr = proc.stderr.read()
                    if remaining_stderr:
                        stderr_lines.append(remaining_stderr.rstrip())
                proc.wait(timeout=300)
            except subprocess.TimeoutExpired as exc:
                proc.kill()
                _set_preview_status(
                    status_key,
                    {
                        "state": "error",
                        "ready": False,
                        "percent": 0.0,
                        "eta_seconds": None,
                        "elapsed_seconds": time.monotonic() - start_ts,
                        "message": f"Audio transcode timed out: {exc}",
                        "updated_at": time.time(),
                    },
                )
                _safe_remove_file(tmp_path)
                raise RuntimeError(f"Audio transcode timed out: {exc}") from exc
            finally:
                _unregister_job_process(job_id, proc)
                _close_pipe(proc.stdout)
                _close_pipe(proc.stderr)

            if cancel_event.is_set():
                _safe_remove_file(tmp_path)
                message = (
                    f"Audio transcode cancelled because job {job_id} is being deleted"
                )
                _set_preview_status(
                    status_key,
                    {
                        "state": "error",
                        "ready": False,
                        "percent": 0.0,
                        "eta_seconds": None,
                        "elapsed_seconds": time.monotonic() - start_ts,
                        "message": message,
                        "updated_at": time.time(),
                    },
                )
                raise RuntimeError(message)

            if proc.returncode != 0:
                _safe_remove_file(tmp_path)
                detail = _compact_process_error("\n".join(stderr_lines), "")
                logger.error(
                    "Audio transcode failed (exit %d): %s\nCommand: %s",
                    proc.returncode,
                    detail,
                    subprocess.list2cmdline(cmd),
                )
                message = f"Audio transcode failed (exit {proc.returncode}): {detail}"
                _set_preview_status(
                    status_key,
                    {
                        "state": "error",
                        "ready": False,
                        "percent": 0.0,
                        "eta_seconds": None,
                        "elapsed_seconds": time.monotonic() - start_ts,
                        "message": message,
                        "updated_at": time.time(),
                    },
                )
                raise RuntimeError(message)

            for attempt in range(5):
                try:
                    os.replace(tmp_path, audio_path)
                    break
                except PermissionError as exc:
                    if os.path.isfile(audio_path):
                        _safe_remove_file(tmp_path)
                        break
                    if attempt == 4:
                        _safe_remove_file(tmp_path)
                        message = (
                            f"Audio transcode finalize failed for {audio_path}: {exc}"
                        )
                        _set_preview_status(
                            status_key,
                            {
                                "state": "error",
                                "ready": False,
                                "percent": 0.0,
                                "eta_seconds": None,
                                "elapsed_seconds": time.monotonic() - start_ts,
                                "message": message,
                                "updated_at": time.time(),
                            },
                        )
                        raise RuntimeError(message) from exc
                    time.sleep(0.1 * (attempt + 1))

            _set_preview_status(
                status_key,
                {
                    "state": "done",
                    "ready": True,
                    "percent": 100.0,
                    "eta_seconds": 0.0,
                    "elapsed_seconds": time.monotonic() - start_ts,
                    "message": "",
                    "updated_at": time.time(),
                },
            )

            # Record transcoded track in job metadata
            try:
                with get_job_meta_lock(job_id):
                    meta = load_job_metadata(job_id)
                    if meta is not None:
                        tracks = meta.get("audio_transcoded_tracks", [])
                        if audio_stream_index not in tracks:
                            tracks.append(audio_stream_index)
                            meta["audio_transcoded_tracks"] = tracks
                            save_job_metadata(job_id, meta)
            except Exception:
                logger.debug(
                    "Could not update audio_transcoded_tracks for job %s",
                    job_id,
                    exc_info=True,
                )

            return audio_path

        return audio_path
    finally:
        _end_job_operation(job_id, cancel_event)


def get_track_remux(
    filepath: str,
    audio_stream_index: int,
    job_id: str,
) -> str:
    """Stream-copy remux selecting a single audio track from the original file.

    Keeps the original container/extension for browser-compatible sources and
    caches the output per track to avoid repeated work.
    """
    cancel_event = threading.Event()
    _begin_job_operation(job_id, cancel_event)
    try:
        suffix = _preview_cache_key(filepath)
        info = probe_file(filepath)
        rel = _audio_relative_index(info.get("audio_streams", []), audio_stream_index)
        job_dir = os.path.join(CUTTER_JOBS_DIR, job_id)
        os.makedirs(job_dir, exist_ok=True)

        ext = os.path.splitext(filepath)[1].lower()
        force_format: str | None = None
        if not ext:
            ext = ".mp4"
            force_format = "mp4"

        track_path = os.path.join(
            job_dir, f"preview_{suffix}_trackabs{audio_stream_index}{ext}"
        )

        if os.path.isfile(track_path):
            return track_path

        with _get_preview_build_lock(track_path):
            if os.path.isfile(track_path):
                return track_path

            tmp_path = f"{track_path}.{uuid.uuid4().hex}.tmp{ext}"
            cmd = [
                "ffmpeg",
                "-loglevel",
                "warning",
                "-y",
                "-i",
                filepath,
                "-map",
                "0:v?",
                "-map",
                f"0:a:{rel}",
                "-c",
                "copy",
                "-sn",
            ]
            if ext in {".mp4", ".m4a", ".m4v", ".mov"}:
                cmd += ["-movflags", "+faststart"]
            if force_format:
                cmd += ["-f", force_format]
            cmd.append(tmp_path)

            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            _register_job_process(job_id, proc)
            try:
                monitor = threading.Thread(
                    target=_monitor_cancel, args=(proc, cancel_event), daemon=True
                )
                monitor.start()
                try:
                    _stdout_blob, stderr_blob = proc.communicate(timeout=300)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    _stdout_blob, stderr_blob = proc.communicate(timeout=10)
            finally:
                _unregister_job_process(job_id, proc)
                _close_pipe(proc.stdout)
                _close_pipe(proc.stderr)

            if cancel_event.is_set():
                _safe_remove_file(tmp_path)
                raise RuntimeError(
                    f"Track remux cancelled because job {job_id} is being deleted"
                )

            if proc.returncode != 0:
                _safe_remove_file(tmp_path)
                raise RuntimeError(
                    f"Track remux failed: {stderr_blob.decode(errors='replace')}"
                )

            for attempt in range(5):
                try:
                    os.replace(tmp_path, track_path)
                    return track_path
                except PermissionError as exc:
                    if os.path.isfile(track_path):
                        _safe_remove_file(tmp_path)
                        return track_path
                    if attempt == 4:
                        _safe_remove_file(tmp_path)
                        raise RuntimeError(
                            f"Track remux finalize failed for {track_path}: {exc}"
                        ) from exc
                    time.sleep(0.1 * (attempt + 1))

        return track_path
    finally:
        _end_job_operation(job_id, cancel_event)


# Track in-progress background transcodes to avoid duplicates
_transcode_locks: dict[str, threading.Event] = {}
_transcode_lock_guard = threading.Lock()
_preview_build_locks: dict[str, threading.Lock] = {}
_preview_build_lock_guard = threading.Lock()
_preview_status: dict[str, dict] = {}
_preview_status_guard = threading.Lock()
_job_activity: dict[str, _JobActivityState] = {}
_job_activity_guard = threading.Lock()
_job_meta_locks: dict[str, threading.Lock] = {}
_job_meta_lock_guard = threading.Lock()
_transcode_semaphore = threading.Semaphore(3)


def get_job_meta_lock(job_id: str) -> threading.Lock:
    """Get or create a per-job lock for metadata access."""
    with _job_meta_lock_guard:
        return _job_meta_locks.setdefault(job_id, threading.Lock())


def _derive_job_status(meta: dict) -> str:
    """Derive the job ``status`` from independent transcode flags.

    Uses ``full_transcode_active`` and ``audio_transcode_active`` booleans
    so concurrent operations don't clobber each other's state.
    """
    if meta.get("full_transcode_active"):
        return "full_transcoding"
    if meta.get("audio_transcode_active"):
        return "audio_transcoding"
    base = meta.get("status", "ready")
    # Don't return a stale transcoding status when neither flag is set
    if base in ("full_transcoding", "audio_transcoding"):
        return "ready"
    return base


def _set_preview_status(status_key: str, payload: dict) -> None:
    with _preview_status_guard:
        current = _preview_status.get(status_key, {})
        current.update(payload)
        _preview_status[status_key] = current


def get_preview_status(filepath: str, job_id: str) -> dict:
    status_key = _preview_status_key(filepath, job_id)
    with _preview_status_guard:
        status = dict(_preview_status.get(status_key, {}))

    ready_path = get_preview_path_if_ready(filepath, job_id)
    if ready_path:
        status.update(
            {
                "state": "done",
                "ready": True,
                "percent": 100.0,
                "eta_seconds": 0.0,
                "message": "",
                "updated_at": time.time(),
            }
        )
    else:
        status.setdefault("state", "idle")
        status.setdefault("ready", False)
        status.setdefault("percent", 0.0)
        status.setdefault("eta_seconds", None)
        status.setdefault("elapsed_seconds", 0.0)
        status.setdefault("message", "")
        status.setdefault("updated_at", time.time())
    return status


def _get_preview_build_lock(preview_path: str) -> threading.Lock:
    """Return a stable per-preview lock to serialize transcode writes."""
    with _preview_build_lock_guard:
        lock = _preview_build_locks.get(preview_path)
        if lock is None:
            lock = threading.Lock()
            _preview_build_locks[preview_path] = lock
        return lock


def start_background_transcode(
    filepath: str,
    job_id: str,
) -> None:
    """Kick off a background transcode so the master preview is ready for seeking."""
    preview_path = _preview_file_path(filepath, job_id)

    # Already done
    if os.path.isfile(preview_path):
        meta = load_job_metadata(job_id)
        if meta and not meta.get("preview_transcoded"):
            meta["preview_transcoded"] = True
            meta.pop("transcode_error", None)
            save_job_metadata(job_id, meta)
        return

    with _transcode_lock_guard:
        if preview_path in _transcode_locks:
            return  # Already in progress
        event = threading.Event()
        _transcode_locks[preview_path] = event

    status_key = _preview_status_key(filepath, job_id)
    _set_preview_status(
        status_key,
        {
            "state": "running",
            "ready": False,
            "percent": 0.0,
            "eta_seconds": None,
            "elapsed_seconds": 0.0,
            "message": "Queued for preview transcode",
            "updated_at": time.time(),
        },
    )

    # Mark job as transcoding while the preview is being built
    with get_job_meta_lock(job_id):
        _jmeta = load_job_metadata(job_id)
        if _jmeta:
            _jmeta["full_transcode_active"] = True
            _jmeta["preview_transcoded"] = False
            _jmeta.pop("transcode_error", None)
            _jmeta["status"] = _derive_job_status(_jmeta)
            save_job_metadata(job_id, _jmeta)

    def _run():
        _transcode_semaphore.acquire()
        try:
            get_or_transcode_preview(filepath, job_id)
            # Transcode succeeded - clear active flag
            with get_job_meta_lock(job_id):
                _meta = load_job_metadata(job_id)
                if _meta:
                    _meta["full_transcode_active"] = False
                    _meta["preview_transcoded"] = True
                    _meta.pop("transcode_error", None)
                    _meta["status"] = _derive_job_status(_meta)
                    save_job_metadata(job_id, _meta)
        except Exception as exc:
            _set_preview_status(
                status_key,
                {
                    "state": "error",
                    "ready": False,
                    "percent": 0.0,
                    "eta_seconds": None,
                    "message": str(exc),
                    "updated_at": time.time(),
                },
            )
            logger.exception("Background preview transcode failed")
            # Clear active flag but record the error for the UI
            with get_job_meta_lock(job_id):
                _meta = load_job_metadata(job_id)
                if _meta:
                    _meta["full_transcode_active"] = False
                    _meta["preview_transcoded"] = False
                    _meta["transcode_error"] = str(exc)
                    _meta["status"] = _derive_job_status(_meta)
                    save_job_metadata(job_id, _meta)
        finally:
            _transcode_semaphore.release()
            event.set()
            with _transcode_lock_guard:
                _transcode_locks.pop(preview_path, None)

    threading.Thread(target=_run, daemon=True).start()


def _audio_transcode_file_path(
    filepath: str, job_id: str, audio_stream_index: int
) -> str:
    suffix = _preview_cache_key(filepath)
    job_dir = os.path.join(CUTTER_JOBS_DIR, job_id)
    return os.path.join(job_dir, f"preview_{suffix}_srcaudio{audio_stream_index}.mp4")


def start_background_audio_transcode(
    filepath: str,
    audio_stream_index: int,
    job_id: str,
) -> None:
    """Kick off a background audio-only transcode for a single track."""
    audio_path = _audio_transcode_file_path(filepath, job_id, audio_stream_index)

    if os.path.isfile(audio_path):
        # Ensure metadata reflects the cached track (may be missing after
        # a restart or migration that left the file but not the metadata).
        try:
            with get_job_meta_lock(job_id):
                meta = load_job_metadata(job_id)
                if meta is not None:
                    tracks = meta.get("audio_transcoded_tracks", [])
                    if audio_stream_index not in tracks:
                        tracks.append(audio_stream_index)
                        meta["audio_transcoded_tracks"] = tracks
                    meta["audio_transcode_active"] = False
                    meta.pop("transcode_error", None)
                    meta["status"] = _derive_job_status(meta)
                    save_job_metadata(job_id, meta)
        except Exception:
            logger.debug(
                "Could not update metadata for cached audio track in job %s",
                job_id,
                exc_info=True,
            )
        return

    with _transcode_lock_guard:
        if audio_path in _transcode_locks:
            return  # Already in progress
        event = threading.Event()
        _transcode_locks[audio_path] = event

    status_key = _audio_transcode_status_key(filepath, job_id, audio_stream_index)
    _set_preview_status(
        status_key,
        {
            "state": "running",
            "ready": False,
            "percent": 0.0,
            "eta_seconds": None,
            "elapsed_seconds": 0.0,
            "message": "Queued for audio transcode",
            "updated_at": time.time(),
        },
    )

    # Mark job as transcoding while audio is being built
    with get_job_meta_lock(job_id):
        _jmeta = load_job_metadata(job_id)
        if _jmeta:
            _jmeta["audio_transcode_active"] = True
            _jmeta.pop("transcode_error", None)
            _jmeta["status"] = _derive_job_status(_jmeta)
            save_job_metadata(job_id, _jmeta)

    def _run():
        _transcode_semaphore.acquire()
        try:
            transcode_audio_track_from_source(filepath, audio_stream_index, job_id)
            # Clear active flag on success
            with get_job_meta_lock(job_id):
                _meta = load_job_metadata(job_id)
                if _meta:
                    _meta["audio_transcode_active"] = False
                    _meta.pop("transcode_error", None)
                    _meta["status"] = _derive_job_status(_meta)
                    save_job_metadata(job_id, _meta)
        except Exception as exc:
            _set_preview_status(
                status_key,
                {
                    "state": "error",
                    "ready": False,
                    "percent": 0.0,
                    "eta_seconds": None,
                    "elapsed_seconds": 0.0,
                    "message": str(exc),
                    "updated_at": time.time(),
                },
            )
            logger.exception("Background audio transcode failed")
            # Clear active flag but record the error
            with get_job_meta_lock(job_id):
                _meta = load_job_metadata(job_id)
                if _meta:
                    _meta["audio_transcode_active"] = False
                    _meta["transcode_error"] = str(exc)
                    _meta["status"] = _derive_job_status(_meta)
                    save_job_metadata(job_id, _meta)
        finally:
            _transcode_semaphore.release()
            event.set()
            with _transcode_lock_guard:
                _transcode_locks.pop(audio_path, None)

    threading.Thread(target=_run, daemon=True).start()


def get_audio_transcode_status(
    filepath: str, job_id: str, audio_stream_index: int
) -> dict:
    """Return transcode status for a specific audio track from source."""
    status_key = _audio_transcode_status_key(filepath, job_id, audio_stream_index)
    with _preview_status_guard:
        status = dict(_preview_status.get(status_key, {}))

    # Check if the output file already exists (done)
    audio_path = _audio_transcode_file_path(filepath, job_id, audio_stream_index)
    if os.path.isfile(audio_path):
        status.update(
            {
                "state": "done",
                "ready": True,
                "percent": 100.0,
                "eta_seconds": 0.0,
                "elapsed_seconds": status.get("elapsed_seconds", 0.0),
                "message": "",
                "updated_at": time.time(),
            }
        )
    else:
        status.setdefault("state", "idle")
        status.setdefault("ready", False)
        status.setdefault("percent", 0.0)
        status.setdefault("eta_seconds", None)
        status.setdefault("elapsed_seconds", 0.0)
        status.setdefault("message", "")
        status.setdefault("updated_at", time.time())
    return status


def wait_for_audio_transcode(
    filepath: str, job_id: str, audio_stream_index: int, timeout: float = 120
) -> str | None:
    """Wait for a background audio transcode to finish. Returns path or None."""
    audio_path = _audio_transcode_file_path(filepath, job_id, audio_stream_index)

    with _transcode_lock_guard:
        event = _transcode_locks.get(audio_path)

    if event:
        event.wait(timeout=timeout)

    return audio_path if os.path.isfile(audio_path) else None


def get_preview_path_if_ready(
    filepath: str,
    job_id: str,
) -> str | None:
    """Return the master preview file path if it exists, or None."""
    preview_path = _preview_file_path(filepath, job_id)
    return preview_path if os.path.isfile(preview_path) else None


def cut_file(
    filepath: str,
    in_point: float,
    out_point: float,
    output_path: str,
    stream_copy: bool,
    codec: str | None,
    audio_tracks: list[dict] | None,
    container: str | None,
    progress_cb: Callable[[str], None],
    keep_quality: bool = False,
    source_video_bitrate: int | None = None,
    source_audio_bitrates: dict[int, int] | None = None,
    audio_streams: list[dict] | None = None,
    audio_stream_index: int | None = None,
    audio_codec: str | None = None,
    job_id: str | None = None,
    cancel_event: threading.Event | None = None,
) -> str:
    """Cut a segment from a media file using ffmpeg.

    Args:
        filepath: Source file path.
        in_point: Start time in seconds.
        out_point: End time in seconds.
        output_path: Desired output file path.
        stream_copy: If True, use -c copy (no re-encoding).
        codec: Target codec name (video codec for video, audio codec for audio-only).
        audio_tracks: Per-track audio output settings. If None, uses legacy behavior.
        container: Target container format (used for output extension).
        progress_cb: Callback for progress messages.
        keep_quality: Preserve source bitrate when re-encoding where available.
        source_video_bitrate: Optional source video bitrate from ffprobe.
        source_audio_bitrates: Optional map of source audio stream index -> bitrate.
        audio_streams: Optional source audio stream list from ffprobe.
        audio_stream_index: Absolute ffprobe audio stream index to map.
        audio_codec: Legacy single audio codec for video re-encode path.
        job_id: Optional cutter job id for cancellation/cleanup tracking.
        cancel_event: Optional event used to cancel long-running ffmpeg tasks.

    Returns:
        The final output file path (may differ from output_path if collision).
    """
    # FLAC stream-copy frequently preserves stale container duration metadata.
    # Re-encoding flac->flac avoids "full-length" phantom tails in output.
    ext = os.path.splitext(filepath)[1].lower()
    if stream_copy and ext == ".flac":
        stream_copy = False
        codec = "flac"
        if not container:
            container = "flac"
        if audio_tracks:
            audio_tracks = [
                (
                    {**track, "mode": "reencode", "codec": "flac"}
                    if track.get("mode") == "passthru"
                    else track
                )
                for track in audio_tracks
            ]

    output_path = collision_safe_path(output_path)
    duration = out_point - in_point
    _gpu_encoder_name: str | None = None

    if stream_copy:
        # -ss before -i: fast demuxer-level seek (keyframe-granularity, fine for copy)
        cmd = [
            "ffmpeg",
            "-nostdin",
            "-loglevel",
            "warning",
            "-stats",
            "-ss",
            str(in_point),
            "-t",
            str(duration),
            "-i",
            filepath,
        ]
    else:
        # -ss after -i: decode-level seek (frame-accurate, avoids black frames /
        # distortion at the start when re-encoding)
        # Only add HW decode args when a GPU encoder will actually be used;
        # forcing HW decode with a CPU encoder can cause ffmpeg failures.
        _uses_gpu_encoder = False
        if codec:
            _base_enc = _CODEC_TO_ENCODER.get(codec, codec)
            if _base_enc in _VIDEO_ENCODERS:
                _resolved = resolve_video_encoder(_base_enc)
                if _resolved != _base_enc:
                    _uses_gpu_encoder = True
                    _gpu_encoder_name = _resolved
        cmd = ["ffmpeg", "-nostdin", "-loglevel", "warning", "-stats"]
        if _uses_gpu_encoder:
            cmd += get_hwaccel_input_args()
        cmd += [
            "-i",
            filepath,
            "-ss",
            str(in_point),
            "-t",
            str(duration),
        ]

    included_tracks: list[dict] = []
    if audio_tracks is not None:
        cmd += ["-map", "0:v?"]

        included_tracks = [
            track for track in audio_tracks if track.get("mode") != "remove"
        ]
        probe_streams = audio_streams or []

        for track in included_tracks:
            rel_idx = _audio_relative_index(probe_streams, int(track["index"]))
            cmd += ["-map", f"0:a:{rel_idx}"]
    elif audio_stream_index is not None:
        rel_idx = _audio_relative_index(
            audio_streams or probe_file(filepath).get("audio_streams", []),
            audio_stream_index,
        )
        cmd += ["-map", "0:v?", "-map", f"0:a:{rel_idx}"]

    # Validate codec/container against allowlists
    _valid_codecs = set(_CODEC_TO_ENCODER.keys()) | _VIDEO_ENCODERS
    if codec and codec not in _valid_codecs:
        raise ValueError(f"Invalid codec: '{codec}'. Allowed: {sorted(_valid_codecs)}")
    if audio_tracks is None and audio_codec and audio_codec not in _CODEC_TO_ENCODER:
        raise ValueError(
            f"Invalid audio codec: '{audio_codec}'. Allowed: {sorted(_CODEC_TO_ENCODER.keys())}"
        )
    if container and container not in _VALID_CONTAINERS:
        raise ValueError(
            f"Invalid container: '{container}'. Allowed: {sorted(_VALID_CONTAINERS)}"
        )

    if audio_tracks is not None:
        if stream_copy:
            cmd += ["-c:v", "copy"]
        elif codec:
            encoder = _CODEC_TO_ENCODER.get(codec, codec)
            if encoder in _VIDEO_ENCODERS:
                bitrate_str = (
                    str(source_video_bitrate)
                    if keep_quality
                    and source_video_bitrate
                    and source_video_bitrate > 0
                    else None
                )
                cmd += build_video_encode_args(encoder, bitrate=bitrate_str)

        bitrates = source_audio_bitrates or {}
        for out_idx, track in enumerate(included_tracks):
            mode = track.get("mode")
            if mode == "passthru":
                cmd += [f"-c:a:{out_idx}", "copy"]
            elif mode == "reencode":
                raw_codec = str(track.get("codec") or "aac")
                if raw_codec not in _CODEC_TO_ENCODER:
                    raise ValueError(
                        f"Invalid audio track codec: '{raw_codec}'. "
                        f"Allowed: {sorted(_CODEC_TO_ENCODER.keys())}"
                    )
                enc = _CODEC_TO_ENCODER[raw_codec]
                cmd += [f"-c:a:{out_idx}", enc]
                # libopus/libvorbis reject 5.1(side); remap to standard 5.1
                if enc in ("libopus", "libvorbis"):
                    cmd += [
                        f"-filter:a:{out_idx}",
                        "aformat=channel_layouts=7.1|5.1|stereo|mono",
                    ]
                if keep_quality:
                    br = int(bitrates.get(int(track["index"]), 0) or 0)
                    if br > 0:
                        cmd += [f"-b:a:{out_idx}", str(br)]
    else:
        if stream_copy:
            cmd += ["-c", "copy"]
        else:
            if codec:
                encoder = _CODEC_TO_ENCODER.get(codec, codec)
                if encoder in _VIDEO_ENCODERS:
                    cmd += build_video_encode_args(encoder)
                    # Audio codec for video re-encode: explicit or copy
                    if audio_codec:
                        a_enc = _CODEC_TO_ENCODER.get(audio_codec, audio_codec)
                        cmd += ["-c:a", a_enc]
                        if a_enc in ("libopus", "libvorbis"):
                            cmd += [
                                "-af",
                                "aformat=channel_layouts=7.1|5.1|stereo|mono",
                            ]
                    else:
                        cmd += ["-c:a", "copy"]
                else:
                    cmd += ["-c:a", encoder]
                    if encoder in ("libopus", "libvorbis"):
                        cmd += ["-af", "aformat=channel_layouts=7.1|5.1|stereo|mono"]

    # Reset timestamps to zero so the output container reports the correct
    # trimmed duration.  Without this, MOV (and sometimes MP4) retain the
    # original PTS offsets, making the file appear to have the full source
    # length even though only the selected segment was copied.
    if stream_copy:
        cmd += ["-avoid_negative_ts", "make_zero"]

    if container:
        ffmpeg_fmt = _CONTAINER_TO_FFMPEG_FORMAT.get(container, container)
        cmd += ["-f", ffmpeg_fmt]
        # Move moov atom to the front for fast playback start in MP4/MOV
        if container in {"mp4", "m4a", "mov"}:
            cmd += ["-movflags", "+faststart"]

    cmd += ["-y", output_path]

    progress_cb(
        f"Cutting {os.path.basename(filepath)} [{in_point:.2f}s - {out_point:.2f}s]"
    )

    if job_id is not None:
        _begin_job_operation(job_id, cancel_event)

    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    if job_id is not None:
        _register_job_process(job_id, proc)

    _cleaned_up = False
    try:
        time_pattern = re.compile(r"time=(\d+):(\d+):(\d+)\.(\d+)")
        stderr_lines: list[str] = []
        _seen_warnings: set[str] = set()

        stderr_iter = iter(proc.stderr.readline, "") if proc.stderr else iter([])
        for line in stderr_iter:
            if cancel_event and cancel_event.is_set():
                proc.terminate()
                proc.wait(timeout=10)
                if os.path.isfile(output_path):
                    _safe_remove_file(output_path)
                raise RuntimeError(
                    "Cut cancelled because job was deleted or client disconnected"
                )

            match = time_pattern.search(line)
            if match:
                h, m, s, cs = match.groups()
                current = int(h) * 3600 + int(m) * 60 + int(s) + int(cs) / 100
                if duration > 0:
                    pct = min(100.0, (current / duration) * 100)
                    progress_cb(f"Progress: {pct:.1f}%")
            else:
                stripped = line.strip()
                if stripped:
                    stderr_lines.append(stripped)
                    # Deduplicate repetitive warnings (e.g. per-frame
                    # "Non-monotonic DTS" messages) - show only the first
                    # occurrence to avoid flooding the log.
                    # Strip varying numeric values to normalise the key.
                    dedup_key = re.sub(r"\d+", "#", stripped)
                    if dedup_key not in _seen_warnings:
                        _seen_warnings.add(dedup_key)
                        progress_cb(f"[ffmpeg] {stripped}")

        try:
            proc.wait(timeout=3600)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)
            _safe_remove_file(output_path)
            raise RuntimeError("ffmpeg cut timed out after 1 hour")
        if proc.returncode != 0:
            detail = "; ".join(stderr_lines[-5:]) if stderr_lines else "no details"
            _safe_remove_file(output_path)

            # If a GPU encoder failed, blacklist it and retry with CPU
            if _gpu_encoder_name:
                blacklist_encoder(_gpu_encoder_name)
                progress_cb(
                    f"GPU encoder {_gpu_encoder_name} failed - retrying with CPU"
                )
                # Clean up before recursive retry; set flag so finally doesn't repeat
                _cleaned_up = True
                if job_id is not None:
                    _unregister_job_process(job_id, proc)
                    _end_job_operation(job_id, cancel_event)
                _close_pipe(proc.stdout)
                _close_pipe(proc.stderr)
                return cut_file(
                    filepath=filepath,
                    in_point=in_point,
                    out_point=out_point,
                    output_path=output_path,
                    stream_copy=stream_copy,
                    codec=codec,
                    audio_tracks=audio_tracks,
                    container=container,
                    progress_cb=progress_cb,
                    keep_quality=keep_quality,
                    source_video_bitrate=source_video_bitrate,
                    source_audio_bitrates=source_audio_bitrates,
                    audio_streams=audio_streams,
                    audio_stream_index=audio_stream_index,
                    audio_codec=audio_codec,
                    job_id=job_id,
                    cancel_event=cancel_event,
                )

            raise RuntimeError(f"ffmpeg cut failed (exit {proc.returncode}): {detail}")

        progress_cb(f"Saved {os.path.basename(output_path)}")
        return output_path
    finally:
        if not _cleaned_up:
            if job_id is not None:
                _unregister_job_process(job_id, proc)
                _end_job_operation(job_id, cancel_event)
            _close_pipe(proc.stdout)
            _close_pipe(proc.stderr)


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


_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


def create_job(
    source: str,
    original_path: str,
    original_name: str,
    initial_status: str = "ready",
    base: str = "",
) -> str:
    """Create a new job directory structure and return the job_id."""
    job_id = str(uuid.uuid4())
    job_dir = os.path.join(CUTTER_JOBS_DIR, job_id)
    os.makedirs(os.path.join(job_dir, "input"), exist_ok=True)
    os.makedirs(os.path.join(job_dir, "output"), exist_ok=True)

    metadata = {
        "schema_version": 2,
        "job_id": job_id,
        "source": source,
        "original_name": original_name,
        "original_path": original_path,
        "base": base,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "status": initial_status,
        "preview_transcoded": False,
        "audio_transcoded_tracks": [],
        "full_transcode_active": False,
        "audio_transcode_active": False,
        "browser_ready": False,
        "cut_settings": None,
        "output_files": [],
    }
    save_job_metadata(job_id, metadata)
    return job_id


def get_job_dir(job_id: str) -> str:
    """Return validated job directory path. Raises ValueError if invalid."""
    if not _UUID_RE.match(job_id):
        raise ValueError(f"Invalid job_id format: {job_id}")
    job_dir = os.path.join(CUTTER_JOBS_DIR, job_id)
    if not os.path.isdir(job_dir):
        raise ValueError(f"Job not found: {job_id}")
    return job_dir


def save_job_metadata(job_id: str, metadata: dict) -> None:
    """Write job metadata to job.json atomically."""
    if not _UUID_RE.match(job_id):
        raise ValueError(f"Invalid job_id format: {job_id}")
    job_dir = os.path.join(CUTTER_JOBS_DIR, job_id)
    final_path = os.path.join(job_dir, "job.json")
    tmp_path = final_path + ".tmp"
    try:
        with open(tmp_path, "w") as f:
            json.dump(metadata, f, indent=2)
        os.replace(tmp_path, final_path)
    finally:
        if os.path.exists(tmp_path):
            _safe_remove_file(tmp_path)


def load_job_metadata(job_id: str) -> dict | None:
    """Read job metadata from job.json. Returns None if not found."""
    try:
        job_dir = get_job_dir(job_id)
    except ValueError:
        return None
    meta_path = os.path.join(job_dir, "job.json")
    if not os.path.isfile(meta_path):
        return None
    try:
        with open(meta_path) as f:
            return json.load(f)
    except json.JSONDecodeError:
        logger.warning("Ignoring malformed job metadata file: %s", meta_path)
        return None


def _resolve_job_source_path(meta: dict) -> str | None:
    source = meta.get("source")
    if source == "upload":
        job_id = meta.get("job_id", "")
        original_name = meta.get("original_name", "")
        if not job_id or not original_name:
            return None
        try:
            job_dir = get_job_dir(job_id)
        except ValueError:
            return None
        return os.path.join(job_dir, "input", original_name)

    if source == "server":
        base_label = meta.get("base", "")
        try:
            base_path = resolve_base(base_label)
        except ValueError:
            return None
        original_path = meta.get("original_path", "")
        if not original_path:
            return None
        if os.path.isabs(original_path):
            base_real = os.path.realpath(base_path)
            path_real = os.path.realpath(original_path)
            if path_real == base_real or path_real.startswith(base_real + os.sep):
                return path_real
            return None
        resolved = os.path.realpath(os.path.join(base_path, original_path))
        base_real = os.path.realpath(base_path)
        if resolved == base_real or resolved.startswith(base_real + os.sep):
            return resolved
        return None

    return None


def _infer_browser_ready(meta: dict) -> bool:
    source_path = _resolve_job_source_path(meta)
    if not source_path or not os.path.isfile(source_path):
        return False
    info = probe_file(source_path)
    return not needs_transcoding(info.get("audio_codec", "unknown"), source_path)


def list_jobs() -> list[dict]:
    """List all jobs sorted by created_at descending."""
    jobs = []
    if not os.path.isdir(CUTTER_JOBS_DIR):
        return jobs
    for name in os.listdir(CUTTER_JOBS_DIR):
        if not _UUID_RE.match(name):
            continue
        meta = load_job_metadata(name)
        if meta:
            if "browser_ready" not in meta:
                try:
                    meta["browser_ready"] = _infer_browser_ready(meta)
                    save_job_metadata(name, meta)
                except Exception:
                    logger.warning(
                        "Failed to infer browser_ready for job %s",
                        name,
                        exc_info=True,
                    )
                    meta["browser_ready"] = False
            jobs.append(meta)
    jobs.sort(key=lambda j: j.get("created_at", ""), reverse=True)
    return jobs


def _infer_base_label(meta: dict, default: str) -> str:
    """Try to infer the correct base label from original_path; fall back to *default*."""
    original_path = meta.get("original_path", "")
    if original_path and os.path.isabs(original_path):
        real_path = os.path.realpath(original_path)
        for label, base_path in BASE_PATH_LABELS.items():
            real_base = os.path.realpath(base_path)
            if real_path == real_base or real_path.startswith(real_base + os.sep):
                return label
    return default


def migrate_jobs() -> int:
    """Migrate all job.json files to the current schema. Returns count of migrated jobs."""
    if not os.path.isdir(CUTTER_JOBS_DIR):
        return 0

    default_base = next(iter(BASE_PATH_LABELS), "")
    migrated = 0

    for name in os.listdir(CUTTER_JOBS_DIR):
        if not _UUID_RE.match(name):
            continue
        meta = load_job_metadata(name)
        if not meta:
            continue

        version = meta.get("schema_version", 0)
        if version >= 2:
            continue

        # --- v0 -> v1: add "base" field ---
        if version < 1 and not meta.get("base"):
            meta["base"] = _infer_base_label(meta, default_base)

        # --- v1 -> v2: rename "transcoding" status to "full_transcoding" ---
        if meta.get("status") == "transcoding":
            meta["status"] = "full_transcoding"

        # Add independent transcode flags
        meta.setdefault("full_transcode_active", False)
        meta.setdefault("audio_transcode_active", False)
        # On startup no transcodes are running; clear stale statuses
        if meta.get("status") in ("full_transcoding", "audio_transcoding"):
            meta["status"] = "ready"

        meta["schema_version"] = 2
        # Ensure schema_version appears first in the JSON output
        meta = {"schema_version": meta.pop("schema_version"), **meta}

        try:
            save_job_metadata(name, meta)
            migrated += 1
            logger.debug("Migrated job %s to schema v%d", name, meta["schema_version"])
        except OSError:
            logger.warning(
                "Failed to write migrated metadata for job %s", name, exc_info=True
            )

    if migrated:
        logger.info("Migrated %d cutter job(s) to current schema", migrated)
    return migrated


def delete_job(job_id: str) -> None:
    """Delete a job and all its files."""
    job_dir = get_job_dir(job_id)
    _cancel_job_operations(job_id)
    _remove_tree_with_retries(job_dir)
    _clear_job_runtime_state(job_id)


def cleanup_old_jobs() -> None:
    """Remove jobs older than CUTTER_JOB_TTL seconds."""
    if not os.path.isdir(CUTTER_JOBS_DIR):
        return
    now = datetime.now(timezone.utc)
    for name in os.listdir(CUTTER_JOBS_DIR):
        if not _UUID_RE.match(name):
            continue
        job_dir = os.path.join(CUTTER_JOBS_DIR, name)
        meta_path = os.path.join(job_dir, "job.json")
        try:
            if _job_has_active_operations(name):
                continue
            if os.path.isfile(meta_path):
                with open(meta_path) as f:
                    meta = json.load(f)
                created = datetime.fromisoformat(meta["created_at"])
                if (now - created).total_seconds() > CUTTER_JOB_TTL:
                    delete_job(name)
                    logger.info("Cleaned up expired job %s", name)
            else:
                # No metadata - check dir mtime
                mtime = datetime.fromtimestamp(
                    os.path.getmtime(job_dir), tz=timezone.utc
                )
                if (now - mtime).total_seconds() > CUTTER_JOB_TTL:
                    delete_job(name)
        except Exception:
            logger.warning("Error checking job %s for cleanup", name, exc_info=True)

    # Clean up stale in-memory state for job IDs that no longer have directories
    active_job_ids = set()
    if os.path.isdir(CUTTER_JOBS_DIR):
        for name in os.listdir(CUTTER_JOBS_DIR):
            if _UUID_RE.match(name):
                active_job_ids.add(name)

    with _preview_build_lock_guard:
        stale_keys = [
            key
            for key in _preview_build_locks
            if not any(
                os.path.normcase(key).startswith(
                    os.path.normcase(os.path.join(CUTTER_JOBS_DIR, jid) + os.sep)
                )
                for jid in active_job_ids
            )
        ]
        for key in stale_keys:
            _preview_build_locks.pop(key, None)

    with _preview_status_guard:
        stale_keys = [
            key
            for key in _preview_status
            if ":" in key and key.split(":", 1)[0] not in active_job_ids
        ]
        for key in stale_keys:
            _preview_status.pop(key, None)

    with _transcode_lock_guard:
        stale_keys = [
            key
            for key in _transcode_locks
            if not any(
                os.path.normcase(key).startswith(
                    os.path.normcase(os.path.join(CUTTER_JOBS_DIR, jid) + os.sep)
                )
                for jid in active_job_ids
            )
        ]
        for key in stale_keys:
            _transcode_locks.pop(key, None)

    with _job_meta_lock_guard:
        stale_keys = [jid for jid in _job_meta_locks if jid not in active_job_ids]
        for key in stale_keys:
            _job_meta_locks.pop(key, None)

    # Warn if in-memory state dictionaries are growing unexpectedly large
    _DICT_SIZE_WARN_THRESHOLD = 500
    for name, d in [
        ("_preview_build_locks", _preview_build_locks),
        ("_preview_status", _preview_status),
        ("_transcode_locks", _transcode_locks),
        ("_job_meta_locks", _job_meta_locks),
        ("_job_activity", _job_activity),
    ]:
        if len(d) > _DICT_SIZE_WARN_THRESHOLD:
            logger.warning(
                "Cutter runtime dict %s has %d entries (threshold %d) - "
                "possible memory leak",
                name,
                len(d),
                _DICT_SIZE_WARN_THRESHOLD,
            )


def encode_file_id(source: str, path: str, job_id: str = "", base: str = "") -> str:
    """URL-safe base64 encode of 'source|job_id|base|path|hmac_signature'."""
    from app.core.config import SECRET_KEY

    payload = f"{source}|{job_id}|{base}|{path}"
    sig = hmac.new(
        SECRET_KEY.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    raw = f"{payload}|{sig}"
    return base64.urlsafe_b64encode(raw.encode("utf-8")).decode("ascii")


def decode_file_id(file_id: str) -> tuple[str, str, str, str]:
    """Decode and verify a signed file_id. Returns (source, job_id, base, path).
    Raises ValueError on invalid/tampered input.

    Security note: This function performs NO path validation. Callers MUST
    validate the returned path against allowed base directories before use
    (e.g., via ``validate_path()``) to prevent directory traversal attacks.
    """
    from app.core.config import SECRET_KEY

    try:
        padding = 4 - len(file_id) % 4
        if padding != 4:
            file_id += "=" * padding
        decoded = base64.urlsafe_b64decode(file_id.encode("ascii")).decode("utf-8")
    except Exception as e:
        raise ValueError(f"Invalid file_id: {e}") from e

    # Split off HMAC signature (last pipe-separated segment, hex-only)
    last_pipe = decoded.rfind("|")
    if last_pipe == -1:
        raise ValueError("Invalid file_id format: no signature")

    payload = decoded[:last_pipe]
    provided_sig = decoded[last_pipe + 1 :]

    # Verify HMAC
    expected_sig = hmac.new(
        SECRET_KEY.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(provided_sig, expected_sig):
        raise ValueError("Invalid file_id: signature verification failed")

    # Parse payload: "source|job_id|base|path"
    parts = payload.split("|", 3)
    if len(parts) == 4:
        return parts[0], parts[1], parts[2], parts[3]
    raise ValueError("Invalid file_id format: expected 'source|job_id|base|path'")
