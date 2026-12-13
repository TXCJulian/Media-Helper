"""Cutter job runtime state: running operations, ffmpeg processes, cancellation."""

import logging
import os
import re
import shutil
import threading
import time

logger = logging.getLogger(__name__)


_FFMPEG_TIME_RE = re.compile(r"time=(\d+):(\d+):(\d+(?:\.\d+)?)")
_FFMPEG_PROGRESS_RE = re.compile(r"^frame=\s*\d+")
_DELETE_WAIT_SECONDS = 15.0
_DELETE_RETRY_ATTEMPTS = 8
_DELETE_RETRY_DELAY = 0.2


def _monitor_cancel(proc, cancel_event):
    """Monitor cancel event and terminate process if triggered."""
    while proc.poll() is None:
        if cancel_event.is_set():
            proc.terminate()
            return
        try:
            cancel_event.wait(timeout=0.25)
        except (OSError, RuntimeError):
            # A mocked or already-closed event can reject the wait; the
            # monitor should continue polling the process in that case.
            continue


class _JobActivityState:
    """Mutable synchronization state for long-running operations per cutter job."""

    def __init__(self) -> None:
        self.condition = threading.Condition()
        self.active_operations = 0
        self.deleting = False
        self.cancel_events: set[threading.Event] = set()
        self.processes: set[object] = set()


def _compact_process_error(stderr: str, stdout: str) -> str:
    merged = "\n".join(
        part for part in ((stderr or ""), (stdout or "")) if part
    ).strip()
    if not merged:
        return "no stderr/stdout output from ffmpeg"

    lines = [line.strip() for line in merged.splitlines() if line.strip()]

    # Drop ffmpeg -stats progress spam to keep actual warnings/errors visible.
    meaningful = [
        line
        for line in lines
        if not _FFMPEG_PROGRESS_RE.match(line)
        and "bitrate=" not in line
        and "speed=" not in line
        and "elapsed=" not in line
    ]

    if meaningful:
        return " | ".join(meaningful[-6:])[-1200:]
    return merged[-1200:]


def _seconds_from_ffmpeg_time(line: str) -> float | None:
    match = _FFMPEG_TIME_RE.search(line)
    if not match:
        return None
    hours, minutes, seconds = match.groups()
    return int(hours) * 3600 + int(minutes) * 60 + float(seconds)


def _safe_remove_file(path: str) -> None:
    try:
        os.remove(path)
    except FileNotFoundError:
        return
    except OSError:
        return


def _close_pipe(pipe: object) -> None:
    close = getattr(pipe, "close", None)
    if callable(close):
        try:
            close()
        except OSError:
            pass


def _prune_job_activity_state(job_id: str, state: _JobActivityState) -> None:
    with _job_activity_guard:
        current = _job_activity.get(job_id)
        if current is not state:
            return
        if (
            state.active_operations == 0
            and not state.cancel_events
            and not state.processes
            and not state.deleting
        ):
            _job_activity.pop(job_id, None)


def _get_job_activity_state(
    job_id: str, create: bool = False
) -> _JobActivityState | None:
    with _job_activity_guard:
        state = _job_activity.get(job_id)
        if state is None and create:
            state = _JobActivityState()
            _job_activity[job_id] = state
        return state


def _job_is_deleting(job_id: str) -> bool:
    state = _get_job_activity_state(job_id)
    if state is None:
        return False
    with state.condition:
        return state.deleting


def _abort_job_delete(job_id: str) -> None:
    """Clear the "being deleted" mark after a delete that failed."""
    state = _get_job_activity_state(job_id)
    if state is None:
        return
    with state.condition:
        state.deleting = False
        state.condition.notify_all()
    _prune_job_activity_state(job_id, state)


def _begin_job_operation(
    job_id: str, cancel_event: threading.Event | None = None
) -> None:
    state = _get_job_activity_state(job_id, create=True)
    assert state is not None
    with state.condition:
        if state.deleting:
            raise RuntimeError(f"Job {job_id} is being deleted")
        state.active_operations += 1
        if cancel_event is not None:
            state.cancel_events.add(cancel_event)


def _end_job_operation(
    job_id: str, cancel_event: threading.Event | None = None
) -> None:
    state = _get_job_activity_state(job_id)
    if state is None:
        return
    with state.condition:
        if cancel_event is not None:
            state.cancel_events.discard(cancel_event)
        if state.active_operations > 0:
            state.active_operations -= 1
        state.condition.notify_all()
    _prune_job_activity_state(job_id, state)


def _register_job_process(job_id: str, proc: object) -> None:
    state = _get_job_activity_state(job_id, create=True)
    assert state is not None
    with state.condition:
        state.processes.add(proc)
        state.condition.notify_all()


def _unregister_job_process(job_id: str, proc: object) -> None:
    state = _get_job_activity_state(job_id)
    if state is None:
        return
    with state.condition:
        state.processes.discard(proc)
        state.condition.notify_all()
    _prune_job_activity_state(job_id, state)


def _stop_process(proc: object, kill: bool = False) -> None:
    poll = getattr(proc, "poll", None)
    if callable(poll):
        try:
            if poll() is not None:
                return
        except ProcessLookupError:
            return
        except Exception:
            logger.debug("Error polling process %s state", proc, exc_info=True)
    action = getattr(proc, "kill" if kill else "terminate", None)
    if callable(action):
        try:
            action()
        except ProcessLookupError:
            pass
        except Exception:
            logger.warning("Error stopping process %s", proc, exc_info=True)


def _wait_for_process_shutdown(proc: object, timeout: float) -> None:
    wait = getattr(proc, "wait", None)
    if callable(wait):
        try:
            wait(timeout=timeout)
        except ProcessLookupError:
            pass
        except Exception:
            logger.warning("Error waiting for process %s shutdown", proc, exc_info=True)


def _job_has_active_operations(job_id: str) -> bool:
    state = _get_job_activity_state(job_id)
    if state is None:
        return False
    with state.condition:
        return state.active_operations > 0 or bool(state.processes)


def _cancel_job_operations(job_id: str, timeout: float = _DELETE_WAIT_SECONDS) -> None:
    # Always mark the job as being deleted, even with nothing running: work
    # that starts during the delete (an HLS segment request) must be refused.
    state = _get_job_activity_state(job_id, create=True)
    assert state is not None

    with state.condition:
        state.deleting = True
        cancel_events = list(state.cancel_events)
        processes = list(state.processes)
        state.condition.notify_all()

    for event in cancel_events:
        event.set()
    for proc in processes:
        _stop_process(proc)

    deadline = time.monotonic() + timeout
    while True:
        with state.condition:
            if state.active_operations == 0 and not state.processes:
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            state.condition.wait(timeout=min(0.25, remaining))

    with state.condition:
        processes = list(state.processes)

    for proc in processes:
        _stop_process(proc, kill=True)
        _wait_for_process_shutdown(proc, timeout=1.0)

    deadline = time.monotonic() + 2.0
    while True:
        with state.condition:
            if state.active_operations == 0 and not state.processes:
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RuntimeError(
                    f"Job {job_id} is still busy and could not be deleted"
                )
            state.condition.wait(timeout=min(0.25, remaining))


def _remove_tree_with_retries(job_dir: str) -> None:
    for attempt in range(_DELETE_RETRY_ATTEMPTS):
        try:
            shutil.rmtree(job_dir)
            return
        except FileNotFoundError:
            return
        except OSError as exc:
            if attempt == _DELETE_RETRY_ATTEMPTS - 1:
                raise RuntimeError(f"Failed to delete {job_dir}: {exc}") from exc
            time.sleep(_DELETE_RETRY_DELAY * (attempt + 1))


_preview_build_locks: dict[str, threading.Lock] = {}
_preview_build_lock_guard = threading.Lock()
_job_activity: dict[str, _JobActivityState] = {}
_job_activity_guard = threading.Lock()


def _get_preview_build_lock(preview_path: str) -> threading.Lock:
    """Return a stable per-preview lock to serialize transcode writes."""
    with _preview_build_lock_guard:
        lock = _preview_build_locks.get(preview_path)
        if lock is None:
            lock = threading.Lock()
            _preview_build_locks[preview_path] = lock
        return lock
