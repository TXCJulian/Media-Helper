import json
import logging
import mimetypes
import os
import queue
import re
import shutil
import threading
from email.utils import formatdate
from urllib.parse import unquote

from fastapi import APIRouter, Form, HTTPException, Query, Request
from fastapi.responses import FileResponse, Response, StreamingResponse

from app.core import config
from app.core.paths import require_feature, validate_path
from app.cutter.audio_preview import (
    get_audio_track_preview,
    get_track_preview,
    get_track_remux,
)
from app.cutter.audio_transcode import (
    get_audio_transcode_status,
    start_background_audio_transcode,
    wait_for_audio_transcode,
)
from app.cutter import hls
from app.cutter.cut import cut_file
from app.cutter.jobs import (
    create_job,
    decode_file_id,
    delete_job,
    encode_file_id,
    get_job_dir,
    get_job_meta_lock,
    list_jobs,
    load_job_metadata,
    save_job_metadata,
)
from app.cutter.preview import (
    get_preview_path_if_ready,
    get_preview_status,
    start_background_transcode,
)
from app.cutter.probe import (
    get_ffmpeg_info,
    needs_hls,
    needs_transcoding,
    probe_file,
)
from app.cutter.thumbnails import generate_thumbnail_strip, generate_thumbnail_strip_cached
from app.cutter.waveform import generate_waveform

logger = logging.getLogger(__name__)

router = APIRouter()

# ── Cutter Endpoints ────────────────────────────────────────────────────
# Workflow overview:
# 1) Probe/waveform/thumbnail endpoints inspect a selected source file.
# 2) /cutter/stream serves either original media or a browser-safe preview.
# 3) /cutter/cut starts an SSE-driven ffmpeg cut operation into job output.
# 4) Job metadata tracks readiness, errors, and downloadable outputs.


def resolve_cutter_path(
    path: str, source: str, job_id: str = "", base_label: str = ""
) -> str:
    """Resolve and validate a cutter file path based on source type."""
    if source == "server":
        try:
            base_path = config.resolve_base(base_label)
        except ValueError:
            raise HTTPException(status_code=400, detail=f"Unknown base: '{base_label}'")
        return validate_path(base_path, path)
    elif source == "upload":
        if not job_id:
            raise HTTPException(
                status_code=400, detail="job_id required for upload source"
            )
        job_dir = get_job_dir(job_id)
        input_dir = os.path.join(job_dir, "input")
        return validate_path(input_dir, path)
    else:
        raise HTTPException(status_code=400, detail=f"Invalid source: '{source}'")


# Content-type mapping for common media extensions
_MEDIA_CONTENT_TYPES = {
    ".mp4": "video/mp4",
    ".mkv": "video/x-matroska",
    ".mov": "video/quicktime",
    ".avi": "video/x-msvideo",
    ".mp3": "audio/mpeg",
    ".flac": "audio/flac",
    ".m4a": "audio/mp4",
    ".wav": "audio/wav",
    ".aac": "audio/aac",
    ".ogg": "audio/ogg",
    ".opus": "audio/opus",
    ".aiff": "audio/aiff",
    ".ac3": "audio/ac3",
    ".dts": "audio/vnd.dts",
}


@router.get("/cutter/status")
def cutter_status() -> dict:
    """Report the ffmpeg build backing the cutter (mirrors /download/status)."""
    require_feature("cutter")
    info = get_ffmpeg_info()
    return {
        "ffmpeg_available": info["available"],
        "ffmpeg_version": info["version"],
        "ffmpeg_build": info["build"],
        "ffmpeg_path": info["path"],
    }


@router.get("/cutter/files")
def list_cutter_files(
    directory: str = Query(..., max_length=500),
    base: str = Query(..., max_length=200),
):
    require_feature("cutter")
    try:
        base_path = config.resolve_base(base)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Unknown base: '{base}'")
    path = validate_path(base_path, directory)
    if not os.path.isdir(path):
        return {"files": []}

    files = []
    for entry in os.scandir(path):
        try:
            if not entry.is_file():
                continue
            ext = os.path.splitext(entry.name)[1].lower()
            if ext in config.VALID_CUTTER_EXT:
                rel_path = os.path.join(directory, entry.name)
                files.append(
                    {
                        "name": entry.name,
                        "size": entry.stat().st_size,
                        "extension": ext,
                        "file_id": encode_file_id(
                            "server", rel_path, job_id="", base=base
                        ),
                    }
                )
        except OSError:
            # File may disappear/change between scandir and stat on network shares.
            continue
    files.sort(key=lambda f: f["name"].lower())
    return {"files": files}


@router.get("/cutter/probe")
def cutter_probe(
    path: str = Query(..., max_length=500),
    source: str = Query(..., max_length=10),
    job_id: str = Query("", max_length=50),
    base: str = Query("", max_length=200),
):
    require_feature("cutter")
    resolved = resolve_cutter_path(path, source, job_id, base_label=base)
    if not os.path.isfile(resolved):
        raise HTTPException(status_code=404, detail="File not found")
    try:
        info = probe_file(resolved)
        info["needs_transcoding"] = needs_transcoding(
            info.get("audio_codec", "unknown"),
            resolved,
            info.get("video_codec", "") or "",
        )
        info["needs_hls"] = needs_hls(info)

        if job_id:
            with get_job_meta_lock(job_id):
                meta = load_job_metadata(job_id)
                if meta:
                    meta["browser_ready"] = not info["needs_transcoding"]
                    save_job_metadata(job_id, meta)

        return info
    except RuntimeError as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/cutter/waveform")
def cutter_waveform(
    path: str = Query(..., max_length=500),
    source: str = Query(..., max_length=10),
    peaks: int = Query(2000, ge=100, le=10000),
    job_id: str = Query("", max_length=50),
    base: str = Query("", max_length=200),
):
    require_feature("cutter")
    resolved = resolve_cutter_path(path, source, job_id, base_label=base)
    if not os.path.isfile(resolved):
        raise HTTPException(status_code=404, detail="File not found")
    try:
        return {"peaks": generate_waveform(resolved, num_peaks=peaks)}
    except RuntimeError as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/cutter/thumbnails")
def cutter_thumbnails(
    path: str = Query(..., max_length=500),
    source: str = Query(..., max_length=10),
    count: int = Query(30, ge=5, le=50),
    job_id: str = Query("", max_length=50),
    base: str = Query("", max_length=200),
):
    require_feature("cutter")
    from fastapi.responses import Response

    resolved = resolve_cutter_path(path, source, job_id, base_label=base)
    if not os.path.isfile(resolved):
        raise HTTPException(status_code=404, detail="File not found")
    try:
        if job_id:
            try:
                jpeg_bytes = generate_thumbnail_strip_cached(
                    resolved, count=count, job_id=job_id
                )
            except ValueError:
                # Optional cache only; malformed/unknown job ids still get a thumbnail.
                jpeg_bytes = generate_thumbnail_strip(resolved, count=count)
        else:
            jpeg_bytes = generate_thumbnail_strip(resolved, count=count)
        return Response(content=jpeg_bytes, media_type="image/jpeg")
    except RuntimeError as e:
        raise HTTPException(status_code=500, detail=str(e))


# ── HLS preview ─────────────────────────────────────────────────────────
# Plain ``def`` on purpose: a segment request can wait up to ~90 s for the
# encoder, which must happen in the threadpool and not on the event loop.

_HLS_PLAYLIST_TYPE = "application/vnd.apple.mpegurl"


def _hls_open(file_id: str) -> tuple[hls.HlsSession, dict]:
    """Decode *file_id* and return (session, probe info) for its HLS preview."""
    require_feature("cutter")
    try:
        source, job_id, base, path = decode_file_id(file_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if not job_id:
        raise HTTPException(status_code=400, detail="file_id has no job id")
    resolved = resolve_cutter_path(path, source, job_id, base_label=base)
    if not os.path.isfile(resolved):
        raise HTTPException(status_code=404, detail="File not found")
    try:
        info = probe_file(resolved)
    except RuntimeError as e:
        raise HTTPException(status_code=500, detail=str(e))
    try:
        session = hls.get_session(job_id, resolved, info)
    except ValueError as e:
        try:
            playable = float(info.get("duration") or 0) > 0
        except (TypeError, ValueError):
            playable = False
        if not playable or not hls.list_renditions(info):
            raise HTTPException(status_code=404, detail=str(e))
        raise HTTPException(status_code=400, detail=str(e))
    return session, info


def _hls_media_type(rendition: str) -> str:
    return "video/mp4" if rendition == "video" else "audio/mp4"


def _hls_file(session: hls.HlsSession, rendition: str, n: int | None) -> FileResponse:
    try:
        if n is None:
            path = hls.get_init_path(session, rendition)
        else:
            path = hls.get_segment_path(session, rendition, n)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except hls.SegmentUnavailable as e:
        raise HTTPException(
            status_code=503, detail=str(e) or "Segment not available",
            headers={"Retry-After": "1"},
        )
    return FileResponse(path, media_type=_hls_media_type(rendition))


@router.get(
    "/cutter/hls/{file_id}/master.m3u8",
    summary="HLS master playlist",
    description="Master playlist listing the video and audio renditions of a source.",
)
def cutter_hls_master(file_id: str):
    _, info = _hls_open(file_id)
    return Response(
        hls.build_master_playlist(info),
        media_type=_HLS_PLAYLIST_TYPE,
        headers={"Cache-Control": "no-cache"},
    )


@router.get(
    "/cutter/hls/{file_id}/{rendition}.m3u8",
    summary="HLS media playlist",
    description="VOD media playlist of one rendition (video or audio<index>).",
)
def cutter_hls_playlist(file_id: str, rendition: str):
    session, info = _hls_open(file_id)
    if rendition not in session.renditions:
        raise HTTPException(status_code=404, detail="Unknown rendition")
    return Response(
        hls.build_media_playlist(float(info.get("duration") or 0), rendition),
        media_type=_HLS_PLAYLIST_TYPE,
        headers={"Cache-Control": "no-cache"},
    )


@router.get(
    "/cutter/hls/{file_id}/{rendition}/init.mp4",
    summary="HLS init segment",
    description="fMP4 initialization segment of one rendition.",
)
def cutter_hls_init(file_id: str, rendition: str):
    session, _ = _hls_open(file_id)
    return _hls_file(session, rendition, None)


@router.get(
    "/cutter/hls/{file_id}/{rendition}/{n}.m4s",
    summary="HLS media segment",
    description=(
        "One fMP4 media segment; waits for the encoder (503 with Retry-After "
        "when it cannot be delivered in time)."
    ),
)
def cutter_hls_segment(file_id: str, rendition: str, n: int):
    session, _ = _hls_open(file_id)
    return _hls_file(session, rendition, n)


@router.get("/cutter/stream/{file_id}")
def cutter_stream(
    file_id: str,
    request: Request,
    audio_stream: int | None = Query(None),
    transcode: bool = Query(False),
    audio_only: bool = Query(False),
    transcode_audio_only: bool = Query(False),
):
    require_feature("cutter")
    try:
        source, job_id, base, path = decode_file_id(file_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    resolved = resolve_cutter_path(path, source, job_id, base_label=base)
    if not os.path.isfile(resolved):
        raise HTTPException(status_code=404, detail="File not found")

    # Check if transcoding is needed
    try:
        probe = probe_file(resolved)
    except RuntimeError as e:
        raise HTTPException(status_code=500, detail=str(e))

    if audio_stream is not None:
        audio_indexes = {s.get("index") for s in probe.get("audio_streams", [])}
        if audio_stream not in audio_indexes:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Invalid audio stream index {audio_stream}. "
                    f"Available indexes: {sorted(audio_indexes)}"
                ),
            )

    needs_tx = needs_transcoding(
        probe.get("audio_codec", "unknown"),
        resolved,
        probe.get("video_codec", "") or "",
    )
    source_file_size = os.path.getsize(resolved)
    audio_streams = probe.get("audio_streams", [])
    default_audio_index = audio_streams[0].get("index") if audio_streams else None

    # Reject conflicting parameters
    if transcode_audio_only and (transcode or audio_only):
        raise HTTPException(
            status_code=400,
            detail="transcode_audio_only cannot be combined with transcode or audio_only",
        )

    if transcode_audio_only:
        if audio_stream is None:
            raise HTTPException(
                status_code=400,
                detail="audio_stream required for audio-only transcode",
            )
        if not job_id:
            raise HTTPException(
                status_code=400,
                detail="job_id required for audio-only transcode",
            )
        start_background_audio_transcode(resolved, audio_stream, job_id)

        # Non-blocking: if the file is already ready, use it; otherwise
        # return 409 so the client can poll /cutter/preview-status and retry.
        audio_path = wait_for_audio_transcode(resolved, job_id, audio_stream, timeout=0)
        if not audio_path:
            status = get_audio_transcode_status(resolved, job_id, audio_stream)
            if status.get("state") == "error":
                logger.error(
                    "Stream: audio-only transcode error state: %s",
                    status.get("message"),
                )
                raise HTTPException(
                    status_code=500,
                    detail=status.get("message") or "Audio-only transcode failed",
                )
            raise HTTPException(
                status_code=409,
                detail=(
                    "Audio preview not ready yet - poll "
                    f"/cutter/preview-status/{file_id}"
                    f"?audio_transcode_stream={audio_stream} and retry"
                ),
            )
        resolved = audio_path
    elif transcode and needs_tx:
        if not job_id:
            raise HTTPException(
                status_code=400, detail="job_id required for transcoded preview"
            )

        start_background_transcode(resolved, job_id)
        status = get_preview_status(resolved, job_id)
        if status.get("state") == "error":
            logger.error(
                "Stream: cached preview error state: %s", status.get("message")
            )
            raise HTTPException(
                status_code=500,
                detail=status.get("message") or "Preview transcode failed",
            )

        # Serve the master preview if ready; otherwise return 409 so the
        # frontend can poll /preview-status and retry when ready.
        master_path = get_preview_path_if_ready(resolved, job_id)
        if not master_path:
            raise HTTPException(
                status_code=409,
                detail="Preview not ready yet - poll /cutter/preview-status and retry",
            )
        # If a specific audio track is requested, extract it from the master
        if audio_stream is not None:
            try:
                if audio_only:
                    logger.info(
                        "Stream: extracting audio-only track %d from master",
                        audio_stream,
                    )
                    resolved = get_audio_track_preview(
                        master_path, audio_stream, resolved, job_id
                    )
                else:
                    logger.info(
                        "Stream: extracting full track %d from master %s",
                        audio_stream,
                        master_path,
                    )
                    resolved = get_track_preview(
                        master_path, audio_stream, resolved, job_id
                    )
            except RuntimeError as e:
                logger.error("Stream: track extraction failed: %s", e)
                raise HTTPException(status_code=500, detail=str(e))
        else:
            resolved = master_path
    elif (
        audio_stream is not None
        and job_id
        and not needs_tx
        and audio_stream != default_audio_index
        and source_file_size <= config.CUTTER_MAX_DIRECT_REMUX_BYTES
    ):
        # Only remux for browser-native containers (MP4, WebM, etc.) where
        # non-default track isolation is meaningful and expected to be quick.
        # Files that need transcoding (MKV, AVI, etc.) or large originals are
        # served raw so preview startup doesn't block on a full-file remux.
        try:
            resolved = get_track_remux(resolved, audio_stream, job_id)
        except RuntimeError as e:
            raise HTTPException(status_code=500, detail=str(e))

    # Serve raw file with HTTP Range support
    stat_result = os.stat(resolved)
    file_size = stat_result.st_size
    ext = os.path.splitext(resolved)[1].lower()
    content_type = _MEDIA_CONTENT_TYPES.get(
        ext,
        mimetypes.guess_type(resolved)[0] or "application/octet-stream",
    )

    # Without validators a browser cannot reuse a single byte it has already
    # fetched, so every re-buffer and every scrub re-reads the whole range from
    # disk -- expensive when the source lives on a network share. A preview file
    # is immutable for a given (mtime, size), so it is safe to let the browser
    # cache ranges and revalidate cheaply.
    etag = f'"{int(stat_result.st_mtime)}-{file_size}"'
    cache_headers = {
        "ETag": etag,
        "Last-Modified": formatdate(stat_result.st_mtime, usegmt=True),
        "Cache-Control": "private, max-age=3600",
    }

    range_header = request.headers.get("range")
    if not range_header and request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers=cache_headers)
    if range_header:
        # Parse Range: bytes=X-Y
        _range_re = re.match(r"bytes=(\d*)-(\d*)", range_header.strip())
        if not _range_re:
            raise HTTPException(status_code=416, detail="Malformed Range header")
        try:
            start = int(_range_re.group(1)) if _range_re.group(1) else 0
            end = int(_range_re.group(2)) if _range_re.group(2) else file_size - 1
            end = min(end, file_size - 1)
        except ValueError:
            raise HTTPException(status_code=416, detail="Malformed Range header")

        if start >= file_size or start > end:
            raise HTTPException(status_code=416, detail="Range not satisfiable")

        content_length = end - start + 1

        def range_generator():
            with open(resolved, "rb") as f:
                f.seek(start)
                remaining = content_length
                while remaining > 0:
                    chunk_size = min(65536, remaining)
                    chunk = f.read(chunk_size)
                    if not chunk:
                        break
                    remaining -= len(chunk)
                    yield chunk

        return StreamingResponse(
            range_generator(),
            status_code=206,
            media_type=content_type,
            headers={
                "Content-Range": f"bytes {start}-{end}/{file_size}",
                "Content-Length": str(content_length),
                "Accept-Ranges": "bytes",
                **cache_headers,
            },
        )

    # Full file response
    def file_generator():
        with open(resolved, "rb") as f:
            while True:
                chunk = f.read(65536)
                if not chunk:
                    break
                yield chunk

    return StreamingResponse(
        file_generator(),
        media_type=content_type,
        headers={
            "Content-Length": str(file_size),
            "Accept-Ranges": "bytes",
            **cache_headers,
        },
    )


@router.get("/cutter/preview-status/{file_id}")
def cutter_preview_status(
    file_id: str,
    audio_transcode_stream: int | None = Query(None),
):
    require_feature("cutter")
    try:
        source, job_id, base, path = decode_file_id(file_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    resolved = resolve_cutter_path(path, source, job_id, base_label=base)
    if not os.path.isfile(resolved):
        raise HTTPException(status_code=404, detail="File not found")

    # Audio-only transcode status - uses separate key, bypasses master preview check.
    # Also kicks off the transcode if not already started, so polling alone is
    # sufficient to start the work (matches master preview behavior).
    if audio_transcode_stream is not None:
        if not job_id:
            raise HTTPException(
                status_code=400,
                detail="job_id required for audio transcode status",
            )
        try:
            info = probe_file(resolved)
            stream_indices = {s["index"] for s in info.get("audio_streams", [])}
            if audio_transcode_stream not in stream_indices:
                raise HTTPException(
                    status_code=400,
                    detail=f"Audio stream index {audio_transcode_stream} not found. "
                    f"Available: {sorted(stream_indices)}",
                )
        except RuntimeError:
            pass  # Probe failed - let the transcode attempt handle it
        start_background_audio_transcode(resolved, audio_transcode_stream, job_id)
        return get_audio_transcode_status(resolved, job_id, audio_transcode_stream)

    def _done_status() -> dict:
        return {
            "state": "done",
            "ready": True,
            "percent": 100.0,
            "eta_seconds": 0.0,
            "elapsed_seconds": 0.0,
            "message": "",
        }

    # Fast path for active jobs: avoid expensive ffprobe on every poll.
    if job_id:
        status = get_preview_status(resolved, job_id)
        if status.get("state") in {"running", "error"}:
            return status
        if status.get("state") == "done" and status.get("ready"):
            return status

        meta = load_job_metadata(job_id)
        if meta and (meta.get("browser_ready") or meta.get("preview_transcoded")):
            return _done_status()

    try:
        probe = probe_file(resolved)
    except RuntimeError as e:
        raise HTTPException(status_code=500, detail=str(e))

    if not needs_transcoding(
        probe.get("audio_codec", "unknown"),
        resolved,
        probe.get("video_codec", "") or "",
    ):
        return _done_status()

    if not job_id:
        raise HTTPException(
            status_code=400, detail="job_id required for transcoded preview"
        )

    start_background_transcode(resolved, job_id)
    return get_preview_status(resolved, job_id)


@router.post("/cutter/upload")
async def cutter_upload(request: Request):
    require_feature("cutter")

    content_length = request.headers.get("content-length")
    max_upload_size = 50 * 1024 * 1024 * 1024  # 50 GB
    if content_length:
        try:
            if int(content_length) > max_upload_size:
                raise HTTPException(
                    status_code=413, detail="File exceeds 50 GB size limit"
                )
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid Content-Length header")

    raw_name = request.headers.get("x-file-name") or "unnamed"
    raw_name = unquote(raw_name)

    # Sanitize filename: strip path components and non-printable characters
    filename = os.path.basename(raw_name)
    filename = "".join(c for c in filename if c.isprintable())
    if not filename or filename in (".", ".."):
        filename = "unnamed"

    # Validate file extension
    ext = os.path.splitext(filename)[1].lower()
    if ext not in config.VALID_CUTTER_EXT:
        raise HTTPException(
            status_code=422,
            detail=f"Invalid file extension '{ext}'. Allowed: {', '.join(sorted(config.VALID_CUTTER_EXT))}",
        )

    # Create a job for this upload - mark as uploading until the stream completes
    job_id = create_job("upload", "", filename, initial_status="uploading")
    job_dir = get_job_dir(job_id)
    input_dir = os.path.join(job_dir, "input")
    dest = os.path.join(input_dir, filename)

    try:
        bytes_written = 0
        with open(  # noqa: ASYNC230 - streamed upload is bounded per chunk
            dest, "wb"
        ) as f:
            async for chunk in request.stream():
                if not chunk:
                    continue
                bytes_written += len(chunk)
                if bytes_written > max_upload_size:
                    raise HTTPException(
                        status_code=413, detail="File exceeds 50 GB size limit"
                    )
                f.write(chunk)
        if bytes_written == 0:
            raise HTTPException(status_code=422, detail="No file data received")
    except HTTPException:
        delete_job(job_id)
        raise
    except (
        Exception  # noqa: BLE001 - convert all upload failures to one API envelope
    ) as e:
        delete_job(job_id)
        raise HTTPException(status_code=500, detail=f"Upload failed: {e}")

    with get_job_meta_lock(job_id):
        meta = load_job_metadata(job_id)
        if meta:
            meta["status"] = "ready"
            save_job_metadata(job_id, meta)

    return {
        "job_id": job_id,
        "file_id": encode_file_id("upload", filename, job_id, base=""),
        "filename": filename,
    }


@router.post("/cutter/jobs")
def cutter_create_job(
    path: str = Form(..., max_length=500),
    source: str = Form("server", max_length=10),
    base: str = Form("", max_length=200),
):
    """Create a job for a server-side file (no file copy, metadata only)."""
    require_feature("cutter")
    resolved = resolve_cutter_path(path, source, base_label=base)
    if not os.path.isfile(resolved):
        raise HTTPException(status_code=404, detail="File not found")
    filename = os.path.basename(resolved)
    job_id = create_job(source, path, filename, base=base)

    try:
        probe = probe_file(resolved)
        browser_ready = not needs_transcoding(
            probe.get("audio_codec", "unknown"),
            resolved,
            probe.get("video_codec", "") or "",
        )
        with get_job_meta_lock(job_id):
            meta = load_job_metadata(job_id)
            if meta:
                meta["browser_ready"] = browser_ready
                save_job_metadata(job_id, meta)
    except RuntimeError:
        logger.warning("Could not evaluate browser compatibility for job %s", job_id)

    return {
        "job_id": job_id,
        "file_id": encode_file_id(source, path, job_id, base=base),
    }


def _add_source_file_id(meta: dict) -> dict:
    """Attach the signed file id the player needs to stream a job's source.

    Both the list and the single-job endpoint must do this: the panel reopens
    a job straight from the list, and without this id it builds an empty
    stream URL, so the browser receives a 404 body instead of media and
    reports a format error for every file regardless of codec.
    """
    job_id = meta.get("job_id", "")
    if meta.get("source") == "server" and meta.get("original_path"):
        base_label = meta.get("base") or ""
        if not base_label:
            # Infer base label from original_path for jobs missing it.
            original_path = meta["original_path"]
            if os.path.isabs(original_path):
                candidate = os.path.realpath(original_path)
                for label, root in config.BASE_PATH_LABELS.items():
                    root_abs = os.path.realpath(root)
                    if candidate == root_abs or candidate.startswith(root_abs + os.sep):
                        base_label = label
                        break
            else:
                # Relative path: pick the first root where the file exists
                for label, root in config.BASE_PATH_LABELS.items():
                    root_abs = os.path.realpath(root)
                    candidate = os.path.realpath(os.path.join(root_abs, original_path))
                    if os.path.exists(candidate):
                        base_label = label
                        break
        if base_label:
            meta["source_file_id"] = encode_file_id(
                "server", meta["original_path"], job_id=job_id, base=base_label
            )
    elif meta.get("source") == "upload" and meta.get("original_name"):
        meta["source_file_id"] = encode_file_id(
            "upload", meta["original_name"], job_id=job_id, base=""
        )
    return meta


@router.get("/cutter/jobs")
def cutter_list_jobs():
    """List all active jobs."""
    require_feature("cutter")
    return {"jobs": [_add_source_file_id(job) for job in list_jobs()]}


@router.get("/cutter/jobs/{job_id}")
def cutter_get_job(job_id: str):
    """Get single job details."""
    require_feature("cutter")
    meta = load_job_metadata(job_id)
    if not meta:
        raise HTTPException(status_code=404, detail="Job not found")
    meta.setdefault("job_id", job_id)
    return _add_source_file_id(meta)


@router.delete("/cutter/jobs/{job_id}")
def cutter_delete_job(job_id: str):
    """Delete a job and all its files."""
    require_feature("cutter")
    try:
        delete_job(job_id)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except RuntimeError as e:
        raise HTTPException(status_code=409, detail=str(e))
    return {"status": "deleted"}


@router.get("/cutter/jobs/{job_id}/download/{filename}")
def cutter_download(job_id: str, filename: str):
    """Download an output file from a job."""
    require_feature("cutter")
    from fastapi.responses import FileResponse

    try:
        job_dir = get_job_dir(job_id)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))

    # Sanitize filename to prevent traversal
    safe_name = os.path.basename(filename)
    file_path = os.path.join(job_dir, "output", safe_name)
    if not os.path.isfile(file_path):
        raise HTTPException(status_code=404, detail="Output file not found")

    return FileResponse(
        file_path,
        filename=safe_name,
        media_type="application/octet-stream",
    )


@router.post("/cutter/jobs/{job_id}/save/{filename}")
def cutter_save_to_source(job_id: str, filename: str):
    """Copy an output file back to the original file's directory (server sources only)."""
    require_feature("cutter")
    from app.core.fs_utils import collision_safe_path

    meta = load_job_metadata(job_id)
    if not meta:
        raise HTTPException(status_code=404, detail="Job not found")

    if meta.get("source") != "server":
        raise HTTPException(
            status_code=400, detail="Save to Source only available for server files"
        )

    # Locate the output file in the job directory
    try:
        job_dir = get_job_dir(job_id)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))

    safe_name = os.path.basename(filename)
    ext = os.path.splitext(safe_name)[1].lower()
    if ext and ext not in config.VALID_CUTTER_EXT:
        raise HTTPException(status_code=422, detail=f"Invalid output extension: {ext}")
    src_file = os.path.join(job_dir, "output", safe_name)
    if not os.path.isfile(src_file):
        raise HTTPException(status_code=404, detail="Output file not found")

    # Resolve the original file's directory
    original_path = meta.get("original_path", "")
    base_label = meta.get("base", "")
    try:
        base_path = config.resolve_base(base_label)
    except ValueError:
        raise HTTPException(status_code=400, detail="Cannot resolve original file path")
    try:
        resolved_original = validate_path(base_path, original_path)
    except HTTPException:
        raise HTTPException(status_code=400, detail="Cannot resolve original file path")

    dest_dir = os.path.dirname(resolved_original)
    if not os.path.isdir(dest_dir):
        raise HTTPException(
            status_code=400, detail="Original directory no longer exists"
        )

    dest_path = collision_safe_path(os.path.join(dest_dir, safe_name))
    try:
        shutil.copy2(src_file, dest_path)
    except OSError as exc:
        raise HTTPException(
            status_code=500, detail=f"Failed to save output file: {exc}"
        ) from exc

    return {"status": "saved", "filename": os.path.basename(dest_path)}


@router.post("/cutter/cut")
def cutter_cut(
    path: str = Form(..., max_length=500),
    source: str = Form(..., max_length=10),
    job_id: str = Form(..., max_length=50),
    in_point: float = Form(..., ge=0.0),
    out_point: float = Form(..., ge=0.0),
    output_name: str = Form("", max_length=300),
    stream_copy: bool = Form(True),
    codec: str = Form("", max_length=20),
    container: str = Form("", max_length=20),
    audio_tracks_json: str = Form("[]", alias="audio_tracks", max_length=5000),
    keep_quality: bool = Form(False),
    base: str = Form("", max_length=200),
):
    require_feature("cutter")

    # Validate job
    try:
        job_dir = get_job_dir(job_id)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))

    resolved = resolve_cutter_path(path, source, job_id, base_label=base)
    if not os.path.isfile(resolved):
        raise HTTPException(status_code=404, detail="File not found")

    if out_point <= in_point:
        raise HTTPException(
            status_code=422, detail="out_point must be greater than in_point"
        )

    valid_codecs = {
        "copy",
        "aac",
        "flac",
        "opus",
        "ac3",
        "mp3",
        "vorbis",
        "pcm_s16le",
        "pcm_s24le",
        "libx264",
        "libx265",
        "libvpx-vp9",
        "libsvtav1",
    }
    valid_audio_codecs = {
        "copy",
        "aac",
        "flac",
        "opus",
        "ac3",
        "mp3",
        "vorbis",
        "pcm_s16le",
        "pcm_s24le",
        "dts",
        "truehd",
        "eac3",
    }
    valid_containers = {
        "",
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

    if codec and codec not in valid_codecs:
        raise HTTPException(status_code=422, detail=f"Invalid codec: {codec}")
    if container and container not in valid_containers:
        raise HTTPException(status_code=422, detail=f"Invalid container: {container}")

    try:
        audio_tracks_parsed = json.loads(audio_tracks_json)
        if not isinstance(audio_tracks_parsed, list):
            raise TypeError("audio_tracks must be a JSON array")
    except (json.JSONDecodeError, TypeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=f"Invalid audio_tracks: {exc}")

    valid_modes = {"passthru", "reencode", "remove"}
    for track in audio_tracks_parsed:
        if not isinstance(track, dict):
            raise HTTPException(
                status_code=422, detail="Each audio track must be an object"
            )
        if track.get("mode") not in valid_modes:
            raise HTTPException(
                status_code=422,
                detail=f"Invalid audio track mode: {track.get('mode')}",
            )
        if track["mode"] == "reencode":
            track_codec = track.get("codec", "")
            if track_codec and track_codec not in valid_audio_codecs:
                raise HTTPException(
                    status_code=422,
                    detail=f"Invalid audio track codec: {track_codec}",
                )

    # Validate container/codec compatibility for audio tracks
    _container_audio_compat = {
        "mp4": {"aac", "ac3", "eac3", "mp3", "opus"},
        "m4a": {"aac", "ac3", "eac3", "mp3", "opus"},
        "mov": {"aac", "ac3", "eac3", "flac", "mp3"},
        "webm": {"opus", "vorbis"},
        "ogg": {"opus", "vorbis"},
        "mp3": {"mp3"},
        "flac": {"flac"},
        "aac": {"aac"},
        "ac3": {"ac3"},
        "opus": {"opus"},
        "wav": {"pcm_s16le", "pcm_s24le"},
    }
    # Validate against file duration and probe source
    try:
        file_info = probe_file(resolved)
        file_duration = file_info.get("duration", 0)
        if file_duration > 0 and out_point > file_duration + 0.5:
            raise HTTPException(
                status_code=422,
                detail=f"out_point ({out_point:.2f}s) exceeds file duration ({file_duration:.2f}s)",
            )
    except RuntimeError as exc:
        logger.warning("Could not probe source for cutter validation: %s", exc)
        file_info = {}

    # Validate container/codec compatibility for audio tracks
    if container and container in _container_audio_compat:
        allowed_audio = _container_audio_compat[container]
        probed_streams = {
            s["index"]: s.get("codec", "unknown").lower()
            for s in file_info.get("audio_streams", [])
        }
        for track in audio_tracks_parsed:
            if track["mode"] == "reencode":
                track_codec = track.get("codec", "")
                if track_codec and track_codec not in allowed_audio:
                    raise HTTPException(
                        status_code=422,
                        detail=f"Audio codec '{track_codec}' is not compatible "
                        f"with container '{container}'. "
                        f"Allowed: {sorted(allowed_audio)}",
                    )
            elif track["mode"] == "passthru" and probed_streams:
                src_codec = probed_streams.get(track.get("index", -1), "")
                if src_codec and src_codec not in allowed_audio:
                    raise HTTPException(
                        status_code=422,
                        detail=f"Cannot passthru '{src_codec}' audio into "
                        f"'{container}' container. Either re-encode the "
                        f"track or use a compatible container (e.g. mkv).",
                    )

    source_video_bitrate = file_info.get("video_bitrate") if keep_quality else None
    source_audio_bitrates = {}
    probe_audio_streams = file_info.get("audio_streams", [])
    if keep_quality:
        for stream in probe_audio_streams:
            source_audio_bitrates[stream["index"]] = stream.get("bit_rate", 0)

    # Determine output filename - use original name if no output_name given
    original_name = os.path.basename(resolved)
    original_ext = os.path.splitext(original_name)[1]  # e.g. ".mkv"

    if output_name:
        out_filename = os.path.basename(output_name)
    else:
        out_filename = original_name

    # Ensure the output filename extension matches the chosen container.
    # When stream-copying without an explicit container, keep the original
    # extension; otherwise use the container as extension.
    name_stem, name_ext = os.path.splitext(out_filename)
    if container:
        out_filename = name_stem + "." + container
    elif not name_ext:
        out_filename = name_stem + original_ext

    output_dir = os.path.join(job_dir, "output")
    output_path = os.path.join(output_dir, out_filename)

    # Update job metadata
    with get_job_meta_lock(job_id):
        meta = load_job_metadata(job_id)
        if meta:
            meta["status"] = "cutting"
            meta["cut_settings"] = {
                "in_point": in_point,
                "out_point": out_point,
                "stream_copy": stream_copy,
                "codec": codec or None,
                "container": container or None,
                "audio_tracks": audio_tracks_parsed,
                "keep_quality": keep_quality,
                "output_name": output_name or None,
            }
            save_job_metadata(job_id, meta)

    msg_queue: queue.Queue[tuple[str, str]] = queue.Queue()
    cancel_event = threading.Event()

    def run_cut():
        try:
            if cancel_event.is_set():
                msg_queue.put(("error_msg", "Cut cancelled before start"))
                msg_queue.put(("done", "Cut failed"))
                return

            def progress_cb(msg: str):
                msg_queue.put(("progress", msg))

            final_path = cut_file(
                filepath=resolved,
                in_point=in_point,
                out_point=out_point,
                output_path=output_path,
                stream_copy=stream_copy,
                codec=codec or None,
                audio_tracks=audio_tracks_parsed if audio_tracks_parsed else None,
                container=container or None,
                progress_cb=progress_cb,
                keep_quality=keep_quality,
                source_video_bitrate=source_video_bitrate,
                source_audio_bitrates=(
                    source_audio_bitrates if source_audio_bitrates else None
                ),
                audio_streams=probe_audio_streams,
                job_id=job_id,
                cancel_event=cancel_event,
            )

            final_name = os.path.basename(final_path)

            # Update job metadata with output
            with get_job_meta_lock(job_id):
                meta = load_job_metadata(job_id)
                if meta:
                    meta["status"] = "done"
                    existing = meta.get("output_files", [])
                    if final_name not in existing:
                        existing.append(final_name)
                    meta["output_files"] = existing
                    save_job_metadata(job_id, meta)

            msg_queue.put(("done", f"Output: {final_name}"))
        except Exception as e:
            logger.exception("Cut failed")
            # Update job status to error
            with get_job_meta_lock(job_id):
                meta = load_job_metadata(job_id)
                if meta:
                    meta["status"] = "error"
                    save_job_metadata(job_id, meta)
            msg_queue.put(("error_msg", str(e)))
            msg_queue.put(("done", "Cut failed"))

    thread = threading.Thread(target=run_cut, daemon=True)
    thread.start()

    def event_generator():
        try:
            while True:
                try:
                    event_type, data = msg_queue.get(timeout=30)
                    yield f"event: {event_type}\ndata: {data}\n\n"
                    if event_type == "done":
                        break
                except queue.Empty:
                    yield "event: progress\ndata: heartbeat\n\n"
        finally:
            cancel_event.set()

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
