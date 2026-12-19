"""ffprobe/ffmpeg inspection: stream info, browser compatibility, ffmpeg build."""

import functools
import json
import logging
import os
import re
import shutil
import subprocess
import threading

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
_HDR_TRANSFERS = {"smpte2084", "arib-std-b67"}
# A source starting later than this plays direct on its raw timestamps while
# the cut, HLS, waveform and thumbnails count from the file start.
_START_TIME_TOLERANCE = 0.05
# How far before the probed end ffprobe starts reading packets to find the
# real end of a Matroska file.
_END_PROBE_WINDOW = 10.0
# ffprobe (seen with 9.1) sometimes prints no packets for -read_intervals
# while exiting 0; a retry reads them.
_END_PROBE_ATTEMPTS = 3
# Measured content lengths by (path, mtime, probed duration, start time):
# /cutter/probe and the HLS session both need it for the same file.
_content_duration_cache: dict[tuple, float] = {}
_content_duration_lock = threading.Lock()
_CONTENT_DURATION_CACHE_MAX = 256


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

    color_transfer = (video_stream.get("color_transfer") or "") if video_stream else ""
    color_primaries = (
        (video_stream.get("color_primaries") or "") if video_stream else ""
    )
    # HDR is decided by the transfer alone: SDR UHD masters use bt2020
    # primaries with an SDR transfer and must not be tone-mapped.
    is_hdr = color_transfer in _HDR_TRANSFERS
    try:
        start_time = float(fmt.get("start_time") or 0.0)
    except (TypeError, ValueError):
        start_time = 0.0

    info: dict = {
        "duration": float(fmt.get("duration", 0)),
        "video_codec": video_stream.get("codec_name") if video_stream else None,
        "video_pix_fmt": (video_stream.get("pix_fmt") or "") if video_stream else "",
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
        "color_transfer": color_transfer,
        "color_primaries": color_primaries,
        "is_hdr": is_hdr,
        "start_time": start_time,
    }
    return info


def _start_time(info: dict) -> float:
    try:
        return float(info.get("start_time") or 0.0)
    except (TypeError, ValueError):
        return 0.0


def content_duration(filepath: str, info: dict) -> float:
    """Length of the content from the file start (the HLS/cut timeline).

    *info* is ``probe_file(filepath)``.  mov/mp4 and mpegts report the
    content length as the duration.  Matroska reports its Segment Duration,
    which ffmpeg's muxer writes as the end timestamp (start_time included)
    and mkvmerge as the length, so a Matroska source with start_time > 0 is
    measured: ffprobe reads the packets near the end, up to
    ``_END_PROBE_ATTEMPTS`` times when a run finds none.  Falls back to the
    probed duration.
    """
    try:
        duration = float(info.get("duration") or 0.0)
    except (TypeError, ValueError):
        duration = 0.0
    start = _start_time(info)
    container = str(info.get("container") or "")
    if start <= _START_TIME_TOLERANCE or "matroska" not in container:
        return duration
    # Past the end is fine: the seek lands on the last keyframe.
    try:
        cache_key: tuple | None = (filepath, os.path.getmtime(filepath), duration, start)
    except OSError:
        cache_key = None
    if cache_key is not None:
        with _content_duration_lock:
            cached = _content_duration_cache.get(cache_key)
        if cached is not None:
            return cached
    seek = max(0.0, start + duration - _END_PROBE_WINDOW)
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-read_intervals",
        f"{seek:.3f}%",
        "-show_entries",
        "packet=stream_index,pts_time,duration_time",
        "-of",
        "csv=p=0",
        filepath,
    ]
    for attempt in range(1, _END_PROBE_ATTEMPTS + 1):
        end = _measure_end(cmd, filepath)
        if end > start:
            measured = end - start
            if cache_key is not None:
                with _content_duration_lock:
                    if len(_content_duration_cache) >= _CONTENT_DURATION_CACHE_MAX:
                        _content_duration_cache.pop(next(iter(_content_duration_cache)))
                    _content_duration_cache[cache_key] = measured
            return measured
        logger.debug(
            "End probe of %s found no packets (attempt %d)", filepath, attempt
        )
    logger.warning(
        "Could not measure the end of %s after %d attempts; using the probed "
        "duration",
        filepath,
        _END_PROBE_ATTEMPTS,
    )
    return duration


def _measure_end(cmd: list[str], filepath: str) -> float:
    """Run the end probe once; the latest packet end, or 0.0 if none."""
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            stdin=subprocess.DEVNULL,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        logger.debug("End probe of %s failed", filepath, exc_info=True)
        return 0.0
    end = 0.0
    if result.returncode != 0:
        return end
    for line in (result.stdout or "").splitlines():
        parts = line.strip().split(",")
        if len(parts) < 3:
            continue
        try:
            pts = float(parts[1])
        except ValueError:
            continue
        try:
            length = float(parts[2])
        except ValueError:
            length = 0.0
        end = max(end, pts + length)
    return end


def needs_hls(info: dict) -> bool:
    """Return True if the preview must go through HLS instead of direct play.

    Based on codecs, HDR and the start time; the container never counts.
    A source with start_time > 0 would play direct on its raw timestamps, out
    of step with the cut, the HLS preview, waveform and thumbnails, which all
    count from the file start.
    """
    if _start_time(info) > _START_TIME_TOLERANCE:
        return True
    vcodec = (info.get("video_codec") or "").lower()
    if vcodec and vcodec not in _BROWSER_VIDEO_CODECS:
        return True
    for stream in info.get("audio_streams") or []:
        if (stream.get("codec") or "").lower() not in _PASSTHROUGH_CODECS:
            return True
    return bool(info.get("is_hdr"))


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
