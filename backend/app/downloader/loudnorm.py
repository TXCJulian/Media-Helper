"""Pure helpers for two-pass EBU R128 loudness normalization.

Pass 1 measures the file with ffmpeg's loudnorm; pass 2 applies a single
constant `volume` gain computed from those measurements, so the music is
turned up or down evenly rather than being compressed on the fly (which
single-pass loudnorm does, and loudnorm's "linear" mode silently falls back
to, and which can pump).
"""

import json
import math
import subprocess
from typing import Any

DEFAULT_TARGET = -18.0
MIN_TARGET = -30.0
MAX_TARGET = -5.0
TRUE_PEAK = -1.5
LOUDNESS_RANGE = 11
LOSSY_BITRATE = "192k"
FALLBACK_SAMPLE_RATE = 48000

_ENCODER_BY_EXTENSION = {
    "mp3": "libmp3lame",
    "m4a": "aac",
    "aac": "aac",
    "mp4": "aac",
    "mov": "aac",
    "mkv": "aac",
    "opus": "libopus",
    "ogg": "libopus",
    "webm": "libopus",
    "flac": "flac",
    "wav": "pcm_s16le",
}
LOSSY_ENCODERS = frozenset({"libmp3lame", "aac", "libopus"})
_MEASURED_KEYS = frozenset(
    {"input_i", "input_tp", "input_lra", "input_thresh", "target_offset"}
)


def loudness_target_from(options: dict[str, Any]) -> float | None:
    """The target LUFS for a job, or None when normalization is off."""
    if not options.get("normalize_loudness"):
        return None
    if str(options.get("type") or "video").lower() == "thumbnail":
        return None
    try:
        target = float(options.get("loudness_target"))
    except (TypeError, ValueError):
        return DEFAULT_TARGET
    if not math.isfinite(target):
        return DEFAULT_TARGET
    return min(max(target, MIN_TARGET), MAX_TARGET)


def encoder_args(encoder: str) -> list[str]:
    args = ["-c:a", encoder]
    if encoder in LOSSY_ENCODERS:
        args += ["-b:a", LOSSY_BITRATE]
    return args


def audio_encoder_args(extension: str) -> list[str]:
    """ffmpeg audio encoder args matching a file extension (no dot)."""
    key = str(extension or "").lower().lstrip(".")
    return encoder_args(_ENCODER_BY_EXTENSION.get(key, "aac"))


def output_sample_rate(encoder_args: list[str], source_rate: int | None) -> int:
    # loudnorm resamples to 192 kHz internally, so the rate must be set
    # explicitly. libopus only accepts 48/24/16/12/8 kHz.
    if "libopus" in encoder_args:
        return FALLBACK_SAMPLE_RATE
    return source_rate or FALLBACK_SAMPLE_RATE


def probe_sample_rate(path: str) -> int | None:
    """Sample rate of the first audio stream, or None when unknown."""
    try:
        result = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-select_streams",
                "a:0",
                "-show_entries",
                "stream=sample_rate",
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
        return None
    if result.returncode != 0:
        return None
    try:
        rate = int(result.stdout.strip().splitlines()[0])
    except (ValueError, IndexError):
        return None
    return rate if rate > 0 else None


def _base_filter(target: float) -> str:
    return f"loudnorm=I={target}:TP={TRUE_PEAK}:LRA={LOUDNESS_RANGE}"


def build_measure_command(src: str, target: float) -> list[str]:
    return [
        "ffmpeg",
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "info",
        "-progress",
        "pipe:1",
        "-i",
        src,
        "-vn",
        "-af",
        f"{_base_filter(target)}:print_format=json",
        "-f",
        "null",
        "-",
    ]


def parse_measurement(stderr: str) -> dict[str, str] | None:
    """The last JSON block loudnorm printed, or None if unusable/silent."""
    text = stderr or ""
    end = text.rfind("}")
    while end != -1:
        start = text.rfind("{", 0, end)
        while start != -1:
            try:
                data = json.loads(text[start : end + 1])
            except ValueError:
                start = text.rfind("{", 0, start)
                continue
            if not isinstance(data, dict) or not _MEASURED_KEYS <= data.keys():
                return None
            try:
                if not math.isfinite(float(data.get("input_i"))):
                    return None
            except (TypeError, ValueError):
                return None
            return {str(k): str(v) for k, v in data.items()}
        end = text.rfind("}", 0, end)
    return None


def normalize_filter(target: float, measured: dict[str, str]) -> str:
    """Pass-2 filter: one constant gain, so the music is never compressed.

    loudnorm's own `linear=true` pass silently switches to dynamic mode when
    the track's loudness range exceeds LRA or the needed boost would push
    peaks past TP - exactly the wide-range and quiet-but-peaky theme songs
    this exists for. A plain `volume` gain never does. Turning down is always
    applied in full; a boost stops where peaks would pass TRUE_PEAK, so such
    a track ends up a little quieter than the target rather than squashed.
    """
    gain = target - float(measured["input_i"])
    if gain > 0:
        headroom = max(TRUE_PEAK - float(measured["input_tp"]), 0.0)
        gain = min(gain, headroom)
    return f"volume={gain:.2f}dB"
