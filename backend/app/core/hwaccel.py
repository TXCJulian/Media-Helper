"""FFmpeg hardware-accelerated video encoding detection and argument building.

Auto-detects available GPU encoders (NVIDIA NVENC, Intel QSV, AMD AMF, VAAPI)
at startup and transparently substitutes them for CPU encoders in FFmpeg commands.

Set ``HWACCEL=off`` to force CPU-only encoding.
"""

import logging
import subprocess
import threading

from app.core import config

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Module-level cached state (set once by detect_gpu)
# ---------------------------------------------------------------------------
_backend: str = "off"  # "nvidia" | "intel" | "amd" | "vaapi" | "off"
_available_encoders: set[str] = set()
_detected = False  # True once detect_gpu() has completed
_detect_lock = threading.Lock()  # Serializes lazy detection
_tonemap_route: str | None = None  # set once by get_tonemap_route()
# (backend, codec, pix_fmt) -> whether the GPU decodes it (hw_decode_works)
_hw_decode_ok: dict[tuple[str, str, str], bool] = {}
_hw_decode_lock = threading.Lock()
# One lock per (backend, codec, pix_fmt): a slow probe of one kind of stream
# must not hold up encoder launches for other kinds.
_hw_decode_key_locks: dict[tuple[str, str, str], threading.Lock] = {}
_HW_DECODE_PROBE_TIMEOUT = 15

# ---------------------------------------------------------------------------
# GPU encoder mapping: CPU encoder -> {backend -> GPU encoder}
# ---------------------------------------------------------------------------
_GPU_ENCODER_MAP: dict[str, dict[str, str]] = {
    "libx264": {
        "nvidia": "h264_nvenc",
        "intel": "h264_qsv",
        "amd": "h264_amf",
        "vaapi": "h264_vaapi",
    },
    "libx265": {
        "nvidia": "hevc_nvenc",
        "intel": "hevc_qsv",
        "amd": "hevc_amf",
        "vaapi": "hevc_vaapi",
    },
    "libvpx-vp9": {
        "intel": "vp9_qsv",
        "vaapi": "vp9_vaapi",
    },
    "libsvtav1": {
        "nvidia": "av1_nvenc",
        "amd": "av1_amf",
    },
}

# All GPU encoder names we know about (for parsing ffmpeg -encoders output)
_ALL_GPU_ENCODERS: set[str] = set()
for _backends in _GPU_ENCODER_MAP.values():
    _ALL_GPU_ENCODERS.update(_backends.values())

# Which GPU encoders belong to each backend
_BACKEND_ENCODERS: dict[str, set[str]] = {}
for _backends in _GPU_ENCODER_MAP.values():
    for _be, _gpu_enc in _backends.items():
        _BACKEND_ENCODERS.setdefault(_be, set()).add(_gpu_enc)

# Detection priority order
_DETECTION_ORDER = ("nvidia", "intel", "amd", "vaapi")

# Minimum required encoder per backend (H.264 is the baseline)
_MIN_ENCODER = {
    "nvidia": "h264_nvenc",
    "intel": "h264_qsv",
    "amd": "h264_amf",
    "vaapi": "h264_vaapi",
}

# ---------------------------------------------------------------------------
# Quality parameter translation per backend
# ---------------------------------------------------------------------------
_QUALITY_PARAMS: dict[str, dict] = {
    "nvidia": {
        "crf_flag": "-cq",
        "preset_flag": "-preset",
        "preview_preset": "p1",
        "pix_fmt": "yuv420p",
    },
    "intel": {
        "crf_flag": "-global_quality",
        "preset_flag": "-preset",
        "preview_preset": "veryfast",
        "pix_fmt": None,  # QSV uses hwaccel_output_format; no software pix_fmt needed
    },
    "amd": {
        "crf_flag": None,  # AMF uses -rc/-qp_i/-qp_p instead
        "preset_flag": "-quality",
        "preview_preset": "speed",
        "pix_fmt": "nv12",
    },
    "vaapi": {
        "crf_flag": "-global_quality",
        "preset_flag": None,
        "preview_preset": None,
        "pix_fmt": None,  # VAAPI uses -vf filter chain instead
    },
}

# ---------------------------------------------------------------------------
# HW decode input args per backend (inserted before -i)
# ---------------------------------------------------------------------------
_HWACCEL_INPUT_ARGS: dict[str, list[str]] = {
    "nvidia": ["-hwaccel", "cuda"],
    "intel": ["-hwaccel", "qsv", "-hwaccel_output_format", "qsv"],
    "amd": ["-hwaccel", "auto"],
    "vaapi": ["-hwaccel", "vaapi", "-vaapi_device", config.VAAPI_DEVICE],
    "off": [],
}

# hw_decode_works probes with the arguments of the GPU-frame encode path
# (app.cutter.hls_encode): frames stay on the GPU, so a stream the decoder
# cannot handle fails instead of silently decoding in software.
_HW_DECODE_PROBE_ARGS: dict[str, list[str]] = {
    "nvidia": ["-hwaccel", "cuda", "-hwaccel_output_format", "cuda"],
    "vaapi": [
        "-hwaccel",
        "vaapi",
        "-vaapi_device",
        config.VAAPI_DEVICE,
        "-hwaccel_output_format",
        "vaapi",
    ],
}
_HW_DECODE_PROBE_FILTER: dict[str, list[str]] = {
    "nvidia": ["-vf", "scale_cuda=format=nv12"],
    "vaapi": ["-vf", "scale_vaapi=format=nv12"],
}


# ---------------------------------------------------------------------------
# Detection
# ---------------------------------------------------------------------------
def _query_encoders() -> set[str]:
    """Run ``ffmpeg -encoders`` and return the set of available encoder names."""
    try:
        result = subprocess.run(
            ["ffmpeg", "-encoders", "-hide_banner"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        output = result.stdout + result.stderr
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return set()

    found: set[str] = set()
    for line in output.splitlines():
        stripped = line.strip()
        # Encoder lines look like: " V..... h264_nvenc           NVIDIA ..."
        parts = stripped.split()
        if len(parts) >= 2:
            name = parts[1]
            if name in _ALL_GPU_ENCODERS:
                found.add(name)
    return found


def _probe_encoder(encoder: str, backend: str | None = None) -> bool:
    """Run a tiny test encode to verify the GPU encoder actually works.

    Uses 256x256 because some HW encoders (e.g. NVENC) enforce a minimum
    resolution, and a single frame at 1 fps to keep it fast.
    """
    try:
        pre_input: list[str] = []
        vf_args: list[str] = []
        if backend == "vaapi":
            pre_input = ["-hwaccel", "vaapi", "-vaapi_device", config.VAAPI_DEVICE]
            vf_args = ["-vf", "format=nv12,hwupload"]

        result = subprocess.run(
            [
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "error",
                *pre_input,
                "-f",
                "lavfi",
                "-i",
                "color=black:s=256x256:d=0.1:r=1",
                *vf_args,
                "-c:v",
                encoder,
                "-f",
                "null",
                "-",
            ],
            capture_output=True,
            timeout=15,
            check=False,
        )
        return result.returncode == 0
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return False


def _ensure_detected() -> None:
    """Block until GPU detection has completed (lazy trigger)."""
    if _detected:
        return
    with _detect_lock:
        if _detected:
            return
        detect_gpu()


def detect_gpu() -> None:
    """Detect available GPU encoding backend.

    Safe to call from a background thread at startup.  Public API
    functions call ``_ensure_detected()`` lazily, so the server can
    start accepting requests immediately while detection runs in the
    background.
    """
    global _backend, _available_encoders, _detected

    try:
        if config.HWACCEL == "off":
            _backend = "off"
            logger.info("Hardware acceleration disabled via HWACCEL=off")
            return

        if config.HWACCEL and config.HWACCEL != "off":
            logger.warning(
                "Unrecognized HWACCEL value '%s' - ignoring, proceeding with auto-detection",
                config.HWACCEL,
            )

        _available_encoders = _query_encoders()
        if not _available_encoders:
            _backend = "off"
            logger.info("Hardware acceleration: no GPU encoders found, using CPU")
            return

        # Try backends in priority order
        for be in _DETECTION_ORDER:
            min_enc = _MIN_ENCODER[be]
            if min_enc in _available_encoders:
                # Verify with a test encode
                if _probe_encoder(min_enc, backend=be):
                    _backend = be
                    # Probe each encoder individually - some (e.g. vp9_qsv)
                    # are reported as available but fail on actual hardware.
                    be_encoders = _BACKEND_ENCODERS.get(be, set())
                    candidates = _available_encoders & be_encoders
                    probed: set[str] = set()
                    for enc in candidates:
                        if enc == min_enc:
                            probed.add(enc)  # already verified above
                        elif _probe_encoder(enc, backend=be):
                            probed.add(enc)
                        else:
                            logger.info(
                                "GPU encoder %s probe failed - will use CPU fallback",
                                enc,
                            )
                    _available_encoders = probed
                    logger.info(
                        "Hardware acceleration: %s (encoders: %s)",
                        be,
                        ", ".join(sorted(probed)),
                    )
                    return
                else:
                    logger.debug(
                        "GPU encoder %s reported available but probe failed, skipping %s",
                        min_enc,
                        be,
                    )

        _backend = "off"
        logger.info(
            "Hardware acceleration: GPU encoders found but none passed probe, using CPU"
        )
    finally:
        _detected = True


# ---------------------------------------------------------------------------
# HDR -> SDR (BT.709) tone mapping
# ---------------------------------------------------------------------------
# Output color settings shared by every route.
_TONEMAP_LIBPLACEBO = (
    "colorspace=bt709:color_primaries=bt709:color_trc=bt709:range=tv:tonemapping=auto"
)
TONEMAP_VAAPI_FILTER = (
    "tonemap_vaapi=format=nv12:matrix=bt709:primaries=bt709:transfer=bt709"
)
_TONEMAP_OPENCL_FILTER = (
    "tonemap_opencl=tonemap=hable:desat=0:t=bt709:m=bt709:p=bt709:r=tv:format=nv12"
)
_OPENCL_DEVICE_ARGS = ["-init_hw_device", "opencl=ocl", "-filter_hw_device", "ocl"]

# Tiny 10-bit PQ/BT.2020-tagged source each route is probed with.
_TONEMAP_PROBE_SOURCE = (
    "color=c=black:s=64x64,format=yuv420p10le,"
    "setparams=color_trc=smpte2084:colorspace=bt2020nc:color_primaries=bt2020"
)
_TONEMAP_PROBE_TIMEOUT = 20  # libplacebo/OpenCL device init can take a few seconds


def tonemap_device_args(route: str) -> list[str]:
    """Input-side args (before ``-i``) a software-frame tone-map *route* needs."""
    if route == "vaapi":
        return ["-vaapi_device", config.VAAPI_DEVICE]
    if route == "opencl":
        return list(_OPENCL_DEVICE_ARGS)
    return []


def tonemap_filters(
    route: str,
    out_fmt: str = "yuv420p",
    size: tuple[int, int] | None = None,
) -> list[str]:
    """Filters that tone-map software HDR frames to BT.709 SDR in *out_fmt*.

    *size* ``(w, h)`` also scales, in the route's own scaler where it has
    one (libplacebo, scale_vaapi, zscale).  The vaapi and opencl routes
    upload to their device (see :func:`tonemap_device_args`) and download
    again.  Returns ``[]`` for ``"none"``.
    """
    if route == "libplacebo":
        dims = f"w={size[0]}:h={size[1]}:" if size else ""
        return [f"libplacebo={dims}{_TONEMAP_LIBPLACEBO}:format={out_fmt}"]
    if route == "vaapi":
        chain = ["format=p010", "hwupload", TONEMAP_VAAPI_FILTER]
        if size:
            chain.append(f"scale_vaapi=w={size[0]}:h={size[1]}")
        chain += ["hwdownload", "format=nv12"]
    elif route == "opencl":
        chain = [f"scale=w={size[0]}:h={size[1]}"] if size else []
        chain += [
            "format=p010",
            "hwupload",
            _TONEMAP_OPENCL_FILTER,
            "hwdownload",
            "format=nv12",
        ]
    elif route == "zscale":
        dims = f"w={size[0]}:h={size[1]}:" if size else ""
        chain = [
            f"zscale={dims}t=linear:npl=100",
            "format=gbrpf32le",
            "zscale=p=bt709",
            "tonemap=tonemap=hable:desat=0",
            "zscale=t=bt709:m=bt709:r=tv",
        ]
    else:
        return []
    if chain[-1] != f"format={out_fmt}":
        chain.append(f"format={out_fmt}")
    return chain


def _tonemap_candidates() -> tuple[str, ...]:
    """Routes to probe, best first.  GPU routes are skipped with HWACCEL=off."""
    if config.HWACCEL == "off":
        return ("zscale",)
    if _backend in ("vaapi", "intel"):
        return ("libplacebo", "vaapi", "opencl", "zscale")
    return ("libplacebo", "opencl", "zscale")


def _probe_tonemap(route: str) -> bool:
    """Run one tiny tone-map through *route*; True if ffmpeg succeeds."""
    try:
        result = subprocess.run(
            [
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "error",
                *tonemap_device_args(route),
                "-f",
                "lavfi",
                "-i",
                _TONEMAP_PROBE_SOURCE,
                "-frames:v",
                "1",
                "-vf",
                ",".join(tonemap_filters(route)),
                "-f",
                "null",
                "-",
            ],
            capture_output=True,
            timeout=_TONEMAP_PROBE_TIMEOUT,
            check=False,
        )
        return result.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def detect_tonemap_route() -> str:
    """Probe the tone-map routes in preference order; ``"none"`` if none work."""
    for route in _tonemap_candidates():
        if _probe_tonemap(route):
            logger.info("HDR tone mapping: %s", route)
            return route
        logger.info("HDR tone-map route %s probe failed", route)
    logger.warning("HDR tone mapping unavailable: HDR previews will look washed out")
    return "none"


def get_tonemap_route() -> str:
    """Return the cached tone-map route, probing it on first use.

    One of ``"libplacebo"``, ``"vaapi"``, ``"opencl"``, ``"zscale"``, ``"none"``.
    Never raises.
    """
    global _tonemap_route
    if _tonemap_route is not None:
        return _tonemap_route
    _ensure_detected()  # the vaapi route depends on the backend
    with _detect_lock:
        if _tonemap_route is None:
            try:
                _tonemap_route = detect_tonemap_route()
            except Exception:
                logger.exception("HDR tone-map route detection failed")
                _tonemap_route = "none"
        return _tonemap_route


def warm_up() -> None:
    """Background startup detection: GPU backend, then the tone-map route."""
    _ensure_detected()
    get_tonemap_route()


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------
def get_backend() -> str:
    """Return the detected backend name (e.g. ``"nvidia"``, ``"off"``)."""
    _ensure_detected()
    return _backend


def resolve_video_encoder(cpu_encoder: str) -> str:
    """Return the GPU encoder for *cpu_encoder*, or the original if unavailable."""
    _ensure_detected()
    if _backend == "off":
        return cpu_encoder
    mapping = _GPU_ENCODER_MAP.get(cpu_encoder)
    if not mapping:
        return cpu_encoder
    gpu_enc = mapping.get(_backend)
    if gpu_enc and gpu_enc in _available_encoders:
        return gpu_enc
    return cpu_encoder


def blacklist_encoder(gpu_encoder: str) -> None:
    """Remove a GPU encoder at runtime after it fails on real media.

    This prevents repeated failures for the same encoder without
    disabling the entire backend.
    """
    global _available_encoders
    if gpu_encoder in _available_encoders:
        _available_encoders = _available_encoders - {gpu_encoder}
        logger.warning(
            "Runtime blacklist: GPU encoder %s removed (will use CPU fallback)",
            gpu_encoder,
        )


def get_hwaccel_input_args() -> list[str]:
    """Return FFmpeg input-side args for HW decoding (insert before ``-i``)."""
    _ensure_detected()
    return list(_HWACCEL_INPUT_ARGS.get(_backend, []))


def hw_decode_works(filepath: str, codec: str, pix_fmt: str) -> bool:
    """Return True if the GPU backend can decode this kind of video stream.

    ``-hwaccel`` is not a fallback: when the GPU lacks the decoder (AV1 on a
    Pascal card, 10-bit H.264 on any NVDEC, ...) ffmpeg may decode no video
    at all and hang.  So decode one frame of *filepath* with ``-xerror`` the
    first time a (backend, codec, pixel format) combination is seen, and
    cache the answer.  The probe uses the input arguments of the GPU-frame
    encode path (``_HW_DECODE_PROBE_ARGS``): plain ``-hwaccel cuda`` quietly
    falls back to software decoding, so it would pass for streams NVDEC
    cannot decode.  An error counts as "no"; it is cached only when the
    same frame decodes in software, which puts the fault on the GPU (a broken
    first frame says nothing about it).  A timeout counts as "no" for this
    call only (a slow file on network storage says nothing about the GPU).
    """
    _ensure_detected()
    backend = _backend
    hw_args = _HW_DECODE_PROBE_ARGS.get(backend) or _HWACCEL_INPUT_ARGS.get(backend, [])
    if not hw_args:
        return False
    key = (backend, (codec or "").lower(), (pix_fmt or "").lower())
    with _hw_decode_lock:
        cached = _hw_decode_ok.get(key)
        if cached is not None:
            return cached
        key_lock = _hw_decode_key_locks.setdefault(key, threading.Lock())
    with key_lock:
        with _hw_decode_lock:
            cached = _hw_decode_ok.get(key)
        if cached is not None:
            return cached
        cmd = [
            "ffmpeg",
            "-nostdin",
            "-hide_banner",
            "-loglevel",
            "error",
            "-xerror",
            *hw_args,
            "-i",
            filepath,
            "-map",
            "0:v:0",
            *_HW_DECODE_PROBE_FILTER.get(backend, []),
            "-frames:v",
            "1",
            "-f",
            "null",
            "-",
        ]
        try:
            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=_HW_DECODE_PROBE_TIMEOUT,
                stdin=subprocess.DEVNULL,
                check=False,
            )
            ok = result.returncode == 0
            detail = (result.stderr or "").strip().splitlines()[:1]
            cache = True
        except subprocess.TimeoutExpired as e:
            ok = False
            detail = [str(e)]
            cache = False
        except (OSError, subprocess.SubprocessError) as e:
            ok = False
            detail = [str(e)]
            cache = True
        if not ok and cache:
            cache = _software_decode_works(filepath)
            if not cache:
                detail = [f"{detail[0] if detail else 'error'} (file also fails in software; not cached)"]
        if cache:
            with _hw_decode_lock:
                _hw_decode_ok[key] = ok
    if ok:
        logger.info("Hardware decode (%s) works for %s %s", backend, key[1], key[2])
    else:
        logger.warning(
            "Hardware decode (%s) unavailable for %s %s, decoding in software: %s",
            backend,
            key[1],
            key[2] or "?",
            detail[0] if detail else "no detail",
        )
    return ok


def _software_decode_works(filepath: str) -> bool:
    """Return True if the first video frame of *filepath* decodes on the CPU."""
    cmd = [
        "ffmpeg",
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        "-xerror",
        "-i",
        filepath,
        "-map",
        "0:v:0",
        "-frames:v",
        "1",
        "-f",
        "null",
        "-",
    ]
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_HW_DECODE_PROBE_TIMEOUT,
            stdin=subprocess.DEVNULL,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


def build_video_encode_args(
    cpu_encoder: str,
    *,
    crf: str | None = None,
    preset: str | None = None,
    pix_fmt: str | None = None,
    bitrate: str | None = None,
) -> list[str]:
    """Build FFmpeg video encoder args, substituting GPU equivalents when available.

    Parameters
    ----------
    cpu_encoder:
        The CPU encoder name (e.g. ``"libx264"``).
    crf:
        CRF / quality value (translated to backend-specific flag).
    preset:
        Encoding preset, used only on the CPU path.  GPU backends ignore
        this and use the hard-coded ``preview_preset`` for the active backend.
    pix_fmt:
        Pixel format for CPU path.
    bitrate:
        If set, use bitrate mode (``-b:v``) instead of CRF.

    Returns
    -------
    list[str]
        Args to append to the FFmpeg command (e.g.
        ``["-c:v", "h264_nvenc", "-cq", "23", "-preset", "p1"]``).
    """
    encoder = resolve_video_encoder(cpu_encoder)
    args: list[str] = ["-c:v", encoder]

    # CPU path - pass through original args
    if _backend == "off" or encoder == cpu_encoder:
        if bitrate:
            args += ["-b:v", bitrate]
        else:
            if preset:
                args += ["-preset", preset]
            if crf:
                args += ["-crf", crf]
        if pix_fmt:
            args += ["-pix_fmt", pix_fmt]
        return args

    # GPU path - translate quality params
    params = _QUALITY_PARAMS.get(_backend, {})

    if bitrate:
        # Bitrate mode works the same across all backends
        args += ["-b:v", bitrate]
    elif _backend == "amd":
        # AMF uses -rc cqp with explicit QP values
        if crf:
            args += ["-rc", "cqp", "-qp_i", crf, "-qp_p", crf]
    else:
        crf_flag = params.get("crf_flag")
        if crf and crf_flag:
            args += [crf_flag, crf]

    preset_flag = params.get("preset_flag")
    gpu_preset = params.get("preview_preset")
    if preset_flag and gpu_preset:
        args += [preset_flag, gpu_preset]

    # Pixel format / VAAPI filter chain
    if _backend == "vaapi":
        args += ["-vf", "format=nv12,hwupload"]
    else:
        gpu_pix_fmt = params.get("pix_fmt")
        if gpu_pix_fmt:
            args += ["-pix_fmt", gpu_pix_fmt]

    return args
