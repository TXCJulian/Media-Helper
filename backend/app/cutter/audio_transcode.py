"""Source-audio transcodes: audio master, per-track AAC, background start/status/wait."""

import logging
import os
import subprocess
import threading
import time
import uuid

from app.core import config
from app.cutter.cut import _audio_relative_index
from app.cutter.jobs import (
    _derive_job_status,
    get_job_meta_lock,
    load_job_metadata,
    save_job_metadata,
)
from app.cutter.preview import (
    _preview_cache_key,
    _set_preview_status,
    _transcode_semaphore,
)
from app.cutter.probe import probe_file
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


def _audio_transcode_status_key(
    filepath: str, job_id: str, audio_stream_index: int
) -> str:
    """Status key for audio-only transcode - distinct from master preview key."""
    return f"{job_id}:{_preview_cache_key(filepath)}:srcaudio{audio_stream_index}"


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
    job_dir = os.path.join(config.CUTTER_JOBS_DIR, job_id)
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
        job_dir = os.path.join(config.CUTTER_JOBS_DIR, job_id)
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


def _audio_transcode_file_path(
    filepath: str, job_id: str, audio_stream_index: int
) -> str:
    suffix = _preview_cache_key(filepath)
    job_dir = os.path.join(config.CUTTER_JOBS_DIR, job_id)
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
