import contextlib
import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from app.cutter import hls
from app.cutter.jobs import encode_file_id
from tests.test_auth import auth_client  # noqa: F401  (fixture)

INFO = {
    "duration": 30.0,
    "video_codec": "hevc",
    "audio_streams": [{"index": 1, "codec": "ac3"}],
}


@pytest.fixture
def fid(tmp_media_dir, base_label):
    (tmp_media_dir / "movie.mkv").write_bytes(b"\x00" * 10)
    return encode_file_id("server", "movie.mkv", str(uuid.uuid4()), base=base_label)


@pytest.fixture
def session():
    return SimpleNamespace(renditions=("video", "audio1"), duration=30.0, closed=False)


@pytest.fixture(autouse=True)
def _forget_file_sessions():
    yield
    with hls._registry_lock:
        hls._file_sessions.clear()


@pytest.fixture
def patched(session):
    with patch("app.cutter.routes.probe_file", return_value=INFO), patch(
        "app.cutter.routes.hls.get_session", return_value=session
    ):
        yield


def test_master_playlist_route(client, fid, patched):
    r = client.get(f"/cutter/hls/{fid}/master.m3u8")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("application/vnd.apple.mpegurl")
    assert r.headers["cache-control"] == "no-cache"
    assert r.text == hls.build_master_playlist(INFO)


def test_media_playlist_route(client, fid, patched):
    r = client.get(f"/cutter/hls/{fid}/audio1.m3u8")
    assert r.status_code == 200
    assert r.text == hls.build_media_playlist(30.0, "audio1")
    assert r.headers["cache-control"] == "no-cache"


def test_media_playlist_route_uses_session_content_length(client, fid, session):
    # The probe says 31.4 s (MKV Duration incl. start_time 1.4); the session
    # measured 30 s of content (I2).
    session.duration = 30.0
    info = {**INFO, "duration": 31.4, "start_time": 1.4}
    with patch("app.cutter.routes.probe_file", return_value=info), patch(
        "app.cutter.routes.hls.get_session", return_value=session
    ):
        r = client.get(f"/cutter/hls/{fid}/video.m3u8")
    assert r.status_code == 200
    assert r.text == hls.build_media_playlist(30.0, "video")


def test_media_playlist_route_rejects_unknown_rendition(client, fid, patched):
    assert client.get(f"/cutter/hls/{fid}/audio99.m3u8").status_code == 404


def test_segment_route_serves_file(client, fid, patched, tmp_path):
    seg = tmp_path / "5.m4s"
    seg.write_bytes(b"segment-bytes")
    with patch("app.cutter.routes.hls.get_segment_path", return_value=str(seg)):
        r = client.get(f"/cutter/hls/{fid}/video/5.m4s")
    assert r.status_code == 200
    assert r.headers["content-type"] == "video/mp4"
    assert r.content == b"segment-bytes"


def test_audio_init_route_media_type(client, fid, patched, tmp_path):
    init = tmp_path / "init.mp4"
    init.write_bytes(b"init")
    with patch("app.cutter.routes.hls.get_init_path", return_value=str(init)):
        r = client.get(f"/cutter/hls/{fid}/audio1/init.mp4")
    assert r.status_code == 200
    assert r.headers["content-type"] == "audio/mp4"


def test_segment_route_out_of_range_404(client, fid, patched):
    with patch("app.cutter.routes.hls.get_segment_path", side_effect=ValueError("x")):
        assert client.get(f"/cutter/hls/{fid}/video/999.m4s").status_code == 404


def test_segment_route_503_on_unavailable(client, fid, patched):
    with patch(
        "app.cutter.routes.hls.get_segment_path",
        side_effect=hls.SegmentUnavailable("timeout"),
    ):
        r = client.get(f"/cutter/hls/{fid}/video/5.m4s")
    assert r.status_code == 503
    assert r.headers["retry-after"] == "1"


def test_hls_requires_job_id(client, tmp_media_dir, base_label):
    (tmp_media_dir / "movie.mkv").write_bytes(b"\x00")
    fid = encode_file_id("server", "movie.mkv", "", base=base_label)
    assert client.get(f"/cutter/hls/{fid}/master.m3u8").status_code == 400


def test_hls_tampered_file_id(client, fid):
    assert client.get(f"/cutter/hls/{fid[:-4]}AAAA/master.m3u8").status_code == 400


def test_hls_zero_duration_404(client, fid):
    info = dict(INFO, duration=0)
    with patch("app.cutter.routes.probe_file", return_value=info), patch(
        "app.cutter.routes.hls.get_session", side_effect=ValueError("no duration")
    ):
        assert client.get(f"/cutter/hls/{fid}/master.m3u8").status_code == 404


def test_hls_bad_job_400(client, fid):
    with patch("app.cutter.routes.probe_file", return_value=INFO), patch(
        "app.cutter.routes.hls.get_session", side_effect=ValueError("Job not found")
    ):
        assert client.get(f"/cutter/hls/{fid}/master.m3u8").status_code == 400


def test_hls_feature_gate(tmp_path):
    from tests.test_app_structure import _app_env

    with _app_env("episodes", tmp_path) as main_mod:
        with TestClient(main_mod.app) as c:
            fid = encode_file_id("server", "a.mkv", str(uuid.uuid4()), base="x")
            assert c.get(f"/cutter/hls/{fid}/master.m3u8").status_code == 404


def test_hls_requires_auth(auth_client):
    fid = encode_file_id("server", "a.mkv", str(uuid.uuid4()), base="x")
    assert auth_client.get(f"/cutter/hls/{fid}/master.m3u8").status_code == 401


def test_existing_session_skips_ffprobe(client, fid, session):
    # Segment and playlist requests of a running preview reuse the session's
    # probe instead of running ffprobe each time.
    session.info = INFO
    with patch("app.cutter.routes.hls.find_session", return_value=session), patch(
        "app.cutter.routes.probe_file", side_effect=RuntimeError("ffprobe failed")
    ) as probe:
        r = client.get(f"/cutter/hls/{fid}/video.m3u8")
    assert r.status_code == 200
    probe.assert_not_called()



@contextlib.contextmanager
def share_down():
    """Every look at the source file fails, like a stalled network share."""

    def stalled(*_args, **_kwargs):
        raise AssertionError("touched the source file")

    with contextlib.ExitStack() as stack:
        for target in (
            "app.cutter.routes.resolve_cutter_path",
            "app.cutter.routes.os.path.isfile",
            "app.cutter.routes.probe_file",
            "app.cutter.routes.hls.find_session",
            "app.cutter.routes.hls.get_session",
        ):
            stack.enter_context(patch(target, side_effect=stalled))
        yield


def test_segments_of_an_open_preview_skip_the_source_file(
    client, fid, patched, session, tmp_path
):
    # A stalled NFS share must not hold segments that are already on local
    # disk: once a playlist request opened the preview, segment and init
    # requests neither resolve, stat nor re-probe the source.
    assert client.get(f"/cutter/hls/{fid}/video.m3u8").status_code == 200
    seg = tmp_path / "5.m4s"
    seg.write_bytes(b"segment-bytes")
    init = tmp_path / "init.mp4"
    init.write_bytes(b"init")
    with patch(
        "app.cutter.routes.hls.get_segment_path", return_value=str(seg)
    ) as get_segment, patch(
        "app.cutter.routes.hls.get_init_path", return_value=str(init)
    ) as get_init, share_down():
        r = client.get(f"/cutter/hls/{fid}/video/5.m4s")
        r_init = client.get(f"/cutter/hls/{fid}/video/init.mp4")
    assert r.status_code == 200
    assert r.content == b"segment-bytes"
    assert r_init.status_code == 200
    assert get_segment.call_args.args[0] is session
    assert get_init.call_args.args[0] is session


def test_closed_preview_falls_back_to_the_full_lookup(client, fid, patched, session, tmp_path):
    # A deleted job closes its sessions; the next segment request must not
    # reuse the closed one (it would answer 503 forever).
    assert client.get(f"/cutter/hls/{fid}/video.m3u8").status_code == 200
    session.closed = True
    fresh = SimpleNamespace(renditions=session.renditions, duration=30.0, closed=False)
    seg = tmp_path / "5.m4s"
    seg.write_bytes(b"x")
    with patch("app.cutter.routes.hls.get_session", return_value=fresh), patch(
        "app.cutter.routes.hls.get_segment_path", return_value=str(seg)
    ) as get_segment:
        assert client.get(f"/cutter/hls/{fid}/video/5.m4s").status_code == 200
    assert get_segment.call_args.args[0] is fresh


def test_playlist_request_picks_up_a_replaced_file(client, fid, patched, session, tmp_path):
    # Playlist requests keep the full lookup (path + mtime), so a replaced
    # source gets a new session, and later segments come from that one.
    assert client.get(f"/cutter/hls/{fid}/video.m3u8").status_code == 200
    replaced = SimpleNamespace(renditions=session.renditions, duration=30.0, closed=False)
    with patch("app.cutter.routes.hls.get_session", return_value=replaced):
        assert client.get(f"/cutter/hls/{fid}/video.m3u8").status_code == 200
    seg = tmp_path / "5.m4s"
    seg.write_bytes(b"x")
    with patch(
        "app.cutter.routes.hls.get_segment_path", return_value=str(seg)
    ) as get_segment, share_down():
        assert client.get(f"/cutter/hls/{fid}/video/5.m4s").status_code == 200
    assert get_segment.call_args.args[0] is replaced


def test_unknown_preview_segment_takes_the_full_lookup(client, fid, patched, session, tmp_path):
    # No playlist request yet (e.g. after a backend restart): the segment
    # request resolves the file itself and opens the session.
    seg = tmp_path / "5.m4s"
    seg.write_bytes(b"x")
    with patch(
        "app.cutter.routes.hls.get_segment_path", return_value=str(seg)
    ) as get_segment:
        assert client.get(f"/cutter/hls/{fid}/video/5.m4s").status_code == 200
    assert get_segment.call_args.args[0] is session
