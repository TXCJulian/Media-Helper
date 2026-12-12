"""Browser-playable master preview: transcode, background build, status."""

import hashlib
import logging
import os
import subprocess
import threading
import time
import uuid

from app.core import config
from app.core.hwaccel import (
    build_video_encode_args,
    get_hwaccel_input_args,
    resolve_video_encoder,
)
from app.cutter.cut import _audio_relative_index
from app.cutter.jobs import (
    _derive_job_status,
    get_job_meta_lock,
    load_job_metadata,
    save_job_metadata,
)
from app.cutter.probe import (
    _BROWSER_VIDEO_CODECS,
    _MP4_AUDIO_PASSTHROUGH,
    _safe_getmtime,
    probe_file,
)
from app.cutter.processes import (
    _begin_job_operation,
    _close_pipe,
    _compact_process_error,
    _end_job_operation,
    _get_preview_build_lock,
    _preview_status,
    _preview_status_guard,
    _register_job_process,
    _safe_remove_file,
    _seconds_from_ffmpeg_time,
    _transcode_lock_guard,
    _transcode_locks,
    _unregister_job_process,
)

logger = logging.getLogger(__name__)


_PREVIEW_X264_PRESET = "superfast"
_PREVIEW_MAX_THREADS = "2"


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


def _preview_file_path(filepath: str, job_id: str) -> str:
    suffix = _preview_cache_key(filepath)
    job_dir = os.path.join(config.CUTTER_JOBS_DIR, job_id)
    return os.path.join(job_dir, f"preview_{suffix}.mp4")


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
        job_dir = os.path.join(config.CUTTER_JOBS_DIR, job_id)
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


_transcode_semaphore = threading.Semaphore(3)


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


def get_preview_path_if_ready(
    filepath: str,
    job_id: str,
) -> str | None:
    """Return the master preview file path if it exists, or None."""
    preview_path = _preview_file_path(filepath, job_id)
    return preview_path if os.path.isfile(preview_path) else None
