"""HLS preview for the cutter: playlists and on-demand segment sessions.

The backend serves its own VOD playlists on a fixed ``SEGMENT_SECONDS`` grid;
ffmpeg's own playlists are never used.  The playlist functions are pure.

Renditions are ``video`` and ``audio<stream index>``.  URIs are relative: the
master playlist points at ``<rendition>.m3u8`` and a media playlist points at
``<rendition>/init.mp4`` and ``<rendition>/<n>.m4s``.

Sessions (one per job and source file) produce segments on demand; see the
"On-demand sessions" section below.
"""

import logging
import math
import os
import shutil
import subprocess
import threading
import time
import uuid
from collections import deque

from app.cutter.hls_encode import SEGMENT_SECONDS, build_hls_command, playlist_end
from app.cutter.jobs import get_job_dir
from app.cutter.preview import _preview_cache_key
from app.cutter.probe import content_duration
from app.cutter.processes import (
    _begin_job_operation,
    _close_pipe,
    _compact_process_error,
    _end_job_operation,
    _job_is_deleting,
    _register_job_process,
    _stop_process,
    _unregister_job_process,
)

logger = logging.getLogger(__name__)

_AUDIO_GROUP = "aud"
_VIDEO_CODEC = "avc1.640028"
_AUDIO_CODEC = "mp4a.40.2"
_VIDEO_BANDWIDTH = 5_000_000
_AUDIO_ONLY_BANDWIDTH = 200_000

# Served for a segment past the end of its stream (see ``_wait_for``): an fMP4
# segment-type box without samples, byte for byte what ffmpeg 9.1's muxer
# writes for an empty tail.  hls.js loads it without an error or a retry.
EMPTY_SEGMENT = b"\x00\x00\x00\x18stypmsdh\x00\x00\x00\x00msdhmsix"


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
    """Segments in the playlist of a source with *duration* s of content."""
    end = playlist_end(duration)
    if end <= 0:
        return 0
    return math.ceil(round(end / SEGMENT_SECONDS, 6))


def build_media_playlist(duration: float, rendition: str) -> str:
    """VOD playlist; *duration* is the content length (``HlsSession.duration``)."""
    count = segment_count(duration)
    end = playlist_end(duration)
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
        length = min(SEGMENT_SECONDS, end - n * SEGMENT_SECONDS)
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

    if has_video:
        codecs = _VIDEO_CODEC + (f",{_AUDIO_CODEC}" if audio else "")
        bandwidth = _VIDEO_BANDWIDTH
        playlist = "video.m3u8"
    elif audio:
        codecs = _AUDIO_CODEC
        bandwidth = _AUDIO_ONLY_BANDWIDTH
        playlist = f"audio{audio[0]['index']}.m3u8"
    else:
        return "\n".join(lines) + "\n"
    inf = f"#EXT-X-STREAM-INF:BANDWIDTH={bandwidth},CODECS={_quote(codecs)}"
    if audio:
        inf += f",AUDIO={_quote(_AUDIO_GROUP)}"
    lines.append(inf)
    lines.append(playlist)
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# On-demand sessions
#
# A session holds the segment cache ``jobs/<job_id>/hls/<cache_key>/`` with
# ``<rendition>/init.mp4`` and ``<rendition>/<n>.m4s``.  Only complete files
# ever enter the cache, so anything found there is served as is.
#
# Each ffmpeg process (a "run") writes into its own ``run-<id>/`` directory
# below the session directory.  A run's segment ``n`` is complete once ``n+1``
# exists or the process exited cleanly; it is then moved into the cache.
# A stopped run's last segment may be cut short, so it is dropped together
# with the run directory.
#
# Locking: ``_registry_lock`` guards the registry and every session/run state
# field except promotion progress (``_Run.lock``).  Locks are never nested,
# and nobody waits while holding one: waiters sleep on the session's
# condition with a short timeout and re-check the files.
# ---------------------------------------------------------------------------

MAX_HLS_ENCODERS = 2
RESTART_WINDOW = 3
THROTTLE_AHEAD = 30
IDLE_TIMEOUT = 60
# A session without a running encoder and without requests for this long is
# dropped (its cached segments stay on disk for the next session).
SESSION_EXPIRE_SECONDS = 1800
# After an encoder failure, requests near the failed position get a 503
# instead of a new ffmpeg until this many seconds have passed: hls.js
# retries a fragment up to ~16 times, and each restart could also take the
# encoder slot of another session.
FAILURE_BACKOFF_SECONDS = 10
SEGMENT_WAIT_TIMEOUT = 90

_POLL_SECONDS = 0.1
_MONITOR_TICK_SECONDS = 0.25
_KILL_GRACE_SECONDS = 5.0
_STDERR_TAIL_LINES = 40
_STDERR_LINE_MAX = 2000
_RUN_DIR_PREFIX = "run-"
_INIT_NAME = "init.mp4"


class SegmentUnavailable(Exception):
    """A segment could not be delivered: wait timed out, encoder stopped or failed."""


class _Run:
    """One ffmpeg process of a session, writing into its own directory."""

    def __init__(self, start: int, out_dir: str) -> None:
        self.start = start
        self.out_dir = out_dir
        self.cancel = threading.Event()  # set by the job-delete cancel path
        self.wake = threading.Event()  # wakes the monitor early
        self.proc = None
        self.spawned_at: float | None = None  # monotonic time ffmpeg started
        self.stop_requested = False
        self.stop_reason = ""
        self.exited = False
        self.returncode: int | None = None
        self.highest_requested = start
        self.stderr_tail: deque[str] = deque(maxlen=_STDERR_TAIL_LINES)
        # Promotion progress, guarded by ``lock``.
        self.lock = threading.Lock()
        self.final = False  # exited cleanly: the last segments are complete
        self.next: dict[str, int] = {}  # rendition -> next segment to promote
        self.produced: dict[str, int] = {}  # rendition -> highest segment written
        self.init_done: set[str] = set()

    @property
    def active(self) -> bool:
        return not self.exited and not self.stop_requested


class HlsSession:
    """HLS state of one (job, source file)."""

    def __init__(
        self,
        job_id: str,
        filepath: str,
        info: dict,
        out_dir: str,
        renditions: tuple[str, ...],
        duration: float,
    ) -> None:
        self.job_id = job_id
        self.filepath = filepath
        self.info = info
        self.out_dir = out_dir
        self.renditions = renditions
        self.duration = duration  # content length from the file start
        self.segment_count = segment_count(duration)
        # rendition -> first segment a cleanly finished run did not write:
        # that stream ends before it (guarded by ``_registry_lock``).
        self.ended: dict[str, int] = {}
        # (monotonic time, first segment, last segment) of the last failed run.
        self.failure: tuple[float, int, int] | None = None
        # Where the last clean run that stopped short of the end stopped,
        # per rendition; a second identical stop confirms the end there.
        # Stop positions of the last clean run that ended short, and when.
        self.suspect_ends: tuple[dict[str, int], float] | None = None
        self.cond = threading.Condition()
        self.run: _Run | None = None
        self.closed = False
        self.last_request = time.monotonic()
        self.last_segment = 0
        self.waiters = 0  # requests currently inside _await_file


_sessions: dict[tuple[str, str], HlsSession] = {}
_registry_lock = threading.Lock()
# One creation lock per session key: measuring a slow source must not hold
# up the first request of other jobs or files.  Guarded by _registry_lock.
_create_locks: dict[tuple[str, str], threading.Lock] = {}
# Decoded file id (job id first) -> the session a full lookup last returned
# for it.  Segment requests use it to skip resolving and stat-ing the source:
# on a network share each of those is a round trip, and a stalled share would
# hold even segments that are already in the local cache.  Guarded by
# _registry_lock; entries of closed sessions are dropped.
_file_sessions: dict[tuple[str, ...], HlsSession] = {}


def _spawn(cmd: list[str], cwd: str) -> subprocess.Popen:
    """Start ffmpeg in *cwd*. stderr is drained by a thread; nothing reads stdout.

    *cwd* is the run directory: the hls muxer resolves the relative fMP4 init
    name (``%v/init.mp4``) against ffmpeg's working directory, and the
    backend's own working directory need not be writable.
    """
    return subprocess.Popen(
        cmd,
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        errors="replace",
    )


def _prepare_session_dir(out_dir: str, renditions: tuple[str, ...]) -> None:
    for rendition in renditions:
        os.makedirs(os.path.join(out_dir, rendition), exist_ok=True)
    # Run directories left by an earlier backend process may hold partial
    # segments; sessions live in memory, so no current run owns them.
    for name in os.listdir(out_dir):
        if name.startswith(_RUN_DIR_PREFIX):
            shutil.rmtree(os.path.join(out_dir, name), ignore_errors=True)


def get_session(job_id: str, filepath: str, info: dict) -> HlsSession:
    """Return the session for *filepath* in job *job_id*, creating it if needed.

    *info* is ``probe_file(filepath)``.  Raises ValueError for an invalid or
    unknown job id, or a source without duration or streams.  A new session
    measures the content length once (``content_duration``).
    """
    job_dir = get_job_dir(job_id)
    try:
        duration = float(info.get("duration") or 0.0)
    except (TypeError, ValueError):
        duration = 0.0
    if segment_count(duration) <= 0:
        raise ValueError("Source has no playable duration")
    renditions = tuple(list_renditions(info))
    if not renditions:
        raise ValueError("Source has neither video nor audio streams")
    key = (job_id, _preview_cache_key(filepath))

    with _registry_lock:
        session = _sessions.get(key)
    if session is not None:
        return session
    with _registry_lock:
        create_lock = _create_locks.setdefault(key, threading.Lock())
    with create_lock:
        with _registry_lock:
            session = _sessions.get(key)
        if session is not None:
            return session
        try:
            content = content_duration(filepath, info)
        except BaseException:
            _drop_create_lock(key, create_lock)
            raise
        if segment_count(content) <= 0:
            _drop_create_lock(key, create_lock)
            raise ValueError("Source has no playable duration")
        out_dir = os.path.join(job_dir, "hls", key[1])
        # Under the registry lock: a delete marks the job before it closes
        # the sessions, so a session is either closed by it or never created
        # (and never recreates the job folder it is removing).  A delete that
        # finished while content_duration ran has cleared its flag, but the
        # folder is gone by then.
        with _registry_lock:
            # A creator that waited on a dropped lock may race a newer one.
            existing = _sessions.get(key)
            if existing is not None:
                return existing
            if _job_is_deleting(job_id):
                raise ValueError(f"Job is being deleted: {job_id}")
            if not os.path.isdir(job_dir):
                raise ValueError(f"Job not found: {job_id}")
            _prepare_session_dir(out_dir, renditions)
            session = HlsSession(job_id, filepath, info, out_dir, renditions, content)
            _sessions[key] = session
        return session


def _drop_create_lock(key: tuple[str, str], lock: threading.Lock) -> None:
    """Forget the creation lock of a session whose creation failed."""
    with _registry_lock:
        if _create_locks.get(key) is lock and key not in _sessions:
            del _create_locks[key]


def find_session(job_id: str, filepath: str) -> HlsSession | None:
    """Return the open session for *filepath* in job *job_id*, if there is one.

    Keyed like ``get_session`` (path and mtime), so a changed file has none.
    """
    key = (job_id, _preview_cache_key(filepath))
    with _registry_lock:
        return _sessions.get(key)


def remember_file(key: tuple[str, ...], session: HlsSession) -> None:
    """Note *session* as the one for decoded file id *key* (job id first).

    Call after a full lookup (path resolved, mtime checked).  A newer full
    lookup replaces the entry, so a replaced source file takes effect with
    the next playlist request.
    """
    with _registry_lock:
        if session.closed:
            return
        _file_sessions[key] = session


def session_for_file(key: tuple[str, ...]) -> HlsSession | None:
    """Return the open session remembered for *key*, without file access."""
    with _registry_lock:
        session = _file_sessions.get(key)
        if session is not None and session.closed:
            del _file_sessions[key]
            return None
        return session


def _forget_closed_files() -> None:
    """Drop file id entries of closed sessions. Caller holds ``_registry_lock``."""
    for key in [k for k, s in _file_sessions.items() if s.closed]:
        del _file_sessions[key]


def _check_rendition(session: HlsSession, rendition: str) -> None:
    # Membership in the probe-derived list keeps the name a plain identifier;
    # it is never used as a path fragment otherwise.
    if rendition not in session.renditions:
        raise ValueError(f"Unknown rendition: {rendition!r}")


def get_segment_path(session: HlsSession, rendition: str, n: int) -> str:
    """Return the path of complete segment *n*, producing it if needed.

    Raises ValueError for an unknown rendition or *n* out of range, and
    SegmentUnavailable when the segment cannot be delivered in time.
    """
    _check_rendition(session, rendition)
    if isinstance(n, bool) or not isinstance(n, int):
        raise ValueError(f"Invalid segment number: {n!r}")
    if not 0 <= n < session.segment_count:
        raise ValueError(f"Segment {n} out of range")
    return _await_file(session, rendition, n)


def get_init_path(session: HlsSession, rendition: str) -> str:
    """Return the path of the rendition's init segment (from any run)."""
    _check_rendition(session, rendition)
    return _await_file(session, rendition, None)


def _notify(session: HlsSession) -> None:
    with session.cond:
        session.cond.notify_all()


def _stop_quietly(proc: object, kill: bool = False) -> None:
    try:
        _stop_process(proc, kill=kill)
    except OSError:
        logger.debug("Could not stop HLS ffmpeg %s", proc, exc_info=True)


def _mark_stop(run: _Run, reason: str) -> None:
    """Flag *run* to stop. Caller holds ``_registry_lock``."""
    if not run.stop_requested:
        run.stop_requested = True
        run.stop_reason = reason
    run.wake.set()


def _stop_runs(stopped: list[tuple[HlsSession, _Run]]) -> None:
    """Signal the processes of runs flagged by ``_mark_stop`` (no lock held)."""
    for session, run in stopped:
        proc = run.proc
        if proc is not None:
            _stop_quietly(proc)
        _notify(session)


def _covers(run: _Run, rendition: str, n: int | None) -> bool:
    """Whether a running *run* will produce *n* soon enough to wait for it."""
    if n is None:
        return True  # every run writes the init segments
    produced = run.produced.get(rendition, run.start - 1)
    return run.start <= n <= produced + RESTART_WINDOW


def _await_file(session: HlsSession, rendition: str, n: int | None) -> str:
    # Waiting requests are not job operations, so a job delete never waits
    # for them; they end when their run stops or the session is closed.
    name = _INIT_NAME if n is None else f"{n}.m4s"
    target = os.path.join(session.out_dir, rendition, name)
    with _registry_lock:
        if session.closed:
            raise SegmentUnavailable("HLS session closed")
        session.last_request = time.monotonic()
        session.waiters += 1  # a session with waiters is never idle
        if n is not None:
            session.last_segment = n
            run = session.run
            if run is not None and run.active and n >= run.start:
                run.highest_requested = max(run.highest_requested, n)
    try:
        return _wait_for(session, rendition, n, target)
    finally:
        with _registry_lock:
            session.waiters -= 1
            # Idle time counts from the end of the last request.
            session.last_request = max(session.last_request, time.monotonic())


def _wait_for(
    session: HlsSession, rendition: str, n: int | None, target: str
) -> str:
    deadline = time.monotonic() + SEGMENT_WAIT_TIMEOUT
    bound: _Run | None = None  # the run this request waits for
    while True:
        with _registry_lock:
            if session.closed:
                raise SegmentUnavailable("HLS session closed")
            run = session.run
            active = run is not None and run.active
            ended_at = session.ended.get(rendition, session.segment_count)
        if run is not None:
            _promote(session, run)
        if os.path.isfile(target):
            return target
        if n is not None and n >= ended_at:
            # The stream ended before n: a clean run to the end of the source
            # covered n and wrote nothing (or nothing complete).  Restarting
            # would write nothing again, so every retry of the player would
            # spawn ffmpeg and get a 503; serve an empty segment instead.
            return _empty_segment_path(session)

        if bound is None:
            # Only the first decision may start ffmpeg; a waiter that loses
            # its run afterwards gives up instead of seeking back.
            if active and _covers(run, rendition, n):
                bound = run
            else:
                if _in_failure_backoff(session, n):
                    raise SegmentUnavailable("The encoder failed here; retrying shortly")
                bound = _restart(session, run, n)
                continue
        elif run is not bound:
            if not (active and _covers(run, rendition, n)):
                raise SegmentUnavailable("Encoder restarted at another position")
            bound = run
        elif not active:
            raise SegmentUnavailable("Encoder stopped before the segment was ready")

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise SegmentUnavailable("Timed out waiting for the segment")
        with session.cond:
            session.cond.wait(min(_POLL_SECONDS, remaining))


def _in_failure_backoff(session: HlsSession, n: int | None) -> bool:
    """Whether a run that failed near *n* is too recent to start another."""
    with _registry_lock:
        failure = session.failure
    if failure is None:
        return False
    failed_at, first, last = failure
    if time.monotonic() - failed_at >= FAILURE_BACKOFF_SECONDS:
        return False
    return n is None or first <= n <= last + RESTART_WINDOW + 1


def _empty_segment_path(session: HlsSession) -> str:
    """Path of an empty fragment for segments past a stream's end.

    Kept out of the segment cache: the end is only known to this session (a
    later session measures again), and the file lives in a run-prefixed
    directory, which the next session's ``_prepare_session_dir`` removes.
    """
    target = os.path.join(session.out_dir, f"{_RUN_DIR_PREFIX}empty", "end.m4s")
    if os.path.isfile(target):
        return target
    os.makedirs(os.path.dirname(target), exist_ok=True)
    tmp = f"{target}.{uuid.uuid4().hex[:8]}.tmp"
    try:
        with open(tmp, "wb") as f:
            f.write(EMPTY_SEGMENT)
        os.replace(tmp, target)
    except OSError as exc:
        try:
            os.remove(tmp)
        except OSError:
            pass
        if not os.path.isfile(target):
            raise SegmentUnavailable("Could not write the end-of-stream segment") from exc
    return target


def _record_stream_ends(session: HlsSession, run: _Run) -> bool:
    """After a clean exit: note each rendition that ended before the grid end.

    A run that reached the end of the source proves it: at least one
    rendition wrote the last segment.  Then the segment another rendition
    would have written next (and anything after it) does not exist for that
    stream.  ffmpeg can also exit 0 early (a short read from network storage,
    a damaged section), so a clean run that stopped short of the end only
    counts once a second one stops at the same positions (a file reporting
    more length than it has, e.g. MPEG-TS estimated from its bitrate).  The
    second run must start at least FAILURE_BACKOFF_SECONDS after the first
    stop, so both cannot fall inside one storage outage; an identical stop
    that comes sooner puts the position in backoff until then.  An
    unconfirmed stop returns False.  Caller has promoted the run's final
    segments.
    """
    ends: dict[str, int] = {}
    with run.lock:
        reached_end = any(
            run.next.get(rendition, run.start) >= session.segment_count
            for rendition in session.renditions
        )
        if not reached_end:
            stops = {
                rendition: run.next.get(rendition, run.start)
                for rendition in session.renditions
            }
            with _registry_lock:
                suspect = session.suspect_ends
                if suspect is None or suspect[0] != stops:
                    session.suspect_ends = (stops, time.monotonic())
                    return False
                suspected_at = suspect[1]
                if (run.spawned_at or 0.0) - suspected_at < FAILURE_BACKOFF_SECONDS:
                    # Too soon to rule out one outage: wait out the backoff
                    # from the first stop, then try once more.
                    last = max(stops.values()) - 1
                    session.failure = (suspected_at, run.start, max(last, run.start))
                    return False
                session.suspect_ends = None
        for rendition in session.renditions:
            pos = run.next.get(rendition, run.start)
            if pos >= session.segment_count:
                continue
            leftover = os.path.join(run.out_dir, rendition, f"{pos}.m4s")
            if os.path.isfile(leftover):
                continue  # written but not moved into the cache: no proof
            ends[rendition] = pos
    if not ends:
        return True
    with _registry_lock:
        for rendition, pos in ends.items():
            session.ended[rendition] = min(session.ended.get(rendition, pos), pos)
    logger.info(
        "HLS for job %s: streams end before the playlist end: %s",
        session.job_id,
        ", ".join(f"{r} at segment {p}" for r, p in sorted(ends.items())),
    )
    return True


def _restart(session: HlsSession, expected: _Run | None, n: int | None) -> _Run | None:
    """Replace *expected* with a new run at *n*. None if another request won."""
    stopped: list[tuple[HlsSession, _Run]] = []
    with _registry_lock:
        if session.closed:
            raise SegmentUnavailable("HLS session closed")
        if session.run is not expected:
            return None
        if expected is not None and expected.active:
            _mark_stop(expected, "seek")
            stopped.append((session, expected))
        start = session.last_segment if n is None else n
        run_dir = os.path.join(
            session.out_dir, f"{_RUN_DIR_PREFIX}{uuid.uuid4().hex[:12]}"
        )
        run = _Run(start, run_dir)
        session.run = run
        # Encoder cap: take the slot of the least recently used session.
        others = [
            s
            for s in _sessions.values()
            if s is not session and s.run is not None and s.run.active
        ]
        while others and len(others) + 1 > MAX_HLS_ENCODERS:
            victim = min(others, key=lambda s: s.last_request)
            others.remove(victim)
            _mark_stop(victim.run, "encoder slot taken")
            stopped.append((victim, victim.run))
    _stop_runs(stopped)
    _launch(session, run)
    return run


def _abandon(session: HlsSession, run: _Run) -> None:
    with _registry_lock:
        run.exited = True
    shutil.rmtree(run.out_dir, ignore_errors=True)
    _notify(session)


def _launch(session: HlsSession, run: _Run) -> None:
    job_id = session.job_id
    try:
        # May block on the first HDR call (tone-map probe), so it runs before
        # the job operation: a job delete must not wait for it.  No lock held.
        cmd = build_hls_command(
            session.filepath,
            session.info,
            run.start,
            run.out_dir,
            end=playlist_end(session.duration),
        )
    except Exception as exc:
        logger.warning(
            "Could not build HLS ffmpeg command for job %s: %s", job_id, exc
        )
        _abandon(session, run)
        raise SegmentUnavailable("Could not start the encoder") from exc
    try:
        # Refused while the job is being deleted.  Once registered, the run's
        # cancel event is set by the delete path and the monitor stops ffmpeg.
        _begin_job_operation(job_id, run.cancel)
    except RuntimeError as exc:
        _abandon(session, run)
        raise SegmentUnavailable(str(exc)) from exc
    with _registry_lock:
        # A delete that finished meanwhile closed the session (its job state,
        # and with it the "deleting" flag, may already be gone).
        gone = session.closed or run.stop_requested
    if gone:
        _abandon(session, run)
        _end_job_operation(job_id, run.cancel)
        raise SegmentUnavailable("HLS session closed or superseded")
    try:
        for rendition in session.renditions:
            os.makedirs(os.path.join(run.out_dir, rendition), exist_ok=True)
        proc = _spawn(cmd, run.out_dir)
    except Exception as exc:
        logger.warning(
            "Could not start HLS ffmpeg for job %s at segment %d: %s",
            job_id,
            run.start,
            exc,
        )
        _abandon(session, run)
        _end_job_operation(job_id, run.cancel)
        raise SegmentUnavailable("Could not start the encoder") from exc

    _register_job_process(job_id, proc)
    with _registry_lock:
        run.proc = proc
        run.spawned_at = time.monotonic()
        stop_now = run.stop_requested or session.closed
    if stop_now or run.cancel.is_set():
        _stop_quietly(proc)
    logger.info("HLS ffmpeg started for job %s at segment %d", job_id, run.start)

    drainer = None
    stderr = getattr(proc, "stderr", None)
    if stderr is not None:
        drainer = threading.Thread(
            target=_drain_stderr,
            args=(stderr, run.stderr_tail),
            name=f"hls-stderr-{job_id[:8]}",
            daemon=True,
        )
        drainer.start()
    threading.Thread(
        target=_monitor,
        args=(session, run, drainer),
        name=f"hls-monitor-{job_id[:8]}",
        daemon=True,
    ).start()


def _drain_stderr(stream, tail: deque) -> None:
    """Read ffmpeg's stderr to EOF so the pipe never fills; keep a short tail."""
    try:
        while True:
            line = stream.readline(_STDERR_LINE_MAX)
            if not line:
                break
            line = line.strip()
            if line:
                tail.append(line)
    except (OSError, ValueError):
        pass
    finally:
        _close_pipe(stream)


def _move_into_cache(src: str, dst: str) -> bool:
    try:
        if os.path.exists(dst):
            os.remove(src)  # an earlier run already delivered it
        else:
            os.replace(src, dst)
        return True
    except OSError:
        logger.debug("Could not move %s into the HLS cache", src, exc_info=True)
        return False


def _promote(session: HlsSession, run: _Run) -> None:
    """Move the run's complete segments (and init segments) into the cache."""
    with run.lock:
        final = run.final
        for rendition in session.renditions:
            run_dir = os.path.join(run.out_dir, rendition)
            cache_dir = os.path.join(session.out_dir, rendition)
            if rendition not in run.init_done:
                src = os.path.join(run_dir, _INIT_NAME)
                first = os.path.join(run_dir, f"{run.start}.m4s")
                if os.path.isfile(src) and (final or os.path.isfile(first)):
                    if _move_into_cache(src, os.path.join(cache_dir, _INIT_NAME)):
                        run.init_done.add(rendition)
            pos = run.next.get(rendition, run.start)
            while pos < session.segment_count:
                seg = os.path.join(run_dir, f"{pos}.m4s")
                if not os.path.isfile(seg):
                    break
                if not final and not os.path.isfile(
                    os.path.join(run_dir, f"{pos + 1}.m4s")
                ):
                    break
                if not _move_into_cache(seg, os.path.join(cache_dir, f"{pos}.m4s")):
                    break
                pos += 1
            run.next[rendition] = pos
            in_progress = os.path.isfile(os.path.join(run_dir, f"{pos}.m4s"))
            run.produced[rendition] = pos if in_progress else pos - 1


def _is_idle(session: HlsSession, run: _Run, now: float) -> bool:
    """Whether *run* may be stopped as idle. Caller holds ``_registry_lock``.

    Never while a request waits (a first HDR command build or a slow NFS seek
    can take longer than ``IDLE_TIMEOUT``); otherwise measured from the later
    of the last request and the spawn.
    """
    if session.waiters > 0:
        return False
    since = max(session.last_request, run.spawned_at or 0.0)
    return now - since > IDLE_TIMEOUT


def _check_limits(session: HlsSession, run: _Run) -> None:
    """Throttle a run far ahead of the player, or stop it when idle."""
    with run.lock:
        produced = max(run.produced.values(), default=run.start - 1)
    with _registry_lock:
        if not run.active:
            return
        if produced > run.highest_requested + THROTTLE_AHEAD:
            _mark_stop(run, "throttled")
        elif _is_idle(session, run, time.monotonic()):
            _mark_stop(run, "idle")


def _monitor(session: HlsSession, run: _Run, drainer: threading.Thread | None) -> None:
    """Promote segments, enforce limits and stop/reap the run's ffmpeg."""
    proc = run.proc
    job_id = session.job_id
    rc = None
    stop_sent_at: float | None = None
    try:
        while True:
            try:
                rc = proc.poll()
            except Exception:
                logger.debug("Error polling HLS ffmpeg", exc_info=True)
                rc = None
            if rc is not None:
                break
            try:
                if run.cancel.is_set():
                    with _registry_lock:
                        _mark_stop(run, "job deleted")
                if run.stop_requested:
                    now = time.monotonic()
                    if stop_sent_at is None:
                        stop_sent_at = now
                        _stop_quietly(proc)
                    elif now - stop_sent_at > _KILL_GRACE_SECONDS:
                        _stop_quietly(proc, kill=True)
                else:
                    _promote(session, run)
                    _check_limits(session, run)
            except Exception:
                # Keep supervising the process whatever went wrong here.
                logger.exception("HLS monitor tick for job %s failed", job_id)
            _notify(session)
            if run.wake.wait(_MONITOR_TICK_SECONDS):
                run.wake.clear()

        try:
            proc.wait(timeout=5)
        except Exception:
            logger.debug("Error waiting for HLS ffmpeg", exc_info=True)
        if drainer is not None:
            drainer.join(timeout=2)
        with _registry_lock:
            intentional = run.stop_requested or run.cancel.is_set()
            reason = run.stop_reason
        with run.lock:
            # A stopped run's last segment may be cut short even on exit 0.
            run.final = rc == 0 and not intentional
        _promote(session, run)
        truncated = run.final and not _record_stream_ends(session, run)
        if truncated:
            logger.warning(
                "HLS ffmpeg for job %s (from segment %d) exited cleanly before "
                "the end of the source",
                job_id,
                run.start,
            )
        # A first clean stop short of the end is retried at once; an identical
        # stop needs the backoff between them to end the stream (see
        # _record_stream_ends).  Error exits always wait out the backoff.
        if not intentional and rc != 0:
            with run.lock:
                last = max(run.produced.values(), default=run.start - 1)
            with _registry_lock:
                session.failure = (time.monotonic(), run.start, last)
        shutil.rmtree(run.out_dir, ignore_errors=True)

        if rc == 0 or intentional:
            logger.info(
                "HLS ffmpeg for job %s (from segment %d) ended: %s",
                job_id,
                run.start,
                reason or "finished",
            )
        else:
            logger.warning(
                "HLS ffmpeg for job %s (from segment %d) exited with code %s: %s",
                job_id,
                run.start,
                rc,
                _compact_process_error("\n".join(run.stderr_tail), ""),
            )
    except Exception:
        logger.exception("HLS monitor for job %s failed", job_id)
        _stop_quietly(proc, kill=True)
    finally:
        _unregister_job_process(job_id, proc)
        with _registry_lock:
            run.exited = True
            run.returncode = rc
        _notify(session)
        _end_job_operation(job_id, run.cancel)


def reap_idle_sessions(now: float | None = None) -> None:
    """Stop the ffmpeg of sessions without a request for ``IDLE_TIMEOUT`` s.

    *now* is a ``time.monotonic()`` value.  Run monitors apply the same rule
    on their own; this is for callers that sweep periodically.
    """
    if now is None:
        now = time.monotonic()
    stopped: list[tuple[HlsSession, _Run]] = []
    expired: list[HlsSession] = []
    with _registry_lock:
        for key, session in list(_sessions.items()):
            run = session.run
            if run is not None and run.active and _is_idle(session, run, now):
                _mark_stop(run, "idle")
                stopped.append((session, run))
            elif (
                (run is None or run.exited)
                and session.waiters == 0
                and now - session.last_request > SESSION_EXPIRE_SECONDS
            ):
                del _sessions[key]
                _create_locks.pop(key, None)
                session.closed = True
                expired.append(session)
        _forget_closed_files()
    _stop_runs(stopped)
    for session in expired:
        _notify(session)


def stop_job_sessions(job_id: str) -> None:
    """Close every session of *job_id*: stop ffmpeg and release waiting requests."""
    stopped: list[tuple[HlsSession, _Run]] = []
    closed: list[HlsSession] = []
    with _registry_lock:
        for key in [k for k in _create_locks if k[0] == job_id]:
            del _create_locks[key]
        for key in [k for k in _sessions if k[0] == job_id]:
            session = _sessions.pop(key)
            session.closed = True
            closed.append(session)
            run = session.run
            if run is not None and not run.exited:
                _mark_stop(run, "job stopped")
                stopped.append((session, run))
        _forget_closed_files()
    _stop_runs(stopped)
    for session in closed:
        _notify(session)
