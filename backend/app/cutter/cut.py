"""Cutting a source file into a new output file."""

import os
import re
import subprocess
import threading
from collections.abc import Callable

from app.core.fs_utils import collision_safe_path
from app.core.hwaccel import (
    blacklist_encoder,
    build_video_encode_args,
    get_hwaccel_input_args,
    resolve_video_encoder,
)
from app.cutter.probe import probe_file
from app.cutter.processes import (
    _begin_job_operation,
    _close_pipe,
    _end_job_operation,
    _register_job_process,
    _safe_remove_file,
    _unregister_job_process,
)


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
