"""HLS playlist generation for the cutter preview.

The backend serves its own VOD playlists on a fixed ``SEGMENT_SECONDS`` grid;
ffmpeg's own playlists are never used.  All functions here are pure.

Renditions are ``video`` and ``audio<stream index>``.  URIs are relative: the
master playlist points at ``<rendition>.m3u8`` and a media playlist points at
``<rendition>/init.mp4`` and ``<rendition>/<n>.m4s``.
"""

import math

from app.cutter.hls_encode import SEGMENT_SECONDS

_AUDIO_GROUP = "aud"
_VIDEO_CODEC = "avc1.640028"
_AUDIO_CODEC = "mp4a.40.2"
_VIDEO_BANDWIDTH = 5_000_000
_AUDIO_ONLY_BANDWIDTH = 200_000


def _quote(value: str) -> str:
    """Quote an attribute value (RFC 8216: no quotes or line breaks inside)."""
    cleaned = str(value).replace('"', "'").replace("\r", " ").replace("\n", " ")
    return f'"{cleaned}"'


def list_renditions(info: dict) -> list[str]:
    renditions = []
    if info.get("video_codec") is not None:
        renditions.append("video")
    renditions.extend(f"audio{s['index']}" for s in info.get("audio_streams") or [])
    return renditions


def segment_count(duration: float) -> int:
    if duration <= 0:
        return 0
    return math.ceil(duration / SEGMENT_SECONDS)


def build_media_playlist(duration: float, rendition: str) -> str:
    count = segment_count(duration)
    lines = [
        "#EXTM3U",
        "#EXT-X-VERSION:7",
        f"#EXT-X-TARGETDURATION:{SEGMENT_SECONDS}",
        "#EXT-X-MEDIA-SEQUENCE:0",
        "#EXT-X-PLAYLIST-TYPE:VOD",
        "#EXT-X-INDEPENDENT-SEGMENTS",
        f"#EXT-X-MAP:URI={_quote(f'{rendition}/init.mp4')}",
    ]
    for n in range(count):
        length = min(SEGMENT_SECONDS, duration - n * SEGMENT_SECONDS)
        lines.append(f"#EXTINF:{length:.3f},")
        lines.append(f"{rendition}/{n}.m4s")
    lines.append("#EXT-X-ENDLIST")
    return "\n".join(lines) + "\n"


def _audio_name(stream: dict, position: int) -> str:
    title = (stream.get("title") or "").strip()
    if title:
        return title
    language = (stream.get("language") or "").strip()
    if language:
        return f"Track {position} ({language})"
    return f"Track {position}"


def build_master_playlist(info: dict) -> str:
    audio = list(info.get("audio_streams") or [])
    has_video = info.get("video_codec") is not None
    lines = ["#EXTM3U", "#EXT-X-VERSION:7", "#EXT-X-INDEPENDENT-SEGMENTS"]

    if not has_video:
        if audio:
            lines.append(
                f"#EXT-X-STREAM-INF:BANDWIDTH={_AUDIO_ONLY_BANDWIDTH},"
                f"CODECS={_quote(_AUDIO_CODEC)}"
            )
            lines.append(f"audio{audio[0]['index']}.m3u8")
        return "\n".join(lines) + "\n"

    for position, stream in enumerate(audio, start=1):
        attrs = [
            "TYPE=AUDIO",
            f"GROUP-ID={_quote(_AUDIO_GROUP)}",
            f"NAME={_quote(_audio_name(stream, position))}",
        ]
        language = (stream.get("language") or "").strip()
        if language:
            attrs.append(f"LANGUAGE={_quote(language)}")
        attrs.append("DEFAULT=YES" if position == 1 else "DEFAULT=NO")
        attrs.append("AUTOSELECT=YES")
        uri = "audio" + str(stream["index"]) + ".m3u8"
        attrs.append(f"URI={_quote(uri)}")
        lines.append("#EXT-X-MEDIA:" + ",".join(attrs))

    codecs = _VIDEO_CODEC + (f",{_AUDIO_CODEC}" if audio else "")
    inf = f"#EXT-X-STREAM-INF:BANDWIDTH={_VIDEO_BANDWIDTH},CODECS={_quote(codecs)}"
    if audio:
        inf += f",AUDIO={_quote(_AUDIO_GROUP)}"
    lines.append(inf)
    lines.append("video.m3u8")
    return "\n".join(lines) + "\n"
