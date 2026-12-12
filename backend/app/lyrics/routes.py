import json
import logging
import os
import queue
import threading

from fastapi import APIRouter, Form, HTTPException, Query
from fastapi.responses import StreamingResponse

from app.core import config
from app.core.paths import require_feature, validate_path
from app.core.sse import sse_headers
from app.lyrics.transcriber import (
    DEFAULT_DEMUCS_MODEL,
    DEFAULT_WHISPER_MODEL,
    VALID_DEMUCS_MODELS,
    VALID_WHISPER_MODELS,
    check_existing_lyrics,
    check_transcriber_health,
    get_file_lyrics_status,
    get_music_files,
    transcribe_file,
)
from app.rename.music import get_first_tag_value, load_audio_file

logger = logging.getLogger(__name__)

router = APIRouter()


@router.get("/transcribe/health")
def transcriber_health():
    require_feature("lyrics")
    if not config.TRANSCRIBER_URL:
        return {"status": "not_configured", "error": "TRANSCRIBER_URL not set"}
    return check_transcriber_health(config.TRANSCRIBER_URL)


@router.get("/transcribe/files")
def list_transcribable_files(
    directory: str = Query(..., max_length=500),
    base: str = Query(..., max_length=200),
):
    require_feature("lyrics")
    try:
        base_path = config.resolve_base(base)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Unknown base: '{base}'")
    music_base = os.path.join(base_path, config.MUSIC_FOLDER_NAME)
    path = validate_path(music_base, directory)
    if not os.path.isdir(path):
        return {"files": [], "error": "Directory not found"}
    music_files = get_music_files(path, config.VALID_MUSIC_EXT)
    return {"files": [get_file_lyrics_status(f) for f in music_files]}


def _transcription_error_stream(message: str) -> StreamingResponse:
    """Report a start-up failure over SSE.

    The client consumes this endpoint purely as an event stream, so a plain JSON
    body would look like a stream that ended without a `done` event and leave the
    UI spinning forever.
    """

    def gen():
        yield f"event: error_msg\ndata: {message}\n\n"
        yield "event: done\ndata: Completed: 0/0, Errors: 1\n\n"

    return StreamingResponse(
        gen(), media_type="text/event-stream", headers=sse_headers()
    )


@router.post("/transcribe/start")
def start_transcription(
    directory: str = Form(..., max_length=500),
    files: str = Form("", max_length=10000),  # JSON array of filenames
    output_format: str = Form("lrc", max_length=5),
    skip_existing: bool = Form(True),
    language: str = Form("", max_length=10),
    no_separation: bool = Form(False),
    no_correction: bool = Form(False),
    base: str = Form(..., max_length=200),
    demucs_model: str = Form(DEFAULT_DEMUCS_MODEL, max_length=50),
    whisper_model: str = Form(DEFAULT_WHISPER_MODEL, max_length=50),
    # Genius lookup overrides — only honoured for a single-file batch, since
    # one artist/title pair cannot describe several songs.
    artist_override: str = Form("", max_length=200),
    title_override: str = Form("", max_length=200),
):
    require_feature("lyrics")
    if output_format not in ("lrc", "txt", "all"):
        raise HTTPException(
            status_code=422,
            detail="Invalid output format. Must be 'lrc', 'txt', or 'all'.",
        )
    if whisper_model not in VALID_WHISPER_MODELS:
        raise HTTPException(
            status_code=422,
            detail=(
                f"Invalid whisper model '{whisper_model}'. Must be one of: "
                + ", ".join(sorted(VALID_WHISPER_MODELS))
            ),
        )
    if demucs_model not in VALID_DEMUCS_MODELS:
        raise HTTPException(
            status_code=422,
            detail=(
                f"Invalid demucs model '{demucs_model}'. Must be one of: "
                + ", ".join(sorted(VALID_DEMUCS_MODELS))
            ),
        )
    if not config.TRANSCRIBER_URL:
        return _transcription_error_stream("TRANSCRIBER_URL not set")

    try:
        base_path = config.resolve_base(base)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Unknown base: '{base}'")
    music_base = os.path.join(base_path, config.MUSIC_FOLDER_NAME)
    path = validate_path(music_base, directory)
    if not os.path.isdir(path):
        return _transcription_error_stream("Directory not found")

    if files:
        # A JSON array is used instead of a delimited string because filenames
        # may contain commas (e.g. "01-13 Illegal, legal, egal....flac").
        try:
            requested = json.loads(files)
            if not isinstance(requested, list) or not all(
                isinstance(f, str) for f in requested
            ):
                raise ValueError("expected a JSON array of filenames")
        except (json.JSONDecodeError, ValueError) as e:
            raise HTTPException(
                status_code=422, detail=f"Invalid 'files' parameter: {e}"
            )
        # Sanitize filenames to basenames only (prevent path traversal via filenames)
        selected = [os.path.join(path, os.path.basename(f)) for f in requested]
        selected = [f for f in selected if os.path.isfile(f)]
    else:
        selected = get_music_files(path, config.VALID_MUSIC_EXT)

    if not selected:
        return _transcription_error_stream("No music files found")

    # Overrides describe one specific song, so they only apply to a single-file
    # batch — silently reusing them across a whole album would mislabel every
    # Genius lookup after the first.
    single_file = len(selected) == 1
    use_artist_override = artist_override.strip() if single_file else ""
    use_title_override = title_override.strip() if single_file else ""

    logger.info(
        "Starting transcription: dir=%s, files=%d, format=%s, model=%s, demucs=%s",
        directory,
        len(selected),
        output_format,
        whisper_model,
        demucs_model,
    )

    msg_queue: queue.Queue[tuple[str, str]] = queue.Queue()
    cancel_event = threading.Event()

    def run_batch():
        total = len(selected)
        completed = 0
        errors = 0

        for i, filepath in enumerate(selected, 1):
            if cancel_event.is_set():
                msg_queue.put(("done", f"Cancelled. Completed: {completed}/{total}"))
                return

            filename = os.path.basename(filepath)

            if i > 1:
                msg_queue.put(("progress", ""))  # blank line between songs

            # Check if lyrics already exist
            if skip_existing:
                effective_format = check_existing_lyrics(filepath, output_format)
                if effective_format is None:
                    msg_queue.put(
                        ("progress", f"[SKIP]\t\t\t{filename} - lyrics already exist")
                    )
                    continue
            else:
                effective_format = output_format

            # Extract metadata for Genius correction; explicit overrides win.
            file_artist = None
            file_title = None
            if not no_correction:
                audio = load_audio_file(filepath)
                if audio:
                    file_artist = get_first_tag_value(audio, "artist")
                    file_title = get_first_tag_value(audio, "title")
                file_artist = use_artist_override or file_artist
                file_title = use_title_override or file_title

            def progress_cb(msg):
                msg_queue.put(("progress", msg))

            _logs, error = transcribe_file(
                filepath=filepath,
                transcriber_url=config.TRANSCRIBER_URL,
                output_format=effective_format,
                no_separation=no_separation,
                demucs_model=demucs_model,
                whisper_model=whisper_model,
                language=language or None,
                artist=file_artist,
                title=file_title,
                no_correction=no_correction,
                progress_callback=progress_cb,
            )

            if error:
                errors += 1
                msg_queue.put(("error_msg", error))
            else:
                completed += 1

        summary = f"Completed: {completed}/{total}"
        if errors:
            summary += f", Errors: {errors}"
        msg_queue.put(("done", summary))

    thread = threading.Thread(target=run_batch, daemon=True)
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
                    # Heartbeat to keep connection alive
                    yield "event: progress\ndata: heartbeat\n\n"
        finally:
            cancel_event.set()

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers=sse_headers(),
    )
