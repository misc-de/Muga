"""Videos from the web: a link handed to Muga plays in the viewer.

A link to a video file plays as it is. Any other link (a video page) goes
through yt-dlp, which names the streams behind it. Sites such as YouTube serve
the picture and the sound of anything above 360p as two separate streams, which
GTK's own media file cannot play together, so ``WebVideoStream`` plays them in
one GStreamer pipeline and hands GTK the picture through gtk4paintablesink.
``Gtk.Video`` then shows its usual controls for it, as for a local file.

Those streams are fragmented MP4 files, and GStreamer cannot seek in one read
over HTTP. Each carries a segment index (sidx) near its start, though, so
``resolve`` reads the first bytes, finds the index and describes both streams
in a small DASH manifest: dashdemux2 plays that, and seeks through the index.
"""

from __future__ import annotations

import base64
import html
import json
import logging
import re
import struct
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Callable
from urllib.parse import unquote, urlsplit
from urllib.request import Request, urlopen

import gi

gi.require_version("Gdk", "4.0")
gi.require_version("Gtk", "4.0")
from gi.repository import Gdk, GLib, GObject, Gtk  # noqa: E402

from .models import VIDEO_EXTENSIONS, MediaItem  # noqa: E402

LOGGER = logging.getLogger(__name__)

WEB_SCHEMES = ("http", "https")

# Not a category the index knows, like opened_files.OPENED_CATEGORY.
WEB_CATEGORY = "web"

# What yt-dlp picks: picture up to 1080p in a codec phones decode in hardware
# (H.264 first, then VP9) with matching sound, else the best single stream up
# to 1080p, else whatever the site has. AV1 comes last: few phones decode it in
# hardware, and in software it stutters at these sizes.
FORMAT = (
    "bv*[height<=1080][vcodec^=avc1]+ba[acodec^=mp4a]/"
    "bv*[height<=1080][vcodec^=vp09]+ba/"
    "b[height<=1080][vcodec!^=av01]/"
    "bv*[height<=1080]+ba/b"
)

# yt-dlp asks the site once or twice; a page that takes longer is not coming.
RESOLVE_TIMEOUT = 60

# YouTube serves the streams of a video with an ad before it only once the ad
# could have been skipped, a few seconds later. An ad longer than this is not
# waited for: the video then fails with an error instead of a spinner.
MAX_RELEASE_WAIT = 30

# The request headers the streams are fetched with, as yt-dlp says the site
# expects them. Others (Accept, Sec-Fetch-*) GStreamer sets itself.
_KEPT_HEADERS = ("User-Agent", "Referer", "Origin", "Cookie")

# The start of a stream read to find its segment index: ftyp, moov and sidx of
# a long 1080p video fit in a few kilobytes.
_HEAD_BYTES = 65536
_HEAD_TIMEOUT = 10

# How often the position under the controls moves while playing.
_POSITION_INTERVAL_MS = 250


class WebVideoError(Exception):
    """A link that cannot be played. ``missing_tool`` when yt-dlp is not there."""

    def __init__(self, message: str, missing_tool: bool = False) -> None:
        super().__init__(message)
        self.missing_tool = missing_tool


@dataclass(frozen=True)
class WebVideo:
    """What plays for a link: one or two stream URIs and how to fetch them."""

    page_url: str
    title: str
    video_uri: str
    audio_uri: str | None = None
    headers: tuple[tuple[str, str], ...] = field(default=())
    is_live: bool = False
    duration: float | None = None

    @property
    def uris(self) -> list[str]:
        """Each stream to open once: a single URI carries picture and sound."""
        if self.audio_uri and self.audio_uri != self.video_uri:
            return [self.video_uri, self.audio_uri]
        return [self.video_uri]


def is_web_url(text: str) -> bool:
    try:
        parts = urlsplit(text)
    except ValueError:
        return False
    return parts.scheme.lower() in WEB_SCHEMES and bool(parts.netloc)


def is_direct_media(url: str) -> bool:
    """A link straight to a video file, which needs no yt-dlp."""
    return PurePosixPath(urlsplit(url).path).suffix.lower() in VIDEO_EXTENSIONS


def title_for(url: str) -> str:
    """The name shown before yt-dlp knows better: the file name, else the site."""
    parts = urlsplit(url)
    name = unquote(PurePosixPath(parts.path).name)
    return name or parts.netloc


def web_item(url: str) -> MediaItem:
    """The viewer's item for a link: a video whose path is the link itself."""
    return MediaItem(
        id=0,
        path=url,
        category=WEB_CATEGORY,
        media_type="video",
        folder=urlsplit(url).netloc,
        name=title_for(url),
        mtime=time.time(),
        size=0,
    )


def _headers(source: dict[str, Any]) -> tuple[tuple[str, str], ...]:
    raw = source.get("http_headers") or {}
    return tuple((k, str(raw[k])) for k in _KEPT_HEADERS if raw.get(k))


def _stream_uri(fmt: dict[str, Any]) -> str:
    # Segmented DASH has no single file to fetch; its manifest plays instead.
    if str(fmt.get("protocol", "")).startswith("http_dash_segments") and fmt.get("manifest_url"):
        return str(fmt["manifest_url"])
    uri = fmt.get("url")
    if not uri:
        raise WebVideoError("yt-dlp named a format without a URL")
    return str(uri)


def parse_info(page_url: str, info: dict[str, Any]) -> WebVideo:
    """Turn yt-dlp's JSON for one video into the streams to play."""
    if info.get("_type") == "playlist":
        entries = [e for e in info.get("entries") or [] if e]
        if not entries:
            raise WebVideoError("the link is an empty playlist")
        info = entries[0]
    title = str(info.get("title") or title_for(page_url))
    is_live = bool(info.get("is_live"))
    requested = info.get("requested_formats")
    if requested:
        video = next((f for f in requested if f.get("vcodec") not in (None, "none")), None)
        audio = next((f for f in requested
                      if f.get("acodec") not in (None, "none") and f is not video), None)
        if video is None:
            raise WebVideoError("yt-dlp found no picture for the link")
        return WebVideo(
            page_url=page_url,
            title=title,
            video_uri=_stream_uri(video),
            audio_uri=_stream_uri(audio) if audio else None,
            headers=_headers(video) or _headers(info),
            is_live=is_live,
            duration=_duration(info),
        )
    return WebVideo(
        page_url=page_url,
        title=title,
        video_uri=_stream_uri(info),
        headers=_headers(info),
        is_live=is_live,
        duration=_duration(info),
    )


def _duration(info: dict[str, Any]) -> float | None:
    try:
        seconds = float(info.get("duration") or 0)
    except (TypeError, ValueError):
        return None
    return seconds if seconds > 0 else None


def segment_base(head: bytes) -> tuple[int, int, int] | None:
    """Where a fragmented MP4 keeps its header and its segment index.

    Walks the top-level boxes of the file's first bytes: the header is
    everything up to the end of moov, the index is the sidx box after it. None
    when there is no sidx before the first fragment (a plain MP4, a WebM).
    Returns (last byte of the header, first and last byte of the index).
    """
    pos, header_end = 0, None
    while pos + 8 <= len(head):
        size, kind = struct.unpack(">I4s", head[pos:pos + 8])
        if size == 1 and pos + 16 <= len(head):
            size = struct.unpack(">Q", head[pos + 8:pos + 16])[0]
        if size < 8:
            return None
        if kind == b"moov":
            header_end = pos + size - 1
        elif kind == b"sidx":
            return (header_end, pos, pos + size - 1) if header_end is not None else None
        elif kind in (b"moof", b"mdat"):
            return None
        pos += size
    return None


def fetch_head(url: str, headers: tuple[tuple[str, str], ...]) -> bytes:
    """The first bytes of a stream, as the site would send them to the player."""
    request = Request(url, headers={**dict(headers), "Range": f"bytes=0-{_HEAD_BYTES - 1}"})
    with urlopen(request, timeout=_HEAD_TIMEOUT) as response:  # noqa: S310 - http(s) only, checked by the caller
        return response.read(_HEAD_BYTES)


def dash_manifest(video: WebVideo, ranges: dict[str, tuple[int, int, int]]) -> str:
    """A DASH manifest with one representation per stream, each a whole file."""
    sets = []
    for kind, uri in (("video", video.video_uri), ("audio", video.audio_uri)):
        header_end, index_start, index_end = ranges[kind]
        sets.append(
            f'<AdaptationSet contentType="{kind}" mimeType="{kind}/mp4">'
            f'<Representation id="{kind}" bandwidth="1000000">'
            f'<BaseURL>{html.escape(str(uri))}</BaseURL>'
            f'<SegmentBase indexRange="{index_start}-{index_end}">'
            f'<Initialization range="0-{header_end}"/></SegmentBase>'
            "</Representation></AdaptationSet>"
        )
    length = f' mediaPresentationDuration="PT{video.duration:.3f}S"' if video.duration else ""
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static" minBufferTime="PT2S"'
        f' profiles="urn:mpeg:dash:profile:isoff-on-demand:2011"{length}>'
        f'<Period>{"".join(sets)}</Period></MPD>'
    )


def as_dash(video: WebVideo, fetch: Callable[..., bytes] = fetch_head) -> WebVideo:
    """Separate fragmented MP4 streams as one DASH manifest, so seeking works.

    Anything else stays as it is: one stream, a live one, a stream without an
    index or one whose start cannot be read plays from its own URIs.
    """
    if len(video.uris) != 2 or video.is_live:
        return video
    if not all(is_web_url(uri) for uri in video.uris):
        return video
    ranges = {}
    for kind, uri in (("video", video.video_uri), ("audio", video.audio_uri)):
        try:
            found = segment_base(fetch(uri, video.headers))
        except (OSError, ValueError) as err:
            LOGGER.info("Cannot read the start of the %s stream: %s", kind, err)
            return video
        if found is None:
            return video
        ranges[kind] = found
    manifest = dash_manifest(video, ranges)
    uri = "data:application/dash+xml;base64," + base64.b64encode(manifest.encode()).decode()
    return WebVideo(page_url=video.page_url, title=video.title, video_uri=uri,
                    headers=video.headers, duration=video.duration)


def release_wait(info: dict[str, Any], now: float) -> float:
    """Seconds until the site serves the chosen streams, as yt-dlp says."""
    if info.get("_type") == "playlist":  # its first video plays, see parse_info
        info = next((e for e in info.get("entries") or [] if e), {})
    times = [fmt.get("available_at") for fmt in info.get("requested_formats") or [info]]
    release = max((t for t in times if isinstance(t, (int, float))), default=0)
    return min(max(release - now, 0), MAX_RELEASE_WAIT)


def resolve(
    url: str,
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    which: Callable[[str], str | None] = shutil.which,
    fetch: Callable[..., bytes] = fetch_head,
    sleep: Callable[[float], None] = time.sleep,
) -> WebVideo:
    """The streams behind a link. Blocks for seconds: call it off the main loop."""
    if not is_web_url(url):
        raise WebVideoError("not a web link")
    if is_direct_media(url):
        return WebVideo(page_url=url, title=title_for(url), video_uri=url)
    tool = which("yt-dlp")
    if tool is None:
        raise WebVideoError("yt-dlp is not installed", missing_tool=True)
    try:
        proc = run(
            [tool, "--dump-single-json", "--no-playlist", "--no-warnings",
             "--format", FORMAT, "--", url],
            capture_output=True, text=True, timeout=RESOLVE_TIMEOUT,
        )
    except subprocess.TimeoutExpired as err:
        raise WebVideoError("yt-dlp took too long") from err
    except OSError as err:
        raise WebVideoError(f"yt-dlp could not run: {err}") from err
    if proc.returncode != 0:
        lines = (proc.stderr or "").strip().splitlines()
        raise WebVideoError(lines[-1] if lines else f"yt-dlp failed ({proc.returncode})")
    try:
        info = json.loads(proc.stdout)
    except ValueError as err:
        raise WebVideoError("yt-dlp gave no readable answer") from err
    if not isinstance(info, dict):
        raise WebVideoError("yt-dlp gave no readable answer")
    video = parse_info(url, info)
    wait = release_wait(info, time.time())
    if wait > 0:
        sleep(wait)
    return as_dash(video, fetch)


# A download without ffmpeg cannot join separate picture and sound: then one
# stream that carries both, the best up to 1080p.
SINGLE_FILE_FORMAT = "b[height<=1080][vcodec!^=av01]/b[height<=1080]/b"
# The name of a downloaded video: its title, cut to fit a file name, and the
# site's id, so two videos of the same title do not overwrite each other.
DOWNLOAD_NAME = "%(title).150B [%(id)s].%(ext)s"
_PROGRESS = re.compile(r"^muga-progress:\s*([\d.]+)%")
_FILE = "muga-file:"


def download_command(tool: str, url: str, folder: Path, can_merge: bool) -> list[str]:
    """yt-dlp's arguments for one video into folder, with lines Muga reads.

    Progress comes as "muga-progress: 42.0%", the finished file as
    "muga-file: PATH"; --print alone would only simulate, and keep quiet
    about the progress without --progress.
    """
    return [
        tool, "--no-playlist", "--no-warnings", "--newline", "--no-simulate", "--progress",
        "--format", FORMAT if can_merge else SINGLE_FILE_FORMAT,
        "--paths", str(folder), "--output", DOWNLOAD_NAME,
        "--progress-template", "download:muga-progress:%(progress._percent_str)s",
        "--print", f"after_move:{_FILE}%(filepath)s",
        "--", url,
    ]


def download(
    url: str,
    folder: Path,
    progress: Callable[[float], None] = lambda _percent: None,
    spawn: Callable[..., Any] = subprocess.Popen,
    which: Callable[[str], str | None] = shutil.which,
) -> Path:
    """Save the video behind a link in folder; the path of the file. Blocks."""
    if not is_web_url(url):
        raise WebVideoError("not a web link")
    tool = which("yt-dlp")
    if tool is None:
        raise WebVideoError("yt-dlp is not installed", missing_tool=True)
    folder.mkdir(parents=True, exist_ok=True)
    args = download_command(tool, url, folder, can_merge=which("ffmpeg") is not None)
    try:
        proc = spawn(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                     stderr=subprocess.STDOUT, text=True, bufsize=1)
    except OSError as err:
        raise WebVideoError(f"yt-dlp could not run: {err}") from err
    saved, last_error = None, ""
    for line in proc.stdout:
        line = line.strip()
        found = _PROGRESS.match(line)
        if found:
            progress(min(float(found.group(1)), 100.0))
        elif line.startswith(_FILE):
            saved = line[len(_FILE):]
        elif line.startswith("ERROR:"):
            last_error = line
    code = proc.wait()
    if code != 0 or not saved:
        raise WebVideoError(last_error or f"yt-dlp failed ({code})")
    return Path(saved)


def _gst() -> Any:
    from gi.repository import Gst  # noqa: PLC0415 - GStreamer only when a link plays

    if not Gst.is_initialized():
        Gst.init(None)
    return Gst


def can_play_streams() -> bool:
    """Whether GStreamer has what WebVideoStream builds its pipeline from."""
    try:
        gi.require_version("Gst", "1.0")
        Gst = _gst()
    except (ImportError, ValueError):
        return False
    return all(Gst.ElementFactory.find(name) is not None
               for name in ("uridecodebin", "gtk4paintablesink", "autoaudiosink", "volume"))


def _is_raw_video(caps: Any) -> bool:
    return bool(caps) and caps.get_size() > 0 and caps.get_structure(0).get_name() == "video/x-raw"


class WebVideoStream(Gtk.MediaStream):
    """Plays a ``WebVideo`` in one pipeline, picture and sound in step.

    Each stream URI gets a uridecodebin. The first picture any of them decodes
    goes to gtk4paintablesink, the first sound to the audio sink; anything else
    (a second sound track, the picture of a combined stream meant only for its
    sound) is dropped. The paintable of the sink is what this stream draws.
    """

    __gtype_name__ = "MugaWebVideoStream"

    # Where the sound goes; the tests put a fakesink here.
    AUDIO_SINK = "autoaudiosink"

    def __init__(self, video: WebVideo) -> None:
        super().__init__()
        gi.require_version("Gst", "1.0")
        Gst = _gst()
        self._Gst = Gst
        self.video = video
        self._prepared_sent = False
        self._position_source = 0
        self._bus_watch = False
        self._video_linked = False
        self._audio_linked = False
        # pad-added and no-more-pads come from each source's streaming thread
        self._link_lock = threading.Lock()
        self._sources_done = 0

        self._pipeline = Gst.Pipeline.new("muga-web-video")
        self._video_sink = Gst.ElementFactory.make("gtk4paintablesink", None)
        self._video_queue = Gst.ElementFactory.make("queue", None)
        self._audio_queue = Gst.ElementFactory.make("queue", None)
        self._audio_convert = Gst.ElementFactory.make("audioconvert", None)
        self._audio_resample = Gst.ElementFactory.make("audioresample", None)
        self._volume = Gst.ElementFactory.make("volume", None)
        self._audio_sink = Gst.ElementFactory.make(self.AUDIO_SINK, None)
        # No videoconvert: the decoder settles on what the sink takes directly
        # (NV12 or I420 in memory, GL textures, DMABufs), and a hardware
        # decoder's own memory (CUDA, say) would be beyond videoconvert anyway.
        chain_video = (self._video_queue, self._video_sink)
        chain_audio = (self._audio_queue, self._audio_convert, self._audio_resample,
                       self._volume, self._audio_sink)
        if any(element is None for element in chain_video + chain_audio):
            raise WebVideoError("a GStreamer element for playback is missing")
        # The sound chain joins when a stream brings sound: a sink nothing
        # flows into would hold the whole pipeline back from starting.
        self._audio_chain = chain_audio
        for element in chain_video:
            self._pipeline.add(element)
        for upstream, downstream in zip(chain_video, chain_video[1:]):
            upstream.link(downstream)

        for uri in video.uris:
            source = Gst.ElementFactory.make("uridecodebin", None)
            source.set_property("uri", uri)
            source.connect("source-setup", self._on_source_setup)
            source.connect("pad-added", self._on_pad_added)
            source.connect("no-more-pads", self._on_no_more_pads)
            source.connect("autoplug-query", self._on_autoplug_query)
            self._pipeline.add(source)

        self._paintable: Gdk.Paintable = self._video_sink.get_property("paintable")
        self._paintable.connect("invalidate-contents", lambda *_: self.invalidate_contents())
        self._paintable.connect("invalidate-size", lambda *_: self.invalidate_size())

        # Sound plays in time with the picture, whatever sink it ends in
        if self._audio_sink.find_property("sync") is not None:
            self._audio_sink.set_property("sync", True)

        self._bus = self._pipeline.get_bus()
        self._bus.add_watch(GLib.PRIORITY_DEFAULT, self._on_bus_message)
        self._bus_watch = True
        result = self._pipeline.set_state(Gst.State.PAUSED)
        if result == Gst.StateChangeReturn.NO_PREROLL:
            # A live stream does not preroll: it has no length and no seeking
            self._send_prepared()
        elif result == Gst.StateChangeReturn.FAILURE:
            idle_error = GLib.Error.new_literal(
                GLib.quark_from_string("muga-web-video"), "the stream could not start", 0)
            GLib.idle_add(self._report_error, idle_error)

    # -- sources ------------------------------------------------------------

    def _on_source_setup(self, _bin: Any, source: Any) -> None:
        headers = dict(self.video.headers)
        props = {p.name for p in source.list_properties()}
        agent = headers.pop("User-Agent", None)
        if agent and "user-agent" in props:
            source.set_property("user-agent", agent)
        if headers and "extra-headers" in props:
            extra = self._Gst.Structure.new_empty("extra-headers")
            for key, value in headers.items():
                extra.set_value(key, value)
            source.set_property("extra-headers", extra)

    def _on_pad_added(self, _bin: Any, pad: Any) -> None:
        caps = pad.get_current_caps() or pad.query_caps(None)
        kind = caps.get_structure(0).get_name() if caps and caps.get_size() else ""
        ok = self._Gst.PadLinkReturn.OK
        with self._link_lock:
            if kind.startswith("video/") and not self._video_linked:
                self._video_linked = pad.link(self._video_queue.get_static_pad("sink")) == ok
                if self._video_linked:
                    return
            elif kind.startswith("audio/") and not self._audio_linked:
                self._add_audio_chain()
                self._audio_linked = pad.link(self._audio_queue.get_static_pad("sink")) == ok
                if self._audio_linked:
                    return
        # Not wanted: drop it, or the decoder stops with "not linked"
        sink = self._Gst.ElementFactory.make("fakesink", None)
        sink.set_property("sync", False)
        self._pipeline.add(sink)
        sink.sync_state_with_parent()
        pad.link(sink.get_static_pad("sink"))

    def _on_autoplug_query(self, _bin: Any, _pad: Any, _element: Any, query: Any) -> bool:
        """Answer a video decoder's questions with what the sink takes.

        A decoder settles its output before its pad is linked to anything; asked
        nothing, a hardware decoder picks its own memory (CUDA on a PC), which
        the sink cannot show. playbin answers these queries the same way.
        """
        Gst = self._Gst
        if query.type not in (Gst.QueryType.CAPS, Gst.QueryType.ACCEPT_CAPS):
            return False
        sink_pad = self._video_sink.get_static_pad("sink")
        if query.type == Gst.QueryType.CAPS:
            wanted = query.parse_caps()
            if not _is_raw_video(wanted):
                return False
            query.set_caps_result(sink_pad.query_caps(wanted))
            return True
        caps = query.parse_accept_caps()
        if not _is_raw_video(caps):
            return False
        query.set_accept_caps_result(sink_pad.query_accept_caps(caps))
        return True

    def _add_audio_chain(self) -> None:
        chain = self._audio_chain
        for element in chain:
            self._pipeline.add(element)
        for upstream, downstream in zip(chain, chain[1:]):
            upstream.link(downstream)
        # Sink first, so nothing upstream pushes into an element still stopped
        for element in reversed(chain):
            element.sync_state_with_parent()

    def _on_no_more_pads(self, _bin: Any) -> None:
        with self._link_lock:
            self._sources_done += 1
            no_picture = self._sources_done == len(self.video.uris) and not self._video_linked
        if no_picture:
            # A sink nothing flows into never lets the pipeline start
            error = GLib.Error.new_literal(
                GLib.quark_from_string("muga-web-video"), "the link has no picture", 0)
            GLib.idle_add(self._report_error, error)

    # -- bus ------------------------------------------------------------------

    def _on_bus_message(self, _bus: Any, message: Any) -> bool:
        Gst = self._Gst
        if message.type == Gst.MessageType.ASYNC_DONE:
            self._send_prepared()
        elif message.type == Gst.MessageType.DURATION_CHANGED and self._prepared_sent:
            self.update(self.get_timestamp())
        elif message.type == Gst.MessageType.EOS:
            self._stop_position_updates()
            self.stream_ended()
        elif message.type == Gst.MessageType.ERROR:
            error, debug = message.parse_error()
            LOGGER.warning("Web video failed: %s (%s)", error.message, debug)
            self._report_error(error)
            self._bus_watch = False
            return False
        return True

    def _report_error(self, error: GLib.Error) -> bool:
        self._stop_position_updates()
        if self._pipeline is not None:
            self._pipeline.set_state(self._Gst.State.NULL)
        if self.get_error() is None:
            self.gerror(error)
        return False

    def _send_prepared(self) -> None:
        if self._prepared_sent:
            if self.is_seeking():
                self.seek_success()
            return
        self._prepared_sent = True
        Gst = self._Gst
        ok, duration = self._pipeline.query_duration(Gst.Format.TIME)
        seekable = False
        query = Gst.Query.new_seeking(Gst.Format.TIME)
        if self._pipeline.query(query):
            _fmt, seekable, _start, _end = query.parse_seeking()
        if self.video.is_live:
            seekable = False
        self.stream_prepared(
            self._audio_linked,
            True,
            bool(seekable),
            duration // 1000 if ok and duration > 0 else 0,
        )

    def _position_tick(self) -> bool:
        ok, position = self._pipeline.query_position(self._Gst.Format.TIME)
        if ok and position >= 0:
            self.update(position // 1000)
        return True

    def _stop_position_updates(self) -> None:
        if self._position_source:
            GLib.source_remove(self._position_source)
            self._position_source = 0

    # -- Gtk.MediaStream ------------------------------------------------------

    def do_play(self) -> bool:
        if self._pipeline is None:
            return False
        if self._pipeline.set_state(self._Gst.State.PLAYING) == self._Gst.StateChangeReturn.FAILURE:
            return False
        if not self._position_source:
            self._position_source = GLib.timeout_add(_POSITION_INTERVAL_MS, self._position_tick)
        return True

    def do_pause(self) -> None:
        self._stop_position_updates()
        if self._pipeline is not None:
            self._pipeline.set_state(self._Gst.State.PAUSED)

    def do_seek(self, timestamp: int) -> None:
        Gst = self._Gst
        flags = Gst.SeekFlags.FLUSH | Gst.SeekFlags.ACCURATE
        if self._pipeline is None or not self._pipeline.seek_simple(Gst.Format.TIME, flags, timestamp * 1000):
            self.seek_failed()
            return
        # The pipeline prerolls again and says ASYNC_DONE, which ends the seek
        self.update(timestamp)

    def do_update_audio(self, muted: bool, volume: float) -> None:
        self._volume.set_property("mute", muted)
        self._volume.set_property("volume", volume)

    # -- Gdk.Paintable, through the sink's paintable ---------------------------

    def do_snapshot(self, snapshot: Gdk.Snapshot, width: float, height: float) -> None:
        self._paintable.snapshot(snapshot, width, height)

    def do_get_current_image(self) -> Gdk.Paintable:
        return self._paintable.get_current_image()

    def do_get_intrinsic_width(self) -> int:
        return self._paintable.get_intrinsic_width()

    def do_get_intrinsic_height(self) -> int:
        return self._paintable.get_intrinsic_height()

    def do_get_intrinsic_aspect_ratio(self) -> float:
        return self._paintable.get_intrinsic_aspect_ratio()

    # -- end --------------------------------------------------------------------

    def close(self) -> None:
        """Stop and let go of the network streams. Safe to call twice."""
        self._stop_position_updates()
        if self._bus_watch:
            self._bus.remove_watch()
            self._bus_watch = False
        if self._pipeline is not None:
            self._pipeline.set_state(self._Gst.State.NULL)
            self._pipeline = None


GObject.type_register(WebVideoStream)
