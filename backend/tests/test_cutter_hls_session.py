"""On-demand HLS sessions: serve / wait / restart, encoder cap, throttle, idle, delete.

ffmpeg is replaced by a fake process (``hls._spawn``) and a fake command
builder; a helper writes segment files into the run's output directory the
way ffmpeg would.
"""

import os
import subprocess
import threading
import time
from types import SimpleNamespace

import pytest

from app.core import config
from app.cutter import hls
from app.cutter.hls import (
    SegmentUnavailable,
    get_init_path,
    get_segment_path,
    get_session,
    reap_idle_sessions,
    stop_job_sessions,
)
from app.cutter.jobs import create_job, delete_job

INFO = {
    "duration": 4000.0,  # 1000 segments
    "video_codec": "hevc",
    "audio_streams": [{"index": 1, "codec": "ac3"}],
}
RENDITIONS = ("video", "audio1")


class FakeProc:
    def __init__(self, cmd):
        self.cmd = cmd
        self.start = int(cmd[2])
        self.out_dir = cmd[3]
        self.returncode = None
        self.terminated = False
        self.killed = False
        self.stderr = None
        self.pid = 4242

    def poll(self):
        return self.returncode

    def terminate(self):
        self.terminated = True
        if self.returncode is None:
            self.returncode = -15

    def kill(self):
        self.killed = True
        if self.returncode is None:
            self.returncode = -9

    def wait(self, timeout=None):
        deadline = time.monotonic() + (timeout if timeout is not None else 5)
        while self.returncode is None and time.monotonic() < deadline:
            time.sleep(0.01)
        if self.returncode is None:
            raise subprocess.TimeoutExpired(self.cmd, timeout)
        return self.returncode

    def finish(self, code=0):
        self.returncode = code

    @property
    def running(self):
        return self.returncode is None


def produce(proc, *indices, renditions=RENDITIONS):
    """Write segments (and init) into the run directory like ffmpeg would."""
    for rendition in renditions:
        rdir = os.path.join(proc.out_dir, rendition)
        os.makedirs(rdir, exist_ok=True)
        init = os.path.join(rdir, "init.mp4")
        if not os.path.exists(init):
            with open(init, "wb") as f:
                f.write(b"init")
        for n in indices:
            with open(os.path.join(rdir, f"{n}.m4s"), "wb") as f:
                f.write(b"seg%d" % n)


def write_cached(session, n, renditions=RENDITIONS):
    """Simulate a complete segment left by an earlier run."""
    for rendition in renditions:
        rdir = os.path.join(session.out_dir, rendition)
        os.makedirs(rdir, exist_ok=True)
        with open(os.path.join(rdir, f"{n}.m4s"), "wb") as f:
            f.write(b"old%d" % n)


def wait_until(predicate, timeout=2.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


class Request(threading.Thread):
    def __init__(self, fn, *args):
        super().__init__(daemon=True)
        self.fn = fn
        self.args = args
        self.result = None
        self.error = None
        self.finished_at = None

    def run(self):
        try:
            self.result = self.fn(*self.args)
        except BaseException as exc:  # noqa: BLE001 - reported to the test
            self.error = exc
        self.finished_at = time.monotonic()


def request(session, n, rendition="video"):
    req = Request(get_segment_path, session, rendition, n)
    req.start()
    return req


def cache_path(session, n, rendition="video"):
    return os.path.join(session.out_dir, rendition, f"{n}.m4s")


@pytest.fixture
def env(tmp_path, monkeypatch):
    jobs_dir = tmp_path / "jobs"
    jobs_dir.mkdir()
    monkeypatch.setattr(config, "CUTTER_JOBS_DIR", str(jobs_dir))
    src = tmp_path / "movie.mkv"
    src.write_bytes(b"source")
    procs: list[FakeProc] = []
    builds: list[tuple] = []

    def fake_build(filepath, info, start_segment, out_dir, end=None):
        builds.append((filepath, start_segment, out_dir, end))
        return ["ffmpeg", "-start", str(start_segment), out_dir]

    def fake_spawn(cmd, cwd):
        assert cwd == cmd[-1]  # fake_build ends the command with the run dir
        proc = FakeProc(cmd)
        procs.append(proc)
        return proc

    monkeypatch.setattr(hls, "build_hls_command", fake_build)
    monkeypatch.setattr(hls, "_spawn", fake_spawn)
    # A hung waiter fails the test quickly instead of after 90 s.
    monkeypatch.setattr(hls, "SEGMENT_WAIT_TIMEOUT", 5)

    def new_session(info=INFO):
        job_id = create_job("local", str(src), "movie.mkv")
        return get_session(job_id, str(src), info)

    yield SimpleNamespace(src=str(src), procs=procs, builds=builds, new_session=new_session)

    for job_id in {key[0] for key in list(hls._sessions)}:
        stop_job_sessions(job_id)
    for proc in procs:
        if proc.running:
            proc.finish(-15)
    wait_until(lambda: not any(t.name.startswith("hls-") for t in threading.enumerate()))


def start_and_serve(env, session, n):
    """Request n, let the fake ffmpeg produce n and n+1, return the request."""
    count = len(env.procs)
    req = request(session, n)
    assert wait_until(lambda: len(env.procs) == count + 1)
    produce(env.procs[-1], n, n + 1)
    req.join(2)
    assert req.error is None and req.result == cache_path(session, n)
    return env.procs[-1]


def test_serves_existing_segment_without_spawning(env):
    session = env.new_session()
    write_cached(session, 7)
    assert get_segment_path(session, "video", 7) == cache_path(session, 7)
    assert get_segment_path(session, "audio1", 7) == cache_path(session, 7, "audio1")
    assert env.procs == []


def test_first_request_spawns_at_requested_segment(env):
    session = env.new_session()
    req = request(session, 50)
    assert wait_until(lambda: len(env.procs) == 1)
    assert env.procs[0].start == 50
    assert env.builds[0][0] == env.src and env.builds[0][1] == 50
    produce(env.procs[0], 50, 51)
    req.join(2)
    assert req.error is None
    assert req.result == cache_path(session, 50)
    with open(req.result, "rb") as f:
        assert f.read() == b"seg50"


def test_waits_for_segment_inside_window(env):
    session = env.new_session()
    proc = start_and_serve(env, session, 50)  # produced up to 51
    req = request(session, 53)  # 53 <= 51 + RESTART_WINDOW
    time.sleep(0.3)
    assert req.is_alive()
    assert len(env.procs) == 1 and proc.running
    produce(proc, 52, 53)
    time.sleep(0.3)
    assert req.is_alive()  # 53 is still being written
    produce(proc, 54)
    req.join(2)
    assert req.error is None and req.result == cache_path(session, 53)
    assert len(env.procs) == 1


def test_restarts_outside_window(env):
    session = env.new_session()
    old = start_and_serve(env, session, 50)
    req = request(session, 200)
    assert wait_until(lambda: len(env.procs) == 2)
    assert old.terminated and not old.running
    new = env.procs[1]
    assert new.start == 200
    produce(new, 200, 201)
    req.join(2)
    assert req.error is None and req.result == cache_path(session, 200)


def test_seek_back_to_produced_segment_serves_cached(env):
    session = env.new_session()
    for n in range(6):
        write_cached(session, n)
    current = start_and_serve(env, session, 200)
    assert get_segment_path(session, "video", 3) == cache_path(session, 3)
    assert len(env.procs) == 1 and current.running


def test_waiting_request_released_on_restart(env):
    session = env.new_session()
    old = start_and_serve(env, session, 50)
    waiter = request(session, 53)
    time.sleep(0.2)
    assert waiter.is_alive()
    seek = request(session, 200)
    started = time.monotonic()
    waiter.join(1.0)
    assert not waiter.is_alive()
    assert isinstance(waiter.error, SegmentUnavailable)
    assert waiter.finished_at - started < 1.0
    assert not old.running
    assert wait_until(lambda: len(env.procs) == 2)
    produce(env.procs[1], 200, 201)
    seek.join(2)
    assert seek.result == cache_path(session, 200)


def test_cap_takes_slot_from_least_recent_session(env):
    a = env.new_session()
    b = env.new_session()
    c = env.new_session()
    proc_a = start_and_serve(env, a, 0)
    proc_b = start_and_serve(env, b, 0)
    with hls._registry_lock:
        a.last_request = b.last_request - 10
    req = request(c, 0)
    assert wait_until(lambda: len(env.procs) == 3)
    assert proc_a.terminated and not proc_a.running
    assert not proc_b.terminated and proc_b.running
    produce(env.procs[2], 0, 1)
    req.join(2)
    assert req.result == cache_path(c, 0)


def test_throttle_stops_far_ahead(env):
    session = env.new_session()
    proc = start_and_serve(env, session, 10)  # highest requested 10
    produce(proc, *range(12, 41))  # produced 40 = 10 + THROTTLE_AHEAD
    time.sleep(0.5)
    assert proc.running
    produce(proc, 41)
    assert wait_until(lambda: proc.terminated and not proc.running)
    assert wait_until(lambda: session.run is None or session.run.exited)
    assert get_segment_path(session, "video", 39) == cache_path(session, 39)
    assert len(env.procs) == 1
    req = request(session, 42)
    assert wait_until(lambda: len(env.procs) == 2)
    assert env.procs[1].start == 42
    produce(env.procs[1], 42, 43)
    req.join(2)
    assert req.result == cache_path(session, 42)


def test_idle_reaper_stops_process(env):
    session = env.new_session()
    proc = start_and_serve(env, session, 0)
    last = session.last_request
    reap_idle_sessions(now=last + 59)
    time.sleep(0.1)
    assert proc.running and not proc.terminated
    reap_idle_sessions(now=last + 61)
    assert wait_until(lambda: proc.terminated and not proc.running)


def test_slow_build_is_not_idle_stopped(env, monkeypatch):
    # Scaled: build 0.6 s stands in for the ~80 s first HDR build, idle 0.5 s for 60 s.
    def slow_build(filepath, info, start_segment, out_dir, end=None):
        time.sleep(0.6)
        return ["ffmpeg", "-start", str(start_segment), out_dir]

    monkeypatch.setattr(hls, "build_hls_command", slow_build)
    monkeypatch.setattr(hls, "IDLE_TIMEOUT", 0.5)
    session = env.new_session()
    req = request(session, 0)
    assert wait_until(lambda: len(env.procs) == 1, 3)
    proc = env.procs[0]
    time.sleep(0.7)  # the segment itself is slow too; the request still waits
    assert proc.running and not proc.terminated
    reap_idle_sessions(now=time.monotonic() + 10)
    assert proc.running
    produce(proc, 0, 1)
    req.join(2)
    assert req.error is None and req.result == cache_path(session, 0)


def test_idle_stop_after_waiters_leave(env, monkeypatch):
    monkeypatch.setattr(hls, "IDLE_TIMEOUT", 0.5)
    session = env.new_session()
    proc = start_and_serve(env, session, 0)
    assert session.waiters == 0
    since = max(session.last_request, session.run.spawned_at)
    reap_idle_sessions(now=since + 0.4)
    assert proc.running
    # The monitor stops it on its own once the timeout has passed.
    assert wait_until(lambda: proc.terminated and not proc.running, 2)
    assert time.monotonic() - since > 0.5
    assert session.run.stop_reason == "idle"


def test_stop_job_sessions_on_delete(env):
    session = env.new_session()
    proc = start_and_serve(env, session, 0)
    waiter = request(session, 2)
    time.sleep(0.2)
    assert waiter.is_alive() and proc.running
    started = time.monotonic()
    delete_job(session.job_id)
    assert time.monotonic() - started < 1.0
    assert not proc.running
    waiter.join(1.0)
    assert isinstance(waiter.error, SegmentUnavailable)
    assert waiter.finished_at - started < 1.0
    assert session.closed
    assert not os.path.exists(os.path.dirname(os.path.dirname(session.out_dir)))
    with pytest.raises(SegmentUnavailable):
        get_segment_path(session, "video", 0)


def test_delete_does_not_wait_for_blocked_command_build(env, monkeypatch):
    # The first HDR build_hls_command can block on the tone-map probe.
    release = threading.Event()
    entered = threading.Event()

    def slow_build(filepath, info, start_segment, out_dir, end=None):
        entered.set()
        release.wait(5)
        return ["ffmpeg", "-start", str(start_segment), out_dir]

    monkeypatch.setattr(hls, "build_hls_command", slow_build)
    session = env.new_session()
    req = request(session, 0)
    assert entered.wait(2)
    started = time.monotonic()
    delete_job(session.job_id)
    assert time.monotonic() - started < 1.0
    release.set()
    req.join(2)
    assert isinstance(req.error, SegmentUnavailable)
    assert env.procs == []


def test_stop_job_sessions_direct(env):
    session = env.new_session()
    proc = start_and_serve(env, session, 0)
    waiter = request(session, 2)
    time.sleep(0.2)
    stop_job_sessions(session.job_id)
    waiter.join(1.0)
    assert isinstance(waiter.error, SegmentUnavailable)
    assert wait_until(lambda: not proc.running, 1.0)


def test_partial_segment_not_served(env):
    session = env.new_session()
    req = request(session, 0)
    assert wait_until(lambda: len(env.procs) == 1)
    proc = env.procs[0]
    produce(proc, 0)  # ffmpeg is still writing 0
    time.sleep(0.4)
    assert req.is_alive()
    assert not os.path.exists(cache_path(session, 0))
    produce(proc, 1)  # 1 exists, so 0 is complete
    req.join(2)
    assert req.result == cache_path(session, 0)

    last = request(session, 1)
    time.sleep(0.3)
    assert last.is_alive()  # 1 is the segment in progress
    proc.finish(0)  # clean exit completes it
    last.join(2)
    assert last.error is None and last.result == cache_path(session, 1)


def test_clean_run_without_segment_serves_empty_fragment(env):
    """A stream that ended early: no restart loop, no 503 (I3).

    The run from 0 reached the end of the source (audio wrote the last
    segment) and exited cleanly without writing video segment 2 (ffmpeg 7.1
    may write nothing at all for an empty tail).
    """
    session = env.new_session({**INFO, "duration": 12.0})  # 3 segments
    first = request(session, 0)
    assert wait_until(lambda: len(env.procs) == 1)
    proc = env.procs[0]
    produce(proc, 0, 1, renditions=("video",))
    produce(proc, 0, 1, 2, renditions=("audio1",))
    waiting = request(session, 2)  # inside the window: waits for this run
    time.sleep(0.3)
    assert waiting.is_alive()
    proc.finish(0)
    first.join(2)
    waiting.join(2)
    assert waiting.error is None, waiting.error
    with open(waiting.result, "rb") as f:
        assert f.read() == hls.EMPTY_SEGMENT
    # The empty fragment never goes into the shared segment cache.
    assert waiting.result != cache_path(session, 2)
    assert not os.path.exists(cache_path(session, 2))
    # Later requests past the stream's end never start ffmpeg either.
    with open(get_segment_path(session, "video", 2), "rb") as f:
        assert f.read() == hls.EMPTY_SEGMENT
    assert get_segment_path(session, "audio1", 2) == cache_path(session, 2, "audio1")
    assert len(env.procs) == 1


def test_clean_exit_short_of_the_end_is_not_the_stream_end(env, monkeypatch):
    # ffmpeg can exit 0 after a short read (NFS/SMB) or a damaged section.
    # That is no proof the stream ends there: later segments are encoded
    # again instead of being served empty.
    monkeypatch.setattr(hls, "FAILURE_BACKOFF_SECONDS", 0)
    session = env.new_session()  # 1000 segments
    first = request(session, 0)
    assert wait_until(lambda: len(env.procs) == 1)
    produce(env.procs[0], 0, 1)
    env.procs[0].finish(0)
    first.join(2)
    assert wait_until(lambda: session.run.exited)
    req = request(session, 2)
    assert wait_until(lambda: len(env.procs) == 2)
    assert env.procs[1].start == 2
    produce(env.procs[1], 2, 3)
    req.join(2)
    assert req.error is None and req.result == cache_path(session, 2)
    assert session.ended == {}


def test_failed_encoder_is_not_restarted_by_player_retries(env, monkeypatch):
    monkeypatch.setattr(hls, "FAILURE_BACKOFF_SECONDS", 0.5)
    session = env.new_session()
    req = request(session, 10)
    assert wait_until(lambda: len(env.procs) == 1)
    env.procs[0].finish(1)
    req.join(2)
    assert isinstance(req.error, SegmentUnavailable)
    # hls.js retries the fragment: no new ffmpeg within the backoff.
    for _ in range(3):
        with pytest.raises(SegmentUnavailable):
            get_segment_path(session, "video", 10)
    assert len(env.procs) == 1
    # A seek elsewhere still starts an encoder.
    far = request(session, 500)
    assert wait_until(lambda: len(env.procs) == 2)
    produce(env.procs[1], 500, 501)
    far.join(2)
    assert far.error is None
    # After the backoff the failed position is tried again.
    time.sleep(0.6)
    again = request(session, 10)
    assert wait_until(lambda: len(env.procs) == 3)
    produce(env.procs[2], 10, 11)
    again.join(2)
    assert again.error is None


def test_slow_session_creation_does_not_block_other_jobs(env, monkeypatch):
    release = threading.Event()
    entered = threading.Event()
    real = hls.content_duration
    slow_job = create_job("local", env.src, "movie.mkv")

    def content_duration(filepath, info):
        if threading.current_thread().name == "slow-create":
            entered.set()
            release.wait(5)
        return real(filepath, info)

    monkeypatch.setattr(hls, "content_duration", content_duration)
    slow = threading.Thread(
        target=get_session, args=(slow_job, env.src, INFO), name="slow-create", daemon=True
    )
    slow.start()
    try:
        assert entered.wait(2)
        done = threading.Event()
        threading.Thread(
            target=lambda: (env.new_session(), done.set()), daemon=True
        ).start()
        assert done.wait(1), "another job's session waited behind a slow one"
    finally:
        release.set()
        slow.join(2)


def test_stopped_run_without_segment_still_restarts(env):
    """Only a clean exit proves the stream ended; a stopped run does not."""
    session = env.new_session()
    old = start_and_serve(env, session, 50)
    req = request(session, 300)
    assert wait_until(lambda: len(env.procs) == 2)
    assert wait_until(lambda: not old.running)
    produce(env.procs[1], 300, 301)
    req.join(2)
    back = request(session, 52)  # never written by the stopped run
    assert wait_until(lambda: len(env.procs) == 3)
    assert env.procs[2].start == 52
    produce(env.procs[2], 52, 53)
    back.join(2)
    assert back.error is None and back.result == cache_path(session, 52)


def test_killed_run_drops_its_unfinished_segment(env):
    session = env.new_session()
    old = start_and_serve(env, session, 50)
    produce(old, 52)  # 51 complete, 52 cut short by the restart
    req = request(session, 300)
    assert wait_until(lambda: len(env.procs) == 2)
    assert wait_until(lambda: not os.path.exists(old.out_dir))
    assert os.path.exists(cache_path(session, 51))
    assert not os.path.exists(cache_path(session, 52))
    produce(env.procs[1], 300, 301)
    req.join(2)


def test_failed_encoder_releases_waiter_promptly(env, caplog):
    session = env.new_session()
    req = request(session, 10)
    assert wait_until(lambda: len(env.procs) == 1)
    started = time.monotonic()
    env.procs[0].finish(1)
    req.join(1.5)
    assert isinstance(req.error, SegmentUnavailable)
    assert req.finished_at - started < 1.0
    assert any("exited with code 1" in r.getMessage() for r in caplog.records)


def test_init_waits_for_run_and_is_cached(env):
    session = env.new_session()
    req = Request(get_init_path, session, "audio1")
    req.start()
    assert wait_until(lambda: len(env.procs) == 1)
    proc = env.procs[0]
    assert proc.start == 0
    produce(proc, 0)
    req.join(2)
    expected = os.path.join(session.out_dir, "audio1", "init.mp4")
    assert req.error is None and req.result == expected
    # Served from the cache without a new run.
    assert get_init_path(session, "video") == os.path.join(
        session.out_dir, "video", "init.mp4"
    )
    assert len(env.procs) == 1


def test_session_uses_content_length(env, monkeypatch):
    """The playlist and the encoder end at the content end, not at the
    probed duration (which includes start_time for ffmpeg-muxed MKV; I2)."""
    seen = []

    def fake_content_duration(filepath, info):
        seen.append(filepath)
        return 30.0

    monkeypatch.setattr(hls, "content_duration", fake_content_duration)
    session = env.new_session({**INFO, "duration": 31.4, "start_time": 1.4})
    assert session.duration == 30.0
    assert session.segment_count == 8
    with pytest.raises(ValueError):
        get_segment_path(session, "video", 8)
    req = request(session, 7)
    assert wait_until(lambda: len(env.procs) == 1)
    assert env.builds[0][3] == 30.0
    env.procs[0].finish(0)
    req.join(2)
    # Measured once per session, not per request.
    assert get_session(session.job_id, env.src, INFO) is session
    assert seen == [env.src]


def test_bad_rendition_and_range(env):
    session = env.new_session()
    for rendition in ("audio99", "../x", "", "video/../audio1"):
        with pytest.raises(ValueError):
            get_segment_path(session, rendition, 0)
        with pytest.raises(ValueError):
            get_init_path(session, rendition)
    with pytest.raises(ValueError):
        get_segment_path(session, "video", 1000)  # segment_count == 1000
    with pytest.raises(ValueError):
        get_segment_path(session, "video", -1)
    assert env.procs == []


def test_bad_job_id_rejected(env):
    with pytest.raises(ValueError):
        get_session("../../etc", env.src, INFO)


def test_zero_segment_session_rejected(env):
    with pytest.raises(ValueError):
        env.new_session({**INFO, "duration": 0})


def test_spawn_uses_no_stdin_and_drains_stderr(monkeypatch):
    calls = {}

    def fake_popen(cmd, **kwargs):
        calls["cmd"] = cmd
        calls.update(kwargs)
        return SimpleNamespace()

    monkeypatch.setattr(hls.subprocess, "Popen", fake_popen)
    hls._spawn(["ffmpeg", "-nostdin"], "/jobs/j1/hls/abc/run-1")
    assert calls["cwd"] == "/jobs/j1/hls/abc/run-1"
    assert calls["stdin"] is subprocess.DEVNULL
    assert calls["stdout"] is subprocess.DEVNULL
    assert calls["stderr"] is subprocess.PIPE


def test_segment_request_during_delete_creates_nothing(env, monkeypatch):
    # A request that arrives while the job folder is being removed must not
    # recreate jobs/<id>/hls/... or start ffmpeg, even when no HLS run was
    # active before the delete.
    from app.cutter import jobs as jobs_module

    job_id = create_job("local", env.src, "movie.mkv")
    job_dir = os.path.join(config.CUTTER_JOBS_DIR, job_id)
    real_remove = jobs_module._remove_tree_with_retries
    outcome = {}

    def remove_with_request(path):
        try:
            session = get_session(job_id, env.src, INFO)
            get_segment_path(session, "video", 0)
            outcome["result"] = "served"
        except (ValueError, SegmentUnavailable) as exc:
            outcome["result"] = type(exc).__name__
        real_remove(path)

    monkeypatch.setattr(jobs_module, "_remove_tree_with_retries", remove_with_request)
    delete_job(job_id)
    assert outcome["result"] == "ValueError"
    assert env.procs == []
    assert not os.path.exists(job_dir)


def test_idle_sessions_without_a_run_expire(env):
    session = env.new_session()
    proc = start_and_serve(env, session, 0)
    proc.finish(0)
    assert wait_until(lambda: session.run is None or session.run.exited)
    key = next(k for k, s in hls._sessions.items() if s is session)
    reap_idle_sessions(time.monotonic() + hls.SESSION_EXPIRE_SECONDS - 5)
    assert key in hls._sessions
    reap_idle_sessions(time.monotonic() + hls.SESSION_EXPIRE_SECONDS + 5)
    assert key not in hls._sessions
    assert session.closed


def test_find_session_returns_existing_session(env):
    session = env.new_session()
    assert hls.find_session(session.job_id, env.src) is session
    other = env.src + ".other"
    with open(other, "wb") as f:
        f.write(b"other")
    assert hls.find_session(session.job_id, other) is None


def test_session_by_file_id_needs_no_source_file(env, monkeypatch):
    # Segment requests look the session up by its decoded file id, without
    # touching the source (a stalled share would hold them).
    session = env.new_session()
    key = (session.job_id, "server", "media", "movie.mkv")
    hls.remember_file(key, session)

    def stalled(*_args, **_kwargs):
        raise AssertionError("touched the source file")

    monkeypatch.setattr(hls, "_preview_cache_key", stalled)
    assert hls.session_for_file(key) is session
    assert hls.session_for_file((session.job_id, "server", "media", "other.mkv")) is None


def test_stopping_a_job_forgets_its_file_ids(env):
    session = env.new_session()
    key = (session.job_id, "server", "media", "movie.mkv")
    hls.remember_file(key, session)
    stop_job_sessions(session.job_id)
    assert hls.session_for_file(key) is None
    assert key not in hls._file_sessions


def test_expired_sessions_forget_their_file_ids(env):
    session = env.new_session()
    key = (session.job_id, "server", "media", "movie.mkv")
    hls.remember_file(key, session)
    reap_idle_sessions(time.monotonic() + hls.SESSION_EXPIRE_SECONDS + 5)
    assert session.closed
    assert key not in hls._file_sessions


def test_closed_session_is_not_remembered(env):
    session = env.new_session()
    stop_job_sessions(session.job_id)
    key = (session.job_id, "server", "media", "movie.mkv")
    hls.remember_file(key, session)
    assert hls.session_for_file(key) is None


def test_delete_finishing_during_session_creation_creates_nothing(env, monkeypatch):
    # content_duration can be slow; a delete that completes meanwhile has
    # already cleared its "being deleted" flag.
    job_id = create_job("local", env.src, "movie.mkv")
    job_dir = os.path.join(config.CUTTER_JOBS_DIR, job_id)

    def slow_content_duration(filepath, info):
        delete_job(job_id)
        return float(info["duration"])

    monkeypatch.setattr(hls, "content_duration", slow_content_duration)
    with pytest.raises(ValueError):
        get_session(job_id, env.src, INFO)
    assert not os.path.exists(job_dir)
    assert not any(k[0] == job_id for k in hls._sessions)


def test_failed_delete_leaves_job_usable(env, monkeypatch):
    from app.cutter import jobs as jobs_module
    from app.cutter.processes import _begin_job_operation, _end_job_operation, _job_is_deleting

    job_id = create_job("local", env.src, "movie.mkv")

    def locked(_path):
        raise OSError("file is locked")

    monkeypatch.setattr(jobs_module, "_remove_tree_with_retries", locked)
    with pytest.raises(OSError):
        delete_job(job_id)
    assert not _job_is_deleting(job_id)
    _begin_job_operation(job_id)  # not refused
    _end_job_operation(job_id)
    get_session(job_id, env.src, INFO)


def test_tail_never_written_ends_after_two_identical_clean_exits(env, monkeypatch):
    # An MPEG-TS file can report more length than it has: no run reaches the
    # last segment.  Two clean runs that stop at the same position, at least
    # the backoff apart, confirm the end there, and the player gets empty
    # segments instead of 503s.
    monkeypatch.setattr(hls, "FAILURE_BACKOFF_SECONDS", 0.5)
    session = env.new_session()  # 1000 segments

    def attempt(index):
        req = request(session, 990)
        assert wait_until(lambda: len(env.procs) == index + 1)
        assert env.procs[index].start == 990
        env.procs[index].finish(0)  # wrote nothing
        req.join(2)
        assert wait_until(lambda: session.run.exited)
        return req

    # One clean stop short of the end proves nothing yet: retried at once.
    assert isinstance(attempt(0).error, SegmentUnavailable)
    # The same stop right away may be one storage outage: not confirmed, and
    # the position waits out the backoff instead of restarting again.
    assert isinstance(attempt(1).error, SegmentUnavailable)
    with pytest.raises(SegmentUnavailable):
        get_segment_path(session, "video", 990)
    assert len(env.procs) == 2
    assert session.ended == {}
    # After the backoff the same stop confirms the end: served empty.
    time.sleep(0.6)
    req = attempt(2)
    assert req.error is None, req.error
    with open(req.result, "rb") as f:
        assert f.read() == hls.EMPTY_SEGMENT
    with open(get_segment_path(session, "video", 990), "rb") as f:
        assert f.read() == hls.EMPTY_SEGMENT
    with open(get_segment_path(session, "audio1", 995), "rb") as f:
        assert f.read() == hls.EMPTY_SEGMENT
    assert len(env.procs) == 3
    assert not os.path.exists(cache_path(session, 990))


def test_short_storage_outage_does_not_end_the_stream(env, monkeypatch):
    # ffmpeg may treat an NFS/SMB read error as end of file and exit 0 without
    # writing anything.  Two such runs within one outage are no proof: once
    # the storage is back the segment is encoded normally.
    monkeypatch.setattr(hls, "FAILURE_BACKOFF_SECONDS", 0.5)
    session = env.new_session()
    for index in range(2):
        req = request(session, 100)
        assert wait_until(lambda: len(env.procs) == index + 1)
        env.procs[index].finish(0)  # outage: wrote nothing
        req.join(2)
        assert isinstance(req.error, SegmentUnavailable)
        assert wait_until(lambda: session.run.exited)
    time.sleep(0.6)
    req = request(session, 100)
    assert wait_until(lambda: len(env.procs) == 3)
    produce(env.procs[2], 100, 101)  # storage is back
    req.join(2)
    assert req.error is None and req.result == cache_path(session, 100)
    assert session.ended == {}


def test_failed_session_creation_drops_its_lock(env, monkeypatch):
    job_id = create_job("local", env.src, "movie.mkv")

    def broken(_filepath, _info):
        raise RuntimeError("ffprobe failed")

    monkeypatch.setattr(hls, "content_duration", broken)
    with pytest.raises(RuntimeError):
        get_session(job_id, env.src, INFO)
    assert not any(k[0] == job_id for k in hls._create_locks)
