import logging
import os
import subprocess
import tempfile
import threading
from collections.abc import Callable

from app.downloader.loudnorm import (
    audio_encoder_args,
    build_measure_command,
    encoder_args,
    normalize_filter,
    output_sample_rate,
    parse_measurement,
    probe_sample_rate,
)
from app.core.hwaccel import build_video_encode_args, get_hwaccel_input_args

logger = logging.getLogger(__name__)

CODEC_TO_ENCODER = {
    "h264": "libx264",
    "h265": "libx265",
    "vp9": "libvpx-vp9",
    "av1": "libsvtav1",
}
AUDIO_CODEC_TO_ENCODER = {
    "mp3": "libmp3lame",
    "flac": "flac",
    "aac": "aac",
    "opus": "libopus",
    "wav": "pcm_s16le",
}

# The container a re-encode lands in when the user left Format on "Auto".
#
# ffmpeg picks its muxer from the *output file extension*, so this map is what
# makes the extension describe the codec inside. Deriving it from the source
# file instead produced the reported silent file: encoding FLAC over a source
# named `theme.opus` kept the `.opus` extension, ffmpeg inferred the Ogg muxer,
# and FLAC-in-Ogg is legal enough that nothing errored - but a player opening a
# `.opus` file expects Opus and plays silence.
#
# Notes on the less obvious entries:
#   aac  -> m4a  A bare `.aac` file is a raw ADTS stream with no index; players
#                handle it unevenly and cannot seek it reliably. MP4/M4A is the
#                normal home for AAC.
#   av1  -> mkv  AV1 has no single universal container, and the video branch
#                copies the source audio track unchanged (`-c:a copy`). WebM
#                would *reject* a copied AAC track outright, and AV1-in-MP4
#                player support is still patchy; Matroska accepts every
#                combination and plays everywhere we care about.
#   opus -> opus `.opus` is the standard Ogg-Opus extension and ffmpeg maps it
#                to the Ogg muxer, which is correct here - it was only wrong
#                above because the *codec* was not Opus.
CODEC_TO_CONTAINER = {
    "mp3": "mp3",
    "flac": "flac",
    "aac": "m4a",
    "opus": "opus",
    "wav": "wav",
    "h264": "mp4",
    "h265": "mp4",
    "vp9": "webm",
    "av1": "mkv",
}

# Containers that can actually carry each codec, used to reject an explicit
# Format choice that contradicts the chosen codec instead of muxing a file no
# player will open. Supersets of CODEC_TO_CONTAINER's value for each codec.
CODEC_COMPATIBLE_CONTAINERS = {
    "mp3": frozenset({"mp3"}),
    "flac": frozenset({"flac"}),
    "aac": frozenset({"m4a", "mp4", "aac"}),
    "opus": frozenset({"opus", "ogg", "webm"}),
    "wav": frozenset({"wav"}),
    "h264": frozenset({"mp4", "mkv", "mov"}),
    "h265": frozenset({"mp4", "mkv", "mov"}),
    "vp9": frozenset({"webm", "mkv"}),
    "av1": frozenset({"mkv", "mp4", "webm"}),
}


def container_for_codec(codec: str) -> str:
    """The file extension a re-encode to `codec` must use."""
    key = str(codec or "").lower()
    try:
        return CODEC_TO_CONTAINER[key]
    except KeyError:
        raise ValueError(f"Unsupported transcode codec: {codec}") from None


def assert_container_supports_codec(container: str, codec: str) -> None:
    """Reject an explicit container that cannot carry `codec`.

    An explicit Format choice is honoured whenever the pairing is playable,
    because it is a deliberate decision. When it is not, this fails loudly
    rather than falling back silently: a silent fallback would ignore what the
    user asked for, and honouring it would recreate the very bug this map
    exists to prevent - a file that muxes without complaint and plays as
    silence or not at all. The pairing is contradictory either way, and the
    check runs before any encoding starts, so nothing is half-written.
    """
    key = str(codec or "").lower()
    name = str(container or "").lower()
    if not name:
        return
    allowed = CODEC_COMPATIBLE_CONTAINERS.get(key)
    if allowed is None:
        raise ValueError(f"Unsupported transcode codec: {codec}")
    if name not in allowed:
        raise ValueError(
            f"Container '{name}' cannot hold {key} audio/video. "
            f"Choose Format 'Auto' (which uses .{CODEC_TO_CONTAINER[key]}) "
            f"or one of: {', '.join(sorted(allowed))}."
        )


class TranscodeCancelled(RuntimeError):
    """Raised when the ffmpeg re-encode was cancelled by the user."""


def probe_duration(path: str) -> float:
    """Media duration in seconds, or 0.0 when it cannot be determined."""
    try:
        result = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                path,
            ],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return 0.0
    if result.returncode != 0:
        return 0.0
    try:
        return float(result.stdout.strip())
    except ValueError:
        return 0.0


def build_transcode_command(
    src: str,
    dst: str,
    codec: str,
    *,
    audio_filter: str | None = None,
    media_type: str = "video",
    sample_rate: int | None = None,
) -> list[str]:
    """ffmpeg command re-encoding `src` to `dst`.

    With `audio_filter` set the audio is always re-encoded (a filter cannot
    be combined with `-c:a copy`), and codec "" / "auto" means "normalize
    only": the video stream is copied and the audio keeps a codec matching
    the destination's extension.
    """
    key = str(codec or "").lower()
    if key == "auto":
        key = ""
    cmd = ["ffmpeg", "-nostdin", "-loglevel", "error", "-progress", "pipe:1", "-y"]
    dst_ext = os.path.splitext(dst)[1]

    if key in CODEC_TO_ENCODER:
        encoder = CODEC_TO_ENCODER[key]
        hwaccel = get_hwaccel_input_args()
        if hwaccel and encoder != "libsvtav1":
            cmd += hwaccel
        cmd += ["-i", src]
        cmd += build_video_encode_args(encoder, crf="23")
        audio_args = audio_encoder_args(dst_ext) if audio_filter else ["-c:a", "copy"]
    elif key in AUDIO_CODEC_TO_ENCODER:
        cmd += ["-i", src, "-vn"]
        encoder = AUDIO_CODEC_TO_ENCODER[key]
        audio_args = encoder_args(encoder) if audio_filter else ["-c:a", encoder]
    elif key == "" and audio_filter:
        cmd += ["-i", src]
        cmd += ["-c:v", "copy"] if media_type == "video" else ["-vn"]
        audio_args = audio_encoder_args(dst_ext)
    else:
        raise ValueError(f"Unsupported transcode codec: {codec}")

    if audio_filter:
        rate = output_sample_rate(audio_args, sample_rate)
        cmd += ["-af", audio_filter, "-ar", str(rate)]
    cmd += audio_args
    cmd.append(dst)
    return cmd


def _watch_cancel(proc: "subprocess.Popen[str]", cancel_event: threading.Event) -> None:
    """Kill `proc` as soon as `cancel_event` fires.

    Runs in a daemon thread alongside the progress-reading loop in
    `transcode_file`, so cancellation is observed even when ffmpeg emits no
    further `-progress` output (e.g. a stalled encode) - a stdout-line-driven
    cancel check alone would miss that case. Mirrors `app.cutter.processes._monitor_cancel`.
    """
    while proc.poll() is None:
        if cancel_event.wait(timeout=0.25):
            if proc.poll() is None:
                proc.kill()
            return


def transcode_file(
    src: str,
    dst: str,
    codec: str,
    cancel_event: threading.Event,
    on_progress: Callable[[float], None],
    loudness_target: float | None = None,
    media_type: str = "video",
) -> bool:
    """Re-encode `src` to `dst`, reporting 0-100 progress and honouring cancel.

    With `loudness_target` set this is two-pass loudness normalization: a
    measure pass (reported as 0-50%) and the encode with the measured
    `loudnorm` filter (50-100%). If the loudness cannot be measured (a silent
    file, say) the encode runs without the filter when a codec was chosen;
    for normalize-only (codec "" / "auto") nothing is written and this
    returns False. Otherwise returns True once `dst` is written.
    """
    duration = probe_duration(src)

    if loudness_target is None:
        cmd = build_transcode_command(src, dst, codec)
        _run_ffmpeg(cmd, dst, duration, cancel_event, on_progress)
        return True

    stderr = _run_ffmpeg(
        build_measure_command(src, loudness_target),
        None,
        duration,
        cancel_event,
        lambda p: on_progress(p * 0.5),
    )
    measured = parse_measurement(stderr)
    normalize_only = str(codec or "").lower() in ("", "auto")
    if measured is None:
        logger.warning("Loudness of %s could not be measured", src)
        if normalize_only:
            return False
        cmd = build_transcode_command(src, dst, codec)
    else:
        cmd = build_transcode_command(
            src,
            dst,
            codec,
            audio_filter=normalize_filter(loudness_target, measured),
            media_type=media_type,
            sample_rate=probe_sample_rate(src),
        )
    _run_ffmpeg(cmd, dst, duration, cancel_event, lambda p: on_progress(50.0 + p * 0.5))
    return True


def _run_ffmpeg(
    cmd: list[str],
    dst: str | None,
    duration: float,
    cancel_event: threading.Event,
    on_progress: Callable[[float], None],
) -> str:
    """Run one ffmpeg command, reporting 0-100 progress; return its stderr.

    Progress is elapsed encoded time over total duration, read from ffmpeg's
    `-progress` stream. When the duration is unknown, progress stays at 0
    until the process finishes rather than reporting a fabricated value.

    stderr is redirected to an unbounded temp file rather than a pipe: a
    chatty ffmpeg process could otherwise block on a full pipe buffer (nobody
    drains it while the stdout progress loop runs), which would also stall
    the stdout stream it shares a write path with. A daemon watcher thread
    (`_watch_cancel`) kills the process the moment `cancel_event` fires,
    independent of whether ffmpeg is still emitting progress lines, so
    cancellation stays responsive even on a stalled encode. `dst`, when
    given, is removed on failure or cancellation.
    """
    with tempfile.TemporaryFile(
        mode="w+", encoding="utf-8", errors="replace"
    ) as stderr_file:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=stderr_file,
            text=True,
            bufsize=1,
        )

        watcher = threading.Thread(
            target=_watch_cancel, args=(proc, cancel_event), daemon=True
        )
        watcher.start()

        try:
            for line in proc.stdout or []:
                if cancel_event.is_set():
                    proc.kill()
                    _remove_partial(dst)
                    raise TranscodeCancelled("Cancelled by user")
                line = line.strip()
                if line.startswith("out_time_ms=") and duration > 0:
                    try:
                        seconds = int(line.split("=", 1)[1]) / 1_000_000
                    except ValueError:
                        continue
                    on_progress(min(seconds / duration * 100.0, 100.0))
                elif line == "progress=end":
                    on_progress(100.0)
        finally:
            if proc.poll() is None:
                proc.kill()
            returncode = proc.wait()
            watcher.join(timeout=1.0)

        # A cancel that arrives after ffmpeg already exited successfully is a
        # no-op, not a cancellation: the output is complete and correct, and
        # a killed process never exits 0 on any platform we support. Only
        # treat this as a genuine cancellation when the process didn't
        # actually finish cleanly - deleting a finished file here would be
        # data loss, not cleanup.
        if cancel_event.is_set() and returncode != 0:
            _remove_partial(dst)
            raise TranscodeCancelled("Cancelled by user")

        if returncode != 0:
            stderr_file.seek(0)
            stderr = stderr_file.read()
            _remove_partial(dst)
            raise RuntimeError(
                stderr.strip() or f"ffmpeg exited with code {returncode}"
            )

        stderr_file.seek(0)
        return stderr_file.read()


def _remove_partial(path: str | None) -> None:
    if not path:
        return
    try:
        if os.path.isfile(path):
            os.remove(path)
    except OSError:
        logger.warning("Could not remove partial transcode output %s", path)
