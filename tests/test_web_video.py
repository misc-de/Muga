"""Links play in the viewer: yt-dlp names the streams, one pipeline plays them."""

from __future__ import annotations

import base64
import dataclasses
import http.server
import json
import re
import subprocess
import threading
import xml.etree.ElementTree as ET
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from muga import app as app_module
from muga import viewer as viewer_module
from muga import web_video
from muga.opened_files import items_for_paths
from muga.web_video import (
    FORMAT, WEB_CATEGORY, WebVideo, WebVideoError, is_direct_media, is_web_url, parse_info,
    resolve, title_for, web_item,
)
from tests.conftest import requires_display

PAGE = "https://video.example/watch?v=abc"


# -- links ------------------------------------------------------------------------

@pytest.mark.parametrize("text, expected", [
    ("https://video.example/watch?v=abc", True),
    ("HTTP://video.example/a.mp4", True),
    ("file:///home/user/a.mp4", False),
    ("/home/user/a.mp4", False),
    ("https://", False),
    ("http://[::1", False),  # urlsplit raises on a broken IPv6 host
])
def test_only_http_links_with_a_host_are_web_links(text, expected):
    assert is_web_url(text) is expected


def test_a_link_to_a_video_file_needs_no_yt_dlp():
    assert is_direct_media("https://files.example/clips/Holiday%20Trip.MP4?token=1")
    assert not is_direct_media(PAGE)


def test_the_first_title_is_the_file_name_else_the_site():
    assert title_for("https://files.example/clips/Holiday%20Trip.mp4") == "Holiday Trip.mp4"
    assert title_for("https://video.example/") == "video.example"


def test_a_link_becomes_a_video_item_outside_the_index():
    item = web_item(PAGE)
    assert item.path == PAGE
    assert item.is_video
    assert item.category == WEB_CATEGORY
    assert item.folder == "video.example"
    assert item.size == 0


def test_one_uri_for_a_stream_with_picture_and_sound():
    assert WebVideo(PAGE, "t", "https://a/v").uris == ["https://a/v"]
    assert WebVideo(PAGE, "t", "https://a/v", "https://a/v").uris == ["https://a/v"]
    assert WebVideo(PAGE, "t", "https://a/v", "https://a/s").uris == ["https://a/v", "https://a/s"]


# -- yt-dlp's answer ------------------------------------------------------------------

def _fmt(url, vcodec="none", acodec="none", **extra):
    return {"url": url, "vcodec": vcodec, "acodec": acodec, **extra}


def test_separate_picture_and_sound_become_two_streams():
    info = {
        "title": "A talk",
        "requested_formats": [
            _fmt("https://cdn.example/v", vcodec="avc1.640028",
                 http_headers={"User-Agent": "UA/1", "Accept": "*/*", "Referer": "https://video.example/"}),
            _fmt("https://cdn.example/a", acodec="mp4a.40.2"),
        ],
    }
    video = parse_info(PAGE, info)
    assert (video.title, video.video_uri, video.audio_uri) == ("A talk", "https://cdn.example/v", "https://cdn.example/a")
    # Accept is GStreamer's own business
    assert video.headers == (("User-Agent", "UA/1"), ("Referer", "https://video.example/"))
    assert not video.is_live


def test_a_single_stream_plays_alone_with_the_page_headers():
    info = {"url": "https://cdn.example/both.mp4", "is_live": True,
            "http_headers": {"User-Agent": "UA/2", "Cookie": "c=1"}}
    video = parse_info(PAGE, info)
    assert video.uris == ["https://cdn.example/both.mp4"]
    assert video.title == "watch"
    assert video.headers == (("User-Agent", "UA/2"), ("Cookie", "c=1"))
    assert video.is_live


def test_segmented_dash_plays_its_manifest():
    info = {"requested_formats": [
        _fmt(None, vcodec="vp09", protocol="http_dash_segments", manifest_url="https://cdn.example/m.mpd"),
        _fmt(None, acodec="opus", protocol="http_dash_segments", manifest_url="https://cdn.example/m.mpd"),
    ]}
    video = parse_info(PAGE, info)
    assert video.uris == ["https://cdn.example/m.mpd"]


def test_sound_only_formats_without_a_picture_are_refused():
    info = {"requested_formats": [_fmt("https://cdn.example/a", acodec="opus")]}
    with pytest.raises(WebVideoError):
        parse_info(PAGE, info)


def test_a_format_without_a_url_is_refused():
    with pytest.raises(WebVideoError):
        parse_info(PAGE, {"title": "x"})


def test_a_playlist_plays_its_first_video():
    info = {"_type": "playlist", "entries": [None, {"url": "https://cdn.example/1.mp4", "title": "One"}]}
    assert parse_info(PAGE, info).title == "One"
    with pytest.raises(WebVideoError):
        parse_info(PAGE, {"_type": "playlist", "entries": []})


# -- resolve ---------------------------------------------------------------------------

def _runner(stdout="", returncode=0, stderr="", calls=None):
    def run(args, **kwargs):
        if calls is not None:
            calls.append((args, kwargs))
        return subprocess.CompletedProcess(args, returncode, stdout, stderr)
    return run


def test_a_file_link_resolves_without_running_anything():
    video = resolve("https://files.example/a.webm", run=None, which=None)
    assert video.uris == ["https://files.example/a.webm"]
    assert video.title == "a.webm"


def test_a_page_goes_through_yt_dlp_with_the_format_choice():
    calls = []
    answer = json.dumps({"url": "https://cdn.example/v.mp4", "title": "Clip"})
    video = resolve(PAGE, run=_runner(answer, calls=calls), which=lambda _name: "/usr/bin/yt-dlp")
    args, kwargs = calls[0]
    assert args[0] == "/usr/bin/yt-dlp"
    assert args[args.index("--format") + 1] == FORMAT
    # The link comes after "--": a link cannot pass as an option
    assert args[-2:] == ["--", PAGE]
    assert kwargs["timeout"] == web_video.RESOLVE_TIMEOUT
    assert video.title == "Clip"


@pytest.mark.parametrize("info,seconds", [
    ({"requested_formats": [{"available_at": 1003}, {"available_at": 1004.5}]}, 4.5),
    ({"available_at": 1002}, 2),
    ({"_type": "playlist", "entries": [None, {"available_at": 1005}]}, 5),
    ({"_type": "playlist", "entries": []}, 0),
    ({"available_at": 990}, 0),              # served already
    ({"available_at": None}, 0),
    ({}, 0),                                 # most sites say nothing
    ({"available_at": 9000}, 30),            # no spinner without an end
])
def test_the_wait_ends_when_the_site_serves_the_streams(info, seconds):
    assert web_video.release_wait(info, 1000) == seconds


@pytest.mark.parametrize("delay", [4, -4])
def test_streams_behind_an_ad_are_waited_for_before_they_are_touched(monkeypatch, delay):
    monkeypatch.setattr(web_video.time, "time", lambda: 1000)
    fmt = {"vcodec": "avc1", "acodec": "none", "url": "https://cdn.example/v", "available_at": 1000 + delay}
    sound = {**fmt, "vcodec": "none", "acodec": "mp4a", "url": "https://cdn.example/a"}
    done = []

    def fetch(_url, _headers):
        done.append("fetch")
        return b""

    resolve(PAGE, run=_runner(json.dumps({"requested_formats": [fmt, sound]})),
            which=lambda _name: "yt-dlp", fetch=fetch, sleep=done.append)
    assert done == ([4] if delay > 0 else []) + ["fetch"]


def test_hardware_codecs_come_first_and_nothing_above_1080p():
    choices = FORMAT.split("/")
    assert "vcodec^=avc1" in choices[0]
    assert "vcodec^=vp09" in choices[1]
    assert all("height<=1080" in choice for choice in choices[:-1])


def test_without_yt_dlp_the_viewer_can_say_what_is_missing():
    with pytest.raises(WebVideoError) as err:
        resolve(PAGE, run=_runner(), which=lambda _name: None)
    assert err.value.missing_tool


def test_not_a_link_is_refused():
    with pytest.raises(WebVideoError):
        resolve("/home/user/a.mp4")


@pytest.mark.parametrize("run, message", [
    (_runner(returncode=1, stderr="WARNING: x\nERROR: [generic] Unsupported URL\n"), "Unsupported URL"),
    (_runner(returncode=2), "yt-dlp failed (2)"),
    (_runner("not json"), "no readable answer"),
    (_runner("[1, 2]"), "no readable answer"),
])
def test_what_yt_dlp_could_not_do_is_an_error(run, message):
    with pytest.raises(WebVideoError, match=re.escape(message)):
        resolve(PAGE, run=run, which=lambda _name: "yt-dlp")


@pytest.mark.parametrize("raised", [subprocess.TimeoutExpired("yt-dlp", 60), OSError("exec format error")])
def test_a_yt_dlp_that_hangs_or_cannot_start_is_an_error(raised):
    def run(*_args, **_kwargs):
        raise raised
    with pytest.raises(WebVideoError):
        resolve(PAGE, run=run, which=lambda _name: "yt-dlp")


# -- files and links handed over -------------------------------------------------------

def test_an_unknown_video_suffix_opens_as_a_video(tmp_path):
    (tmp_path / "clip.ogv").write_bytes(b"x")
    (tmp_path / "broadcast.ts").write_bytes(b"x")
    (tmp_path / "camcorder.MTS").write_bytes(b"x")
    for name in ("clip.ogv", "broadcast.ts", "camcorder.MTS"):
        items, index = items_for_paths([str(tmp_path / name)])
        assert items[index].media_type == "video", name


def _file(uri, path=None):
    return SimpleNamespace(get_uri=lambda: uri, get_path=lambda: path)


def _open(files):
    window = MagicMock()
    app = SimpleNamespace(_gallery_window=lambda: window)
    app_module.GalleryApplication.on_open(app, None, files, len(files), "")
    return window


def test_a_link_opens_as_a_web_video_and_files_as_files():
    window = _open([_file(PAGE), _file("https://other.example/x"), _file("file:///p/a.jpg", "/p/a.jpg")])
    window.open_web_video.assert_called_once_with(PAGE)
    window.open_files.assert_called_once_with(["/p/a.jpg"])


def test_only_a_link_leaves_the_files_alone():
    window = _open([_file(PAGE)])
    window.open_files.assert_not_called()


def test_files_alone_open_as_before():
    window = _open([_file("file:///p/a.jpg", "/p/a.jpg")])
    window.open_web_video.assert_not_called()
    window.open_files.assert_called_once_with(["/p/a.jpg"])


def test_a_link_plays_in_a_viewer_of_its_own(monkeypatch):
    created = []

    class Viewer:
        def __init__(self, parent, items, index):
            self.standalone = False
            self.presented = False
            created.append((self, items, index))

        def present(self):
            self.presented = True

    monkeypatch.setattr(viewer_module, "ViewerWindow", Viewer)
    gallery = SimpleNamespace(get_visible=lambda: False)
    app_module.GalleryWindow.open_web_video(gallery, PAGE)
    viewer, items, index = created[0]
    assert [item.path for item in items] == [PAGE] and index == 0
    assert viewer.standalone and viewer.presented


# -- the viewer ------------------------------------------------------------------------

@pytest.fixture
def immediate_idle(monkeypatch):
    monkeypatch.setattr(viewer_module, "idle_once", lambda fn, *args: fn(*args))


def test_the_worker_hands_the_streams_or_the_error_to_the_main_loop(monkeypatch, immediate_idle):
    landed = []
    viewer = SimpleNamespace(_play_web_video=lambda token, result: landed.append((token, result)))
    video = WebVideo(PAGE, "t", "https://cdn.example/v")
    monkeypatch.setattr(web_video, "resolve", lambda url: video)
    viewer_module.ViewerWindow._web_video_worker(viewer, PAGE, 3)

    def fail(url):
        raise WebVideoError("gone")
    monkeypatch.setattr(web_video, "resolve", fail)
    viewer_module.ViewerWindow._web_video_worker(viewer, PAGE, 4)
    assert landed[0] == (3, video)
    assert landed[1][0] == 4 and isinstance(landed[1][1], WebVideoError)


def _viewer(token=1, closing=False):
    return SimpleNamespace(_show_token=token, _closing=closing, _clear_stack=MagicMock(),
                           _show_web_video_error=MagicMock(), _web_stream=None)


def test_streams_that_land_after_a_swipe_are_dropped():
    viewer = _viewer(token=2)
    viewer_module.ViewerWindow._play_web_video(viewer, 1, WebVideo(PAGE, "t", "https://cdn.example/v"))
    viewer._clear_stack.assert_not_called()
    closed = _viewer(closing=True)
    viewer_module.ViewerWindow._play_web_video(closed, 1, WebVideoError("x"))
    closed._show_web_video_error.assert_not_called()


def test_a_link_that_failed_shows_why(monkeypatch):
    viewer = _viewer()
    error = WebVideoError("yt-dlp is not installed", missing_tool=True)
    viewer_module.ViewerWindow._play_web_video(viewer, 1, error)
    viewer._show_web_video_error.assert_called_once_with(error)


def test_a_stream_that_cannot_be_built_shows_an_error(monkeypatch):
    def broken(_video):
        raise WebVideoError("gtk4paintablesink is missing")
    monkeypatch.setattr(web_video, "WebVideoStream", broken)
    viewer = _viewer()
    viewer_module.ViewerWindow._play_web_video(viewer, 1, WebVideo(PAGE, "t", "https://cdn.example/v"))
    assert isinstance(viewer._show_web_video_error.call_args.args[0], WebVideoError)
    assert viewer._web_stream is None


def test_leaving_a_web_video_stops_its_stream():
    stream = MagicMock()
    viewer = SimpleNamespace(_web_stream=stream)
    viewer_module.ViewerWindow._close_web_stream(viewer)
    viewer_module.ViewerWindow._close_web_stream(viewer)
    stream.close.assert_called_once()
    assert viewer._web_stream is None


def test_a_stream_error_replaces_the_video_with_the_message():
    stream = MagicMock()
    stream.get_error.return_value = "boom"
    viewer = SimpleNamespace(_web_stream=stream, _clear_stack=MagicMock(), _show_web_video_error=MagicMock())
    viewer._close_web_stream = lambda: viewer_module.ViewerWindow._close_web_stream(viewer)
    viewer_module.ViewerWindow._on_web_stream_error(viewer, MagicMock())  # an old stream: ignored
    viewer._show_web_video_error.assert_not_called()
    viewer_module.ViewerWindow._on_web_stream_error(viewer, stream)
    viewer._show_web_video_error.assert_called_once_with("boom")
    stream.close.assert_called_once()


@requires_display
@pytest.mark.parametrize("missing_tool, text", [
    (True, "Playing videos from websites needs yt-dlp."),
    (False, "This video cannot be played."),
])
def test_the_message_says_what_to_install_or_that_it_cannot_play(missing_tool, text):
    added = []
    viewer = SimpleNamespace(parent_window=SimpleNamespace(_=lambda s: s),
                             stack=SimpleNamespace(add_child=added.append),
                             _set_chrome_visible=MagicMock())
    viewer_module.ViewerWindow._show_web_video_error(viewer, WebVideoError("x", missing_tool=missing_tool))
    assert added[0].get_label() == text
    viewer._set_chrome_visible.assert_called_once_with(True)


# -- the stream, played for real from a local web server ---------------------------------

def _gst_or_skip(*elements):
    if not web_video.can_play_streams():
        pytest.skip("GStreamer lacks uridecodebin, gtk4paintablesink or an audio sink")
    Gst = web_video._gst()
    missing = [e for e in elements if Gst.ElementFactory.find(e) is None]
    if missing:
        pytest.skip(f"no {', '.join(missing)} to make the test videos")
    return Gst


def _make_media(Gst, folder):
    pipelines = {
        "v.mp4": "videotestsrc num-buffers=150 ! video/x-raw,width=320,height=180,framerate=30/1 "
                 "! x264enc ! h264parse ! mp4mux ! filesink location={}",
        "a.m4a": "audiotestsrc num-buffers=240 ! audioconvert ! avenc_aac ! aacparse ! mp4mux "
                 "! filesink location={}",
        "av.mp4": "videotestsrc num-buffers=60 ! video/x-raw,width=320,height=180,framerate=30/1 "
                  "! x264enc ! h264parse ! mp4mux name=mux ! filesink location={} "
                  "audiotestsrc num-buffers=90 ! audioconvert ! avenc_aac ! aacparse ! mux.",
    }
    for name, description in pipelines.items():
        pipeline = Gst.parse_launch(description.format(folder / name))
        pipeline.set_state(Gst.State.PLAYING)
        pipeline.get_bus().timed_pop_filtered(10 * Gst.SECOND, Gst.MessageType.EOS | Gst.MessageType.ERROR)
        pipeline.set_state(Gst.State.NULL)


@pytest.fixture
def media_server(tmp_path):
    """Serves tmp_path with byte ranges, as a video site's CDN does, and logs each request."""
    requests = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):
            requests.append((self.path, self.headers.get("User-Agent"), self.headers.get("Referer")))
            target = tmp_path / self.path.lstrip("/")
            if not target.is_file():
                self.send_error(404)
                return
            data = target.read_bytes()
            ranged = re.match(r"bytes=(\d+)-(\d*)", self.headers.get("Range") or "")
            start, end = 0, len(data) - 1
            if ranged:
                start = int(ranged.group(1))
                end = int(ranged.group(2)) if ranged.group(2) else end
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {start}-{end}/{len(data)}")
            else:
                self.send_response(200)
            body = data[start:end + 1]
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Content-Type", "video/mp4")
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield SimpleNamespace(folder=tmp_path, base=f"http://127.0.0.1:{server.server_port}", requests=requests)
    server.shutdown()
    server.server_close()


def _run_until(stream, condition, seconds=15):
    from gi.repository import GLib
    loop = GLib.MainLoop()

    def check():
        if condition() or stream.get_error() is not None:
            loop.quit()
            return False
        return True
    GLib.timeout_add(50, check)
    GLib.timeout_add(seconds * 1000, loop.quit)
    loop.run()


@pytest.fixture
def silent(monkeypatch):
    # Nothing comes out of the test machine's speakers
    monkeypatch.setattr(web_video.WebVideoStream, "AUDIO_SINK", "fakesink")


@requires_display
def test_picture_and_sound_from_two_links_play_together(media_server, silent):
    Gst = _gst_or_skip("x264enc", "avenc_aac", "mp4mux")
    _make_media(Gst, media_server.folder)
    video = WebVideo(PAGE, "t", media_server.base + "/v.mp4", media_server.base + "/a.m4a",
                     headers=(("User-Agent", "MugaTest/1"), ("Referer", "https://video.example/")))
    stream = web_video.WebVideoStream(video)
    try:
        _run_until(stream, stream.is_prepared)
        assert stream.get_error() is None
        assert stream.has_video() and stream.has_audio() and stream.is_seekable()
        assert 4_900_000 <= stream.get_duration() <= 5_600_000
        assert (stream.get_intrinsic_width(), stream.get_intrinsic_height()) == (320, 180)

        stream.play()
        _run_until(stream, lambda: stream.get_timestamp() >= 500_000)
        assert 500_000 <= stream.get_timestamp() < 2_000_000
        assert stream.get_current_image() is not None

        stream.seek(4_000_000)
        _run_until(stream, lambda: not stream.is_seeking())
        assert stream.get_timestamp() >= 4_000_000
        _run_until(stream, stream.get_ended)
        assert stream.get_ended()

        stream.set_muted(True)
        stream.set_volume(0.25)
        assert stream._volume.get_property("mute")
        assert stream._volume.get_property("volume") == pytest.approx(0.25)
    finally:
        stream.close()
        stream.close()
    assert {path for path, *_ in media_server.requests} == {"/v.mp4", "/a.m4a"}
    assert all(agent == "MugaTest/1" and referer == "https://video.example/"
               for _path, agent, referer in media_server.requests)


@requires_display
def test_a_dead_link_ends_in_an_error(media_server, silent):
    _gst_or_skip()
    stream = web_video.WebVideoStream(WebVideo(PAGE, "t", media_server.base + "/gone.mp4"))
    try:
        _run_until(stream, lambda: False, seconds=10)
        assert stream.get_error() is not None
    finally:
        stream.close()


@requires_display
def test_a_second_sound_track_is_dropped_and_a_live_stream_cannot_seek(media_server, silent):
    Gst = _gst_or_skip("x264enc", "avenc_aac", "mp4mux")
    _make_media(Gst, media_server.folder)
    # The picture's file has sound of its own besides the sound file: one of them is dropped
    video = WebVideo(PAGE, "t", media_server.base + "/av.mp4", media_server.base + "/a.m4a", is_live=True)
    stream = web_video.WebVideoStream(video)
    second = web_video.WebVideoStream(WebVideo(PAGE, "t", media_server.base + "/a.m4a",
                                               media_server.base + "/v.mp4"))
    try:
        _run_until(stream, stream.is_prepared)
        assert stream.is_prepared() and not stream.is_seekable()
        _run_until(second, second.is_prepared)
        # The sound file comes first: no picture in it, the video file's picture plays
        assert second.get_error() is None and second.has_audio()
        stream.play()
        _run_until(stream, lambda: stream.get_timestamp() > 0)
        assert stream.get_timestamp() > 0

        from gi.repository import Gtk
        snapshot = Gtk.Snapshot()
        stream.snapshot(snapshot, 320, 180)
        assert stream.get_intrinsic_aspect_ratio() == pytest.approx(16 / 9)
    finally:
        stream.close()
        second.close()


@requires_display
def test_a_closed_stream_neither_plays_nor_seeks(media_server, silent):
    Gst = _gst_or_skip("x264enc", "avenc_aac", "mp4mux")
    _make_media(Gst, media_server.folder)
    stream = web_video.WebVideoStream(WebVideo(PAGE, "t", media_server.base + "/v.mp4"))
    _run_until(stream, stream.is_prepared)
    assert stream.is_prepared() and stream.is_seekable()
    stream.close()
    stream.play()
    assert not stream.get_playing()
    stream.seek(1_000_000)
    assert not stream.is_seeking()


@requires_display
@pytest.mark.parametrize("missing", ["gtk4paintablesink", "volume"])
def test_a_missing_element_is_an_error_not_a_crash(monkeypatch, missing, silent):
    Gst = _gst_or_skip()
    make = Gst.ElementFactory.make
    monkeypatch.setattr(Gst.ElementFactory, "make",
                        lambda name, alias: None if name == missing else make(name, alias))
    with pytest.raises(WebVideoError):
        web_video.WebVideoStream(WebVideo(PAGE, "t", "http://127.0.0.1:9/v.mp4"))


@requires_display
def test_a_link_gstreamer_cannot_fetch_ends_in_an_error(silent):
    _gst_or_skip()
    stream = web_video.WebVideoStream(WebVideo(PAGE, "t", "nosuchscheme://video.example/v.mp4"))
    try:
        _run_until(stream, lambda: False, seconds=5)
        assert stream.get_error() is not None
    finally:
        stream.close()


def test_without_gstreamer_bindings_links_cannot_play(monkeypatch):
    def refuse(_namespace, _version):
        raise ValueError("Namespace Gst not available")
    monkeypatch.setattr(web_video.gi, "require_version", refuse)
    assert not web_video.can_play_streams()


@requires_display
def test_a_link_with_sound_only_is_an_error_not_a_wait(media_server, silent):
    Gst = _gst_or_skip("x264enc", "avenc_aac", "mp4mux")
    _make_media(Gst, media_server.folder)
    stream = web_video.WebVideoStream(WebVideo(PAGE, "t", media_server.base + "/a.m4a"))
    try:
        _run_until(stream, lambda: False, seconds=10)
        assert stream.get_error() is not None
        assert "no picture" in stream.get_error().message
    finally:
        stream.close()


# -- fragmented streams as DASH -------------------------------------------------------------

def _box(kind, payload=b""):
    return (8 + len(payload)).to_bytes(4, "big") + kind + payload


FRAGMENTED = _box(b"ftyp", b"x" * 20) + _box(b"moov", b"m" * 700) + _box(b"sidx", b"i" * 52) + _box(b"moof", b"f" * 8)


def test_the_header_ends_with_moov_and_the_index_is_the_sidx_after_it():
    # ftyp 0-27, moov 28-735, sidx 736-795
    assert web_video.segment_base(FRAGMENTED) == (735, 736, 795)


def test_a_64_bit_box_size_is_read():
    large_moov = (1).to_bytes(4, "big") + b"moov" + (16 + 4).to_bytes(8, "big") + b"mmmm"
    head = _box(b"ftyp", b"x" * 4) + large_moov + _box(b"sidx", b"i" * 4)
    assert web_video.segment_base(head) == (31, 32, 43)


@pytest.mark.parametrize("head", [
    _box(b"ftyp") + _box(b"moov", b"m" * 4) + _box(b"mdat", b"d" * 4),   # a plain MP4
    _box(b"ftyp") + _box(b"moov") + _box(b"moof") + _box(b"sidx"),       # no index up front
    _box(b"ftyp") + _box(b"sidx", b"i" * 4),                            # an index before the header
    b"\x1aE\xdf\xa3" + b"\x00" * 12,                                    # a WebM
    _box(b"ftyp") + (4).to_bytes(4, "big") + b"moov",                   # a broken size
    _box(b"ftyp") + _box(b"moov")[:6],                                  # cut short
])
def test_anything_but_an_indexed_fragmented_mp4_has_no_segment_base(head):
    assert web_video.segment_base(head) is None


SEPARATE = WebVideo(PAGE, "A talk", "https://cdn.example/v?a=1&b=2", "https://cdn.example/a",
                    headers=(("User-Agent", "UA/1"),), duration=634.5)


def test_indexed_streams_become_one_manifest_that_names_both():
    asked = []

    def fetch(url, headers):
        asked.append((url, headers))
        return FRAGMENTED
    video = web_video.as_dash(SEPARATE, fetch)
    assert asked == [("https://cdn.example/v?a=1&b=2", (("User-Agent", "UA/1"),)),
                     ("https://cdn.example/a", (("User-Agent", "UA/1"),))]
    assert video.uris == [video.video_uri] and video.video_uri.startswith("data:application/dash+xml;base64,")
    assert (video.title, video.headers, video.duration) == ("A talk", SEPARATE.headers, 634.5)
    mpd = ET.fromstring(base64.b64decode(video.video_uri.split(",", 1)[1]))
    ns = {"d": "urn:mpeg:dash:schema:mpd:2011"}
    assert mpd.get("mediaPresentationDuration") == "PT634.500S"
    sets = mpd.findall(".//d:AdaptationSet", ns)
    assert [s.get("contentType") for s in sets] == ["video", "audio"]
    # The ampersand of a query survives as itself
    assert sets[0].find(".//d:BaseURL", ns).text == "https://cdn.example/v?a=1&b=2"
    base = sets[0].find(".//d:SegmentBase", ns)
    assert base.get("indexRange") == "736-795"
    assert base.find("d:Initialization", ns).get("range") == "0-735"


def test_a_manifest_without_a_known_length_leaves_the_length_out():
    video = web_video.as_dash(dataclasses.replace(SEPARATE, duration=None), lambda *_: FRAGMENTED)
    assert b"mediaPresentationDuration" not in base64.b64decode(video.video_uri.split(",", 1)[1])


@pytest.mark.parametrize("video", [
    WebVideo(PAGE, "t", "https://cdn.example/both"),                     # one stream
    dataclasses.replace(SEPARATE, is_live=True),                          # a live stream
    dataclasses.replace(SEPARATE, audio_uri="data:audio/mp4;base64,AA"),  # not fetched from the web
])
def test_what_needs_no_manifest_stays_as_it_is(video):
    def fetch(*_args):
        raise AssertionError("nothing to fetch")
    assert web_video.as_dash(video, fetch) is video


@pytest.mark.parametrize("fetch", [
    lambda *_: _box(b"ftyp") + _box(b"moov") + _box(b"mdat"),
    lambda *_: (_ for _ in ()).throw(OSError("connection refused")),
    lambda *_: (_ for _ in ()).throw(ValueError("bad URL")),
])
def test_streams_without_an_index_or_unreadable_play_as_two(fetch):
    assert web_video.as_dash(SEPARATE, fetch) is SEPARATE


def test_resolve_hands_separate_streams_to_the_manifest(monkeypatch):
    answer = json.dumps({"title": "T", "duration": 10, "requested_formats": [
        _fmt("https://cdn.example/v", vcodec="avc1"), _fmt("https://cdn.example/a", acodec="mp4a")]})
    video = resolve(PAGE, run=_runner(answer), which=lambda _name: "yt-dlp", fetch=lambda *_: FRAGMENTED)
    assert video.video_uri.startswith("data:application/dash+xml")
    assert video.duration == 10


@pytest.mark.parametrize("raw, expected", [(12.5, 12.5), (0, None), ("x", None), (None, None)])
def test_the_length_is_taken_when_yt_dlp_knows_it(raw, expected):
    assert parse_info(PAGE, {"url": "https://cdn.example/v", "duration": raw}).duration == expected


def test_the_start_of_a_stream_is_fetched_as_a_range_with_the_site_headers(media_server):
    (media_server.folder / "big.mp4").write_bytes(FRAGMENTED + b"z" * 200_000)
    head = web_video.fetch_head(media_server.base + "/big.mp4", (("User-Agent", "UA/3"),))
    assert head == (FRAGMENTED + b"z" * 200_000)[:web_video._HEAD_BYTES]
    assert media_server.requests[-1][1] == "UA/3"


def _fragment_or_skip(folder):
    import shutil as _shutil
    if _shutil.which("ffmpeg") is None:
        pytest.skip("no ffmpeg to make fragmented test videos")
    for source, target in (("v.mp4", "vf.mp4"), ("a.m4a", "af.m4a")):
        subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-i", str(folder / source), "-c", "copy",
                        "-f", "mp4", "-movflags", "+frag_keyframe+empty_moov+default_base_moof+global_sidx",
                        str(folder / target)], check=True)


@requires_display
def test_fragmented_streams_play_and_seek_through_the_manifest(media_server, silent):
    Gst = _gst_or_skip("x264enc", "avenc_aac", "mp4mux")
    _make_media(Gst, media_server.folder)
    _fragment_or_skip(media_server.folder)
    separate = WebVideo(PAGE, "t", media_server.base + "/vf.mp4", media_server.base + "/af.m4a",
                        headers=(("User-Agent", "MugaTest/1"),), duration=5.0)
    video = web_video.as_dash(separate)
    assert video.uris == [video.video_uri] and video.video_uri.startswith("data:")
    stream = web_video.WebVideoStream(video)
    try:
        _run_until(stream, stream.is_prepared)
        assert stream.get_error() is None
        assert stream.has_audio() and stream.is_seekable()
        assert (stream.get_intrinsic_width(), stream.get_intrinsic_height()) == (320, 180)
        stream.play()
        _run_until(stream, lambda: stream.get_timestamp() >= 300_000)
        stream.seek(3_000_000)
        _run_until(stream, lambda: not stream.is_seeking())
        _run_until(stream, lambda: stream.get_timestamp() >= 3_200_000, seconds=5)
        assert stream.get_timestamp() >= 3_000_000
    finally:
        stream.close()


@requires_display
def test_decoders_are_told_what_the_sink_shows_and_parsers_are_left_alone(silent):
    Gst = _gst_or_skip()
    stream = web_video.WebVideoStream(WebVideo(PAGE, "t", "http://127.0.0.1:9/v.mp4"))
    try:
        ask = stream._on_autoplug_query
        raw = Gst.Query.new_caps(Gst.Caps.from_string("video/x-raw"))
        assert ask(None, None, None, raw)
        answer = raw.parse_caps_result()
        assert not answer.is_empty() and "NV12" in answer.to_string()
        assert not ask(None, None, None, Gst.Query.new_caps(Gst.Caps.from_string("video/x-h264")))
        accept = Gst.Query.new_accept_caps(Gst.Caps.from_string("video/x-raw,format=NV12,width=64,height=64,framerate=30/1"))
        assert ask(None, None, None, accept) and accept.parse_accept_caps_result()
        assert not ask(None, None, None, Gst.Query.new_accept_caps(Gst.Caps.from_string("audio/x-raw")))
        assert not ask(None, None, None, Gst.Query.new_position(Gst.Format.TIME))
    finally:
        stream.close()


# -- downloading ------------------------------------------------------------------------------

class _Proc:
    def __init__(self, lines, code=0):
        self.stdout = iter(line + "\n" for line in lines)
        self.code = code

    def wait(self):
        return self.code


def _spawner(lines, code=0, calls=None):
    def spawn(args, **kwargs):
        if calls is not None:
            calls.append((args, kwargs))
        return _Proc(lines, code)
    return spawn


def _tools(*present):
    return lambda name: f"/usr/bin/{name}" if name in present else None


def test_a_download_follows_yt_dlp_s_progress_into_the_folder(tmp_path):
    calls, seen = [], []
    target = tmp_path / "Videos" / "new"
    lines = ["[youtube] abc: Downloading webpage", "muga-progress:   2.5%", "muga-progress: 100.0%",
             "muga-progress: 104.2%", f"muga-file:{target}/Clip [abc].mp4"]
    saved = web_video.download(PAGE, target, progress=seen.append,
                               spawn=_spawner(lines, calls=calls), which=_tools("yt-dlp", "ffmpeg"))
    assert saved == target / "Clip [abc].mp4"
    assert seen == [2.5, 100.0, 100.0]
    assert target.is_dir()
    args, kwargs = calls[0]
    assert args[args.index("--format") + 1] == FORMAT
    assert args[args.index("--paths") + 1] == str(target)
    assert args[args.index("--output") + 1] == web_video.DOWNLOAD_NAME
    assert "--no-simulate" in args and "--progress" in args
    assert args[-2:] == ["--", PAGE]
    # One stream for both: nothing can wait on a full stderr pipe
    assert kwargs["stderr"] == subprocess.STDOUT


def test_without_ffmpeg_one_file_with_picture_and_sound_is_taken(tmp_path):
    calls = []
    web_video.download(PAGE, tmp_path, spawn=_spawner([f"muga-file:{tmp_path}/a.mp4"], calls=calls),
                       which=_tools("yt-dlp"))
    args = calls[0][0]
    assert args[args.index("--format") + 1] == web_video.SINGLE_FILE_FORMAT
    assert "+" not in web_video.SINGLE_FILE_FORMAT


@pytest.mark.parametrize("lines, code, message", [
    (["ERROR: [youtube] abc: Video unavailable"], 1, "Video unavailable"),
    ([], 2, "yt-dlp failed (2)"),
    (["muga-progress: 50%"], 0, "yt-dlp failed (0)"),   # ended without a file
])
def test_a_download_that_fails_says_why(tmp_path, lines, code, message):
    with pytest.raises(WebVideoError, match=re.escape(message)):
        web_video.download(PAGE, tmp_path, spawn=_spawner(lines, code), which=_tools("yt-dlp"))


def test_a_download_needs_a_link_and_yt_dlp(tmp_path):
    with pytest.raises(WebVideoError):
        web_video.download("/home/user/a.mp4", tmp_path)
    with pytest.raises(WebVideoError) as err:
        web_video.download(PAGE, tmp_path, which=_tools())
    assert err.value.missing_tool

    def broken(*_args, **_kwargs):
        raise OSError("exec format error")
    with pytest.raises(WebVideoError, match="could not run"):
        web_video.download(PAGE, tmp_path, spawn=broken, which=_tools("yt-dlp"))


class _App:
    def __init__(self):
        self.holds, self.notes, self.windows = 0, [], []

    def get_windows(self):
        return self.windows

    def hold(self):
        self.holds += 1

    def release(self):
        self.holds -= 1

    def send_notification(self, note_id, note):
        self.notes.append((note_id, note))


def _gallery(tmp_path, app):
    status = []
    gallery = SimpleNamespace(
        settings=SimpleNamespace(videos_dir=str(tmp_path / "Videos")),
        get_application=lambda: app, _=lambda s: s, _set_status=status.append)
    for name in ("_download_progress", "_download_done", "_show_download_in_viewers", "web_download_percent"):
        setattr(gallery, name, getattr(app_module.GalleryWindow, name).__get__(gallery))
    return gallery, status


def test_a_download_runs_for_the_gallery_and_ends_in_a_notification(tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "idle_once", lambda fn, *args: fn(*args))
    notes = []
    monkeypatch.setattr(app_module.Gio.Notification, "new",
                        staticmethod(lambda title: SimpleNamespace(title=title, set_body=lambda b: notes.append((title, b)))))

    def fake_download(url, folder, progress):
        progress(41.7)
        return folder / "Clip [abc].mp4"
    monkeypatch.setattr(web_video, "download", fake_download)

    class Thread:
        def __init__(self, target, daemon):
            self.target = target

        def start(self):
            self.target()
    monkeypatch.setattr(app_module.threading, "Thread", Thread)
    app = _App()
    gallery, status = _gallery(tmp_path, app)
    assert app_module.GalleryWindow.download_web_video(gallery, PAGE)
    assert status == ["Downloading video…", "Downloading video… 41 %", ""]
    assert notes == [("Video downloaded", "Clip [abc].mp4")]
    # The app was held for the download and let go afterwards
    assert app.holds == 0 and len(app.notes) == 1
    assert gallery._web_downloads == {}


def test_the_same_link_downloads_once_at_a_time(tmp_path, monkeypatch):
    monkeypatch.setattr(app_module.threading, "Thread", lambda target, daemon: SimpleNamespace(start=lambda: None))
    app = _App()
    gallery, _status = _gallery(tmp_path, app)
    assert app_module.GalleryWindow.download_web_video(gallery, PAGE)
    assert not app_module.GalleryWindow.download_web_video(gallery, PAGE)
    assert app.holds == 1
    # Progress of a download that is no longer running is not shown
    gallery._web_downloads.clear()
    gallery._download_progress("https://other.example/", 50.0)


@pytest.mark.parametrize("error, body", [
    (WebVideoError("x", missing_tool=True), "Playing videos from websites needs yt-dlp."),
    (WebVideoError("ERROR: Video unavailable"), "ERROR: Video unavailable"),
])
def test_a_failed_download_says_why(tmp_path, monkeypatch, error, body):
    notes = []
    monkeypatch.setattr(app_module.Gio.Notification, "new",
                        staticmethod(lambda title: SimpleNamespace(title=title, set_body=lambda b: notes.append((title, b)))))
    app = _App()
    app.holds = 1
    gallery, status = _gallery(tmp_path, app)
    gallery._web_downloads = {PAGE: 12}
    gallery._download_done(PAGE, error)
    assert notes == [("Download failed", body)]
    assert status == ["Download failed"] and app.holds == 0


def test_the_download_button_hands_the_link_to_the_gallery():
    started = []
    status = []
    gallery = SimpleNamespace(download_web_video=lambda url: started.append(url) or len(started) == 1,
                              _set_status=status.append, _=lambda s: s)
    button = MagicMock()
    viewer = SimpleNamespace(items=[web_item(PAGE)], index=0, parent_window=gallery, download_button=button)
    viewer_module.ViewerWindow._on_download_clicked(viewer, None)
    viewer_module.ViewerWindow._on_download_clicked(viewer, None)
    assert started == [PAGE, PAGE]
    button.set_sensitive.assert_called_with(False)
    assert status == ["This video is already downloading."]


def _watching(monkeypatch, *urls):
    """Viewers open on urls, with what the label beside the button was told."""
    real = viewer_module.ViewerWindow

    class Viewer:
        show_download = real.show_download

        def __init__(self, url):
            self.items, self.index = [web_item(url)], 0
            self.download_label, self.download_button = MagicMock(), MagicMock()

        def texts(self):
            return [call.args[0] for call in self.download_label.set_label.call_args_list]
    monkeypatch.setattr(viewer_module, "ViewerWindow", Viewer)
    return [Viewer(url) for url in urls]


def test_the_video_s_window_says_how_far_its_download_is(tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "idle_once", lambda fn, *args: fn(*args))
    monkeypatch.setattr(app_module.Gio.Notification, "new", staticmethod(lambda title: MagicMock()))
    monkeypatch.setattr(app_module.threading, "Thread", lambda target, daemon: SimpleNamespace(start=target))

    def fake_download(url, folder, progress):
        for percent in (41.7, 100.0, 3.0, 100.0):    # the picture, then the sound
            progress(percent)
        return folder / "Clip [abc].mp4"
    monkeypatch.setattr(web_video, "download", fake_download)
    app = _App()
    mine, other = _watching(monkeypatch, PAGE, "https://other.example/")
    app.windows = [object(), mine, other]
    gallery, _status = _gallery(tmp_path, app)
    assert app_module.GalleryWindow.download_web_video(gallery, PAGE)
    # Never back to 3 %, and no 100 % before the file is there
    assert mine.texts() == ["0 %", "41 %", "99 %", "99 %", "99 %", "Video downloaded"]
    assert other.texts() == []
    mine.download_button.set_sensitive.assert_called_with(False)
    assert gallery.web_download_percent(PAGE) is None


def test_a_failed_download_can_be_tried_again_from_its_video(tmp_path, monkeypatch):
    monkeypatch.setattr(app_module.Gio.Notification, "new", staticmethod(lambda title: MagicMock()))
    app = _App()
    app.windows = _watching(monkeypatch, PAGE)
    gallery, _status = _gallery(tmp_path, app)
    gallery._web_downloads = {PAGE: 12}
    assert gallery.web_download_percent(PAGE) == 12
    gallery._download_done(PAGE, WebVideoError("ERROR: Video unavailable"))
    assert app.windows[0].texts() == ["Download failed"]
    app.windows[0].download_button.set_sensitive.assert_called_with(True)


@pytest.mark.parametrize("percent, texts", [(None, []), (42, ["42 %"])])
def test_a_video_opened_again_shows_its_running_download(monkeypatch, percent, texts):
    real_show = viewer_module.ViewerWindow._show_web_video
    viewer, = _watching(monkeypatch, PAGE)
    viewer.parent_window = SimpleNamespace(web_download_percent=lambda url: percent)
    viewer._set_view_actions_visible = lambda visible: None

    class Shown(Exception):
        pass

    def stop():
        raise Shown    # what follows draws the spinner and resolves the link
    viewer._apply_chrome_visibility = stop
    with pytest.raises(Shown):
        real_show(viewer, viewer.items[0])
    assert viewer.texts() == texts
    viewer.download_button.set_sensitive.assert_called_with(percent is None)


def test_the_controls_of_a_video_are_a_finger_high():
    css = (Path(app_module.__file__).parent / "gallery_style.py").read_text()
    button = css[css.index("video controls button {"):].split("}")[0]
    scale = css[css.index("video controls scale.horizontal {"):].split("}")[0]
    # GTK's theme adds 5 px around a button and 12 px around a scale: 44 px each, from 34
    assert "min-height: 34px" in button and "min-height: 20px" in scale
