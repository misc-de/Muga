"""Video thumbnails through the real external tools.

The video branch writes to a private ``*.tmp`` sibling and renames it into
place. Both tools pick their output format from the file extension, so without
an explicit format ffmpeg refused the ``.tmp`` name outright and every video in
the Flatpak — whose GNOME runtime ships ffmpeg but not ffmpegthumbnailer — went
without a thumbnail. These tests run the actual binaries and are skipped where
they are not installed.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

import muga.thumbnails as thumbnails
from muga.thumbnails import Thumbnailer

PILImage = pytest.importorskip("PIL.Image")

FFMPEG = shutil.which("ffmpeg")
FFMPEGTHUMBNAILER = shutil.which("ffmpegthumbnailer")
needs_ffmpeg = pytest.mark.skipif(FFMPEG is None, reason="ffmpeg not installed")


@pytest.fixture()
def thumbnailer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Thumbnailer:
    monkeypatch.setattr(thumbnails, "THUMB_DIR", tmp_path / "thumbs")
    return Thumbnailer()


def _make_clip(path: Path, seconds: float) -> Path:
    """A phone-like clip: yuv420p, 720p, in whatever codec ffmpeg defaults to."""
    subprocess.run(
        [
            FFMPEG, "-y", "-loglevel", "error",
            "-f", "lavfi", "-i", f"testsrc=duration={seconds}:size=1280x720:rate=30",
            "-pix_fmt", "yuv420p", str(path),
        ],
        check=True,
    )
    return path


def _only_ffmpeg(monkeypatch: pytest.MonkeyPatch) -> None:
    """Hide ffmpegthumbnailer, as the GNOME runtime does."""
    real_which = shutil.which
    monkeypatch.setattr(
        thumbnails.shutil, "which",
        lambda name, *a, **kw: None if name == "ffmpegthumbnailer" else real_which(name, *a, **kw),
    )


def _assert_jpeg_thumbnail(result: str | None, target: Path) -> None:
    assert result == str(target)
    with PILImage.open(target) as img:
        assert img.format == "JPEG"
        assert img.width == 320
    assert not list(target.parent.glob("*.tmp")), "temp file left behind"


@needs_ffmpeg
def test_ffmpeg_alone_makes_a_video_thumbnail(
    thumbnailer: Thumbnailer, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _only_ffmpeg(monkeypatch)
    clip = _make_clip(tmp_path / "clip.mp4", 3)

    result = thumbnailer.ensure_thumbnail(clip, "video")

    _assert_jpeg_thumbnail(result, thumbnailer.thumb_path_for(clip))


@needs_ffmpeg
def test_a_clip_shorter_than_the_seek_still_gets_a_thumbnail(
    thumbnailer: Thumbnailer, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The frame at one second does not exist in a half-second clip; the
    first frame stands in."""
    _only_ffmpeg(monkeypatch)
    clip = _make_clip(tmp_path / "short.mp4", 0.5)

    result = thumbnailer.ensure_thumbnail(clip, "video")

    _assert_jpeg_thumbnail(result, thumbnailer.thumb_path_for(clip))


@needs_ffmpeg
@pytest.mark.skipif(FFMPEGTHUMBNAILER is None, reason="ffmpegthumbnailer not installed")
def test_ffmpegthumbnailer_writes_a_jpeg(thumbnailer: Thumbnailer, tmp_path: Path) -> None:
    """Without ``-c jpeg`` it fell back to PNG inside the ``.jpg``."""
    clip = _make_clip(tmp_path / "clip.mp4", 3)

    result = thumbnailer.ensure_thumbnail(clip, "video")

    _assert_jpeg_thumbnail(result, thumbnailer.thumb_path_for(clip))
