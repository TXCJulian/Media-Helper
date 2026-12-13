"""ffmpeg command for on-demand HLS preview segments.

One ffmpeg per session writes the video rendition (H.264 8-bit, at most
1080p, SDR BT.709, keyframe every ``SEGMENT_SECONDS``) and one AAC stereo
rendition per audio stream as fMP4 segments, starting at a given segment.

Layout under ``out_dir``::

    <rendition>/init.mp4
    <rendition>/<n>.m4s
    ffmpeg_<rendition>.m3u8   (ffmpeg's own playlists; not served)

``<rendition>`` is ``video`` or ``audio<stream index>``.

Splicing across restarts: the input is seeked accurately to ``4n`` (input
``-ss``, relative to the file's start), so the encoder's timestamps start at
0 there; keyframes are forced at every multiple of 4 s of that encoder time,
and ``-output_ts_offset 4n`` shifts the muxed timeline so segment ``n``
starts at exactly ``4n`` and is numbered ``n``.

The tail: every rendition must hold media up to the playlist end, or its last
segment is empty (ffmpeg 9.1 writes a fragment without samples) or missing
(possible with other muxer versions), and hls.js then stalls before the end
instead of ending the stream.  Streams rarely end together, so the video is
padded by repeating its last frame and audio with silence, and the output is
cut at the playlist end (``-t``).  A tail shorter than ``MIN_TAIL_SECONDS``
may hold no frame at all, so it is left out of the playlist.
"""

import logging
import math
import os

from app.core import hwaccel

logger = logging.getLogger(__name__)

SEGMENT_SECONDS = 4
# Shortest last segment kept in the playlist: longer than one frame of any
# common video frame rate and one audio frame.
MIN_TAIL_SECONDS = 0.1

_PAD_VIDEO = "tpad=stop_mode=clone:stop=-1"
_PAD_AUDIO = "apad"

_MAX_HEIGHT = 1080
_X264_PRESET = "superfast"
_VIDEO_QUALITY = "23"
_AUDIO_BITRATE = "160k"
_AUDIO_CHANNELS = "2"

# Options for the fMP4 muxer inside the hls muxer: ffmpeg's defaults
# (frag_custom+dash+delay_moov) plus absolute fragment times.  Without them a
# run's start offset (-output_ts_offset) lives in the init segment's edit
# list and the fragments carry tfdt 0; the init segment is served from
# whichever run produced it first, so segments of a restarted run would play
# at the wrong time.  Here the init segment is identical for every run and
# each fragment carries its own time.
_FMP4_SEGMENT_OPTIONS = (
    "use_editlist=0:movflags=+frag_custom+dash+delay_moov"
    "+frag_discont+negative_cts_offsets"
)

# Codecs every supported GPU decodes (NVDEC since Pascal, VAAPI on current
# Intel/AMD).  Only these keep frames in GPU memory: for anything else ffmpeg
# may fall back to software decoding, and GPU-only filters would then fail.
_GPU_FRAME_CODECS = {"h264", "hevc", "h265", "mpeg2video", "vp9"}

# Forced keyframes must be IDR so every segment decodes on its own.
_FORCED_IDR_ARGS = {
    "h264_nvenc": ["-forced-idr", "1"],
    "h264_qsv": ["-forced_idr", "1"],
    "h264_amf": ["-forced_idr", "1"],
}

# Software pixel format each encoder takes when frames are in system memory.
_SW_PIX_FMT = {
    "libx264": "yuv420p",
    "h264_nvenc": "yuv420p",
    "h264_qsv": "nv12",
    "h264_amf": "nv12",
    "h264_vaapi": "nv12",
}


def playlist_end(duration: float) -> float:
    """End of the preview playlist for a source with *duration* s of content.

    The content length, minus a last segment shorter than ``MIN_TAIL_SECONDS``
    (which also absorbs float noise just above a multiple of the grid).
    """
    if not math.isfinite(duration) or duration <= 0:
        return 0.0
    full = int(duration // SEGMENT_SECONDS)
    remainder = round(duration - full * SEGMENT_SECONDS, 3)
    if remainder < MIN_TAIL_SECONDS:
        return float(full * SEGMENT_SECONDS)
    return float(duration)


def audio_rendition_name(stream: dict) -> str:
    """Rendition name of an audio stream from ``probe_file``."""
    return f"audio{int(stream['index'])}"


def _output_size(info: dict) -> tuple[int, int] | None:
    """Target display size, or None when the source needs no scaling.

    Caps the displayed height (after rotation, which ffmpeg applies before
    our filters) at 1080, keeps the aspect ratio with an even width, and
    never upscales.  Odd source dimensions are trimmed to even for 4:2:0.
    """
    width = int(info.get("width") or 0)
    height = int(info.get("height") or 0)
    if width <= 0 or height <= 0:
        return None
    if int(info.get("rotation") or 0) % 180 == 90:
        width, height = height, width
    if height > _MAX_HEIGHT:
        out_w = max(2, round(width * _MAX_HEIGHT / height / 2) * 2)
        return out_w, _MAX_HEIGHT
    if width % 2 or height % 2:
        return width - width % 2, height - height % 2
    return None


def _option_value(args: list[str], flag: str) -> str:
    """Return the value following ``flag`` in an argument list."""
    return args[args.index(flag) + 1]


def _without_option(args: list[str], flag: str) -> list[str]:
    """Drop ``flag`` and its value from an argument list."""
    out: list[str] = []
    skip = False
    for arg in args:
        if skip:
            skip = False
            continue
        if arg == flag:
            skip = True
            continue
        out.append(arg)
    return out


def _video_args(info: dict, filepath: str) -> tuple[list[str], list[str]]:
    """Return ``(input_args, output_args)`` for the video rendition."""
    encoder = hwaccel.resolve_video_encoder("libx264")
    backend = hwaccel.get_backend() if encoder != "libx264" else "off"

    route = "none"
    if info.get("is_hdr"):
        route = hwaccel.get_tonemap_route()
        if route == "none":
            logger.warning(
                "No working HDR tone-map route: the preview of this HDR source "
                "will look washed out"
            )
    if backend == "vaapi" and route == "opencl":
        # Both want to be the filter device; tone-map on OpenCL, encode on CPU.
        encoder, backend = "libx264", "off"

    size = _output_size(info)
    rotated = int(info.get("rotation") or 0) % 360 != 0
    codec = str(info.get("video_codec") or "").lower()

    if encoder == "libx264":
        encode = [
            "-c:v",
            "libx264",
            "-preset",
            _X264_PRESET,
            "-crf",
            _VIDEO_QUALITY,
            "-pix_fmt",
            "yuv420p",
        ]
        hw_input: list[str] = []
        hw_decode = False
    else:
        encode = hwaccel.build_video_encode_args(
            "libx264",
            crf=_VIDEO_QUALITY,
            preset=_X264_PRESET,
            pix_fmt="yuv420p",
        )
        encode = _without_option(encode, "-vf")  # vaapi upload goes in our chain
        hw_input = hwaccel.get_hwaccel_input_args()
        hw_decode = bool(hw_input) and hwaccel.hw_decode_works(
            filepath, codec, str(info.get("video_pix_fmt") or "")
        )
        if hw_input and not hw_decode:
            # Software decode; VAAPI still needs its device for hwupload.
            hw_input = (
                ["-vaapi_device", _option_value(hw_input, "-vaapi_device")]
                if "-vaapi_device" in hw_input
                else []
            )

    # Keep decoded frames on the GPU when a GPU filter has work to do and the
    # decoder is reliably hardware (otherwise frames come back to system
    # memory, as in the classic preview).
    gpu_frames = (
        hw_decode
        and not rotated
        and codec in _GPU_FRAME_CODECS
        and (
            (backend == "nvidia" and route == "none" and size is not None)
            or (
                backend == "vaapi"
                and route in ("none", "vaapi")
                and (size is not None or route == "vaapi")
            )
        )
    )

    filters: list[str] = []
    if gpu_frames:
        hw_input = _without_option(hw_input, "-hwaccel_output_format")
        if backend == "nvidia":
            hw_input += ["-hwaccel_output_format", "cuda"]
            filters.append(f"scale_cuda=w={size[0]}:h={size[1]}:format=nv12")
        else:
            hw_input += ["-hwaccel_output_format", "vaapi"]
            if route == "vaapi":
                filters.append(hwaccel.TONEMAP_VAAPI_FILTER)
            if size:
                filters.append(f"scale_vaapi=w={size[0]}:h={size[1]}:format=nv12")
        # Frames already are GPU surfaces in the encoder's format.
        encode = _without_option(encode, "-pix_fmt")
    else:
        # Software frames (hardware decode, if any, downloads automatically).
        hw_input = _without_option(hw_input, "-hwaccel_output_format")
        out_fmt = _SW_PIX_FMT.get(encoder, "yuv420p")
        if route != "none":
            if route != "vaapi" or "-vaapi_device" not in hw_input:
                hw_input += hwaccel.tonemap_device_args(route)
            filters += hwaccel.tonemap_filters(route, out_fmt, size)
        elif size:
            filters.append(f"scale=w={size[0]}:h={size[1]}")
        if encoder == "h264_vaapi":
            if not filters or filters[-1] != "format=nv12":
                filters.append("format=nv12")
            filters.append("hwupload")
            encode = _without_option(encode, "-pix_fmt")

    # Pad first: the clones then take the same route as every other frame.
    # tpad's clone mode accepts any pixel format, hardware frames included.
    filters.insert(0, _PAD_VIDEO)

    output = list(encode)
    # No B-frames: with the edit list gone (see _FMP4_SEGMENT_OPTIONS) the
    # reorder delay would start video 1-2 frames late.  A generic encoder
    # option, so every encoder name above accepts it.
    output += ["-bf", "0"]
    output += _FORCED_IDR_ARGS.get(encoder, [])
    output += ["-vf", ",".join(filters)]
    output += ["-force_key_frames", f"expr:gte(t,n_forced*{SEGMENT_SECONDS})"]
    return hw_input, output


def build_hls_command(
    filepath: str,
    info: dict,
    start_segment: int,
    out_dir: str,
    end: float | None = None,
) -> list[str]:
    """Build the ffmpeg command that writes HLS segments from *start_segment* on.

    *info* is ``probe_file(filepath)``.  Segment ``n`` covers ``[4n, 4n+4)``
    on the preview timeline (the source's own ``start_time`` is not added).
    *end* is the playlist end (``playlist_end`` of the content length); it
    defaults to that of the probed duration.
    """
    start = int(start_segment) * SEGMENT_SECONDS
    if end is None:
        try:
            end = playlist_end(float(info.get("duration") or 0.0))
        except (TypeError, ValueError):
            end = 0.0
    if not end > start:
        raise ValueError(f"Segment {start_segment} starts at or after the end")
    has_video = info.get("video_codec") is not None
    audio_streams = list(info.get("audio_streams") or [])
    if not has_video and not audio_streams:
        raise ValueError("Source has neither video nor audio streams")

    input_args: list[str] = []
    video_out: list[str] = []
    if has_video:
        input_args, video_out = _video_args(info, filepath)

    cmd = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "warning", "-y"]
    cmd += input_args
    # Input seek is relative to the file's start; accurate seek is ffmpeg's
    # default, so output timestamps begin at 0 exactly at the seek point.
    cmd += ["-ss", f"{start:.3f}", "-i", filepath]

    stream_map: list[str] = []
    renditions: list[str] = []
    if has_video:
        cmd += ["-map", "0:V:0"]  # capital V: skip attached pictures
        stream_map.append("v:0,agroup:aud,name:video")
        renditions.append("video")
    for i, stream in enumerate(audio_streams):
        name = audio_rendition_name(stream)
        cmd += ["-map", f"0:{int(stream['index'])}"]
        stream_map.append(f"a:{i},agroup:aud,name:{name}")
        renditions.append(name)

    cmd += video_out
    for i in range(len(audio_streams)):
        cmd += [
            f"-c:a:{i}",
            "aac",
            f"-ac:a:{i}",
            _AUDIO_CHANNELS,
            f"-b:a:{i}",
            _AUDIO_BITRATE,
            f"-filter:a:{i}",
            _PAD_AUDIO,
        ]
    # Padded streams never end on their own: the cut is mandatory.
    cmd += ["-t", f"{end - start:.3f}"]

    # ffmpeg's hls muxer derives the init segment's directory from the
    # playlist path by its last "/", so use forward slashes on Windows too.
    base = out_dir.replace(os.sep, "/") if os.sep != "/" else out_dir
    # Relative to the playlists' directory (out_dir).  The muxer substitutes
    # %v in the init name only when there are several renditions.
    init_name = "%v/init.mp4" if len(renditions) > 1 else f"{renditions[0]}/init.mp4"

    cmd += [
        "-output_ts_offset",
        str(start),
        "-f",
        "hls",
        "-hls_time",
        str(SEGMENT_SECONDS),
        "-hls_segment_type",
        "fmp4",
        "-hls_playlist_type",
        "event",
        "-hls_segment_options",
        _FMP4_SEGMENT_OPTIONS,
        "-hls_flags",
        "temp_file",
        "-start_number",
        str(int(start_segment)),
        "-hls_fmp4_init_filename",
        init_name,
        "-hls_segment_filename",
        f"{base}/%v/%d.m4s",
        "-var_stream_map",
        " ".join(stream_map),
        f"{base}/ffmpeg_%v.m3u8",
    ]
    return cmd
