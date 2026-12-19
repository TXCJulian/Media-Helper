"""Per-track audio previews and remuxes for the cutter player."""

import os
import subprocess
import threading
import time
import uuid

from app.core import config
from app.cutter.cut import _audio_relative_index
from app.cutter.preview import _preview_cache_key
from app.cutter.probe import probe_file
from app.cutter.processes import (
    _begin_job_operation,
    _close_pipe,
    _end_job_operation,
    _get_preview_build_lock,
    _monitor_cancel,
    _register_job_process,
    _safe_remove_file,
    _unregister_job_process,
)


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
        job_dir = os.path.join(config.CUTTER_JOBS_DIR, job_id)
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
