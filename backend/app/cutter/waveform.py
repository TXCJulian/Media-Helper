"""Audio waveform peaks for the cutter timeline."""

import functools
import logging
import struct
import subprocess

from app.cutter.probe import _safe_getmtime, probe_file

logger = logging.getLogger(__name__)


def _extract_window(filepath: str, position: float, window_secs: float = 5.0) -> bytes:
    """Extract a short audio window from a file using fast seek."""
    cmd = [
        "ffmpeg",
        "-loglevel",
        "error",
        "-ss",
        str(position),
        "-t",
        str(window_secs),
        "-i",
        filepath,
        "-ac",
        "1",
        "-ar",
        "8000",
        "-f",
        "f32le",
        "pipe:1",
    ]
    try:
        result = subprocess.run(cmd, capture_output=True, timeout=30, check=False)
    except subprocess.TimeoutExpired:
        logger.warning(
            "Waveform sample timed out at %.2fs for %s",
            position,
            filepath,
        )
        return b""
    if result.returncode != 0:
        logger.warning(
            "Waveform extraction failed at %.2fs for %s: %s",
            position,
            filepath,
            result.stderr.decode(errors="replace").strip(),
        )
        return b""  # Skip failed windows gracefully
    return result.stdout


@functools.lru_cache(maxsize=50)
def _waveform_cached(filepath: str, mtime: float, num_peaks: int) -> list[float]:
    """Cached waveform generator using sampling windows for large files."""
    info = probe_file(filepath)
    duration = info["duration"]

    if duration <= 0:
        return [0.0] * num_peaks

    # For short files (<= 120s), decode the whole thing directly
    if duration <= 120:
        cmd = [
            "ffmpeg",
            "-loglevel",
            "warning",
            "-i",
            filepath,
            "-ac",
            "1",
            "-ar",
            "8000",
            "-f",
            "f32le",
            "pipe:1",
        ]
        try:
            result = subprocess.run(cmd, capture_output=True, timeout=120, check=False)
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(f"ffmpeg waveform timed out for {filepath}") from exc
        if result.returncode != 0:
            raise RuntimeError(
                f"ffmpeg waveform failed: {result.stderr.decode(errors='replace')}"
            )
        raw = result.stdout
    else:
        # Sample N windows spread across the file using fast seek
        num_windows = 20
        window_secs = 5.0
        raw = b""
        for i in range(num_windows):
            position = (i / num_windows) * duration
            raw += _extract_window(filepath, position, window_secs)

    num_samples = len(raw) // 4
    if num_samples == 0:
        return [0.0] * num_peaks

    samples = struct.unpack(f"<{num_samples}f", raw[: num_samples * 4])

    bucket_size = max(1, num_samples // num_peaks)
    peaks: list[float] = []
    for i in range(num_peaks):
        start = i * bucket_size
        end = min(start + bucket_size, num_samples)
        if start >= num_samples:
            peaks.append(0.0)
        else:
            peak = max(abs(s) for s in samples[start:end])
            peaks.append(peak)

    # Normalize to 0.0-1.0
    max_peak = max(peaks) if peaks else 1.0
    if max_peak > 0:
        peaks = [p / max_peak for p in peaks]

    return peaks


def generate_waveform(filepath: str, num_peaks: int = 2000) -> list[float]:
    """Generate a normalized waveform peak list from an audio/video file.

    Uses ffmpeg to extract mono PCM f32le audio at 8kHz,
    then buckets samples and takes the max absolute value per bucket. Results
    are cached (bounded LRU, max 50 entries) by (filepath, mtime) to avoid
    regeneration.
    """
    mtime = _safe_getmtime(filepath)
    return _waveform_cached(filepath, mtime, num_peaks)
