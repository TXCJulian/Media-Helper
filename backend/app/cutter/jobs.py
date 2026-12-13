"""Cutter job directories and metadata: create, list, migrate, delete, cleanup, file ids."""

import base64
import hashlib
import hmac
import json
import logging
import os
import re
import threading
import uuid
from datetime import datetime, timezone

from app.core import config
from app.cutter.probe import needs_transcoding, probe_file
from app.cutter.processes import (
    _cancel_job_operations,
    _job_activity,
    _job_activity_guard,
    _job_has_active_operations,
    _preview_build_lock_guard,
    _preview_build_locks,
    _preview_status,
    _preview_status_guard,
    _remove_tree_with_retries,
    _safe_remove_file,
    _transcode_lock_guard,
    _transcode_locks,
)

logger = logging.getLogger(__name__)


def _clear_job_runtime_state(job_id: str) -> None:
    with _job_activity_guard:
        _job_activity.pop(job_id, None)

    job_dir_prefix = os.path.normcase(os.path.join(config.CUTTER_JOBS_DIR, job_id) + os.sep)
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


_job_meta_locks: dict[str, threading.Lock] = {}
_job_meta_lock_guard = threading.Lock()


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
    job_dir = os.path.join(config.CUTTER_JOBS_DIR, job_id)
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
    job_dir = os.path.join(config.CUTTER_JOBS_DIR, job_id)
    if not os.path.isdir(job_dir):
        raise ValueError(f"Job not found: {job_id}")
    return job_dir


def save_job_metadata(job_id: str, metadata: dict) -> None:
    """Write job metadata to job.json atomically."""
    if not _UUID_RE.match(job_id):
        raise ValueError(f"Invalid job_id format: {job_id}")
    job_dir = os.path.join(config.CUTTER_JOBS_DIR, job_id)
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
            base_path = config.resolve_base(base_label)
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
    if not os.path.isdir(config.CUTTER_JOBS_DIR):
        return jobs
    for name in os.listdir(config.CUTTER_JOBS_DIR):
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
        for label, base_path in config.BASE_PATH_LABELS.items():
            real_base = os.path.realpath(base_path)
            if real_path == real_base or real_path.startswith(real_base + os.sep):
                return label
    return default


def migrate_jobs() -> int:
    """Migrate all job.json files to the current schema. Returns count of migrated jobs."""
    if not os.path.isdir(config.CUTTER_JOBS_DIR):
        return 0

    default_base = next(iter(config.BASE_PATH_LABELS), "")
    migrated = 0

    for name in os.listdir(config.CUTTER_JOBS_DIR):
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
    try:
        # Also stops HLS ffmpeg runs (job operations with cancel events);
        # requests waiting on them give up once their run has stopped.
        _cancel_job_operations(job_id)
        _remove_tree_with_retries(job_dir)
    finally:
        # Deferred import: app.cutter.hls imports this module.
        from app.cutter.hls import stop_job_sessions

        stop_job_sessions(job_id)
    _clear_job_runtime_state(job_id)


def cleanup_old_jobs() -> None:
    """Remove jobs older than CUTTER_JOB_TTL seconds."""
    if not os.path.isdir(config.CUTTER_JOBS_DIR):
        return
    now = datetime.now(timezone.utc)
    for name in os.listdir(config.CUTTER_JOBS_DIR):
        if not _UUID_RE.match(name):
            continue
        job_dir = os.path.join(config.CUTTER_JOBS_DIR, name)
        meta_path = os.path.join(job_dir, "job.json")
        try:
            if _job_has_active_operations(name):
                continue
            if os.path.isfile(meta_path):
                with open(meta_path) as f:
                    meta = json.load(f)
                created = datetime.fromisoformat(meta["created_at"])
                if (now - created).total_seconds() > config.CUTTER_JOB_TTL:
                    delete_job(name)
                    logger.info("Cleaned up expired job %s", name)
            else:
                # No metadata - check dir mtime
                mtime = datetime.fromtimestamp(
                    os.path.getmtime(job_dir), tz=timezone.utc
                )
                if (now - mtime).total_seconds() > config.CUTTER_JOB_TTL:
                    delete_job(name)
        except Exception:
            logger.warning("Error checking job %s for cleanup", name, exc_info=True)

    # Clean up stale in-memory state for job IDs that no longer have directories
    active_job_ids = set()
    if os.path.isdir(config.CUTTER_JOBS_DIR):
        for name in os.listdir(config.CUTTER_JOBS_DIR):
            if _UUID_RE.match(name):
                active_job_ids.add(name)

    with _preview_build_lock_guard:
        stale_keys = [
            key
            for key in _preview_build_locks
            if not any(
                os.path.normcase(key).startswith(
                    os.path.normcase(os.path.join(config.CUTTER_JOBS_DIR, jid) + os.sep)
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
                    os.path.normcase(os.path.join(config.CUTTER_JOBS_DIR, jid) + os.sep)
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
    payload = f"{source}|{job_id}|{base}|{path}"
    sig = hmac.new(
        config.SECRET_KEY.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256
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
        config.SECRET_KEY.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(provided_sig, expected_sig):
        raise ValueError("Invalid file_id: signature verification failed")

    # Parse payload: "source|job_id|base|path"
    parts = payload.split("|", 3)
    if len(parts) == 4:
        return parts[0], parts[1], parts[2], parts[3]
    raise ValueError("Invalid file_id format: expected 'source|job_id|base|path'")
