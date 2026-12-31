"""Camera window — frameless live preview + still capture using GStreamer."""
from __future__ import annotations

import logging
import threading
from pathlib import Path
from typing import Any, Callable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Gst", "1.0")
gi.require_version("Graphene", "1.0")

from gi.repository import Adw, Gdk, GLib, Graphene, Gtk


from . import camera_controls
from .camera_controls import V4l2Control
from .camera_geo import GeoClient
from .camera_torch import set_torch_sysfs
from .camera_orientation import (
    OrientationClient,
    ORIENT_NORMAL,
    ORIENT_BOTTOM_UP,
    ORIENT_LEFT_UP,
    ORIENT_RIGHT_UP,
    is_landscape as orientation_is_landscape,
)

LOGGER = logging.getLogger(__name__)

# Set MUGA_CAMERA_DEBUG=1 in the environment to surface the camera's
# pipeline diagnostics on stderr — see camera_debug.py.

from .camera_capture_io import CameraCaptureIOMixin
from .camera_debug import dlog as _dlog
from .camera_menus import CameraMenusMixin
from .camera_video import CameraVideoMixin
from .camera_devices import _is_halium_device
from .camera_orientation import _ICON_ROTATION_DEG


# ---- Layout constants ----------------------------------------------
# Pixel values used by _apply_layout_for / _position_* methods. Pulled
# out so tuning the chrome no longer means hunting through 4 different
# helper functions.
_BRACKET_INSET = 50          # corner-bracket inset from image edge
_OPTIONS_NOTCH_MARGIN = 40   # gap above the options bar (clear of notch
                             # in portrait).
_OPTIONS_BAR_SIDE = 30       # options-bar edge inset in landscape — per
                             # user spec ("icon im landscape 30px vom
                             # rahmen weg").
_SHUTTER_SIDE_MARGIN = 24    # shutter inset from screen edge in portrait
                             # handed mode (corner placement).
_SHUTTER_LANDSCAPE_INSET = 70  # shutter edge inset in landscape — per user
                               # spec ("auslöser 70px im normal modus").
                               # Also used as the portrait-NEUTRAL bottom
                               # inset (single source of truth).
_RECORD_DOT_INSET = 16       # record-dot inset from image rect
_SHUTTER_SIZE = 76           # shutter diameter (CSS ring is drawn to fit)
_SWIPE_HINT_INSET = 20       # min. swipe-hint inset from the screen edge
_SWIPE_HINT_GAP = 14         # gap between shutter rim and swipe hint
_SWIPE_HINT_THICKNESS = 36   # fallback hint extent across its text, used
_SWIPE_HINT_LENGTH = 150     # fallback extent along it — both only apply
                             # when measure() can't answer yet (no window).
_ICON_PIXEL_SIZE = 26

# Which widget edge the user perceives as "down" per device orientation.
# The compositor keeps the surface in portrait and rotates the buffer, so
# in landscape the user's vertical axis runs along the widget's x axis.
_USER_DOWN_EDGE = {
    ORIENT_NORMAL: "bottom",
    ORIENT_BOTTOM_UP: "top",
    ORIENT_LEFT_UP: "end",
    ORIENT_RIGHT_UP: "start",
}

# --- Halium / gst-droid quirks ------------------------------------
# Numbers carved out of the previously-scattered magic constants in
# pipeline-string builders. The actual caps strings still reference
# them inline (changing those strings means re-validating on a real
# Halium device), but at least the values now have names that explain
# why they are what they are.
#
# - Preview is capped to 720p @ 24fps on Halium because anything higher
#   piles memory in droidcamsrc's pool and OOMs phosh within seconds.
# - The image-capture path through `vfsrc` peaks at 2560 px regardless
#   of the requested cap — a HAL limit on this hardware. Full sensor
#   resolution is only reachable via the `imgsrc` pad in mode=1, which
#   has its own start-capture deadlock issues this build can't navigate.
_HALIUM_PREVIEW_CAP_W = 1280
_HALIUM_PREVIEW_CAP_H = 720
_HALIUM_PREVIEW_FPS = 24
_HALIUM_IMAGE_MAX_VIA_VFSRC = 2560

# How the transient image pipeline decides the HAL is ready for
# `start-capture`. It used to be a flat 500 ms wait — long enough on any
# device, and dead time on every one of them, which the user pays twice:
# once as shutter lag, and once as motion blur, because the frame the HAL
# finally takes is that much later than the one they framed.
#
# Counting viewfinder buffers measures the thing the delay was standing in
# for: droidcamsrc only produces them once its Photography reconfigure has
# gone through. Three rather than one — the first buffer can still be the
# half-configured one the HAL emits on its way up, and three at 24-30 fps
# is ~100 ms, so this is still well inside the old ceiling.
_IMAGE_VF_FRAMES_BEFORE_CAPTURE = 3
# ...and if this HAL never produces one, fall back to firing anyway. Same
# 500 ms as before, now a ceiling rather than the normal case.
_IMAGE_CAPTURE_CEILING_MS = 500

# Ceiling for the HAL's automatic exposure, in microseconds (1/30 s).
#
# Left to itself in a dim room, this HAL picks an exposure long enough that
# handshake smears the whole frame — a shot that looked sharp in the preview
# lands on disk as streaks. The preview never showed that, because at 24 fps
# it cannot expose longer than ~1/24 s; the still capture has no such limit.
#
# So give it one. Capped, the HAL raises gain instead of holding the shutter
# open, which trades noise for a photo that is actually there — the bargain
# every phone camera makes. 1/30 s is about the hand-held floor for this
# lens (5.5 mm, ~26 mm equivalent), and it applies to the preview too, so
# what the user frames is what the capture exposes.
#
# A HAL that does not implement the property ignores it, which costs
# nothing; _apply_exposure_ceiling logs either way.
_MAX_EXPOSURE_TIME_US = 33333

# gst-droid `flash-mode` property values (matching the
# GstDroidCamSrcFlashMode enum exposed by droidcamsrc). Used by the
# flash / torch toggle:
#   - Photo: FLASH_ON (2) → HAL fires the flash once at capture.
#   - Video: direct sysfs torch → LED stays on while the video light
#     toggle is active.
#   - Off: FLASH_OFF (0).
_FLASH_MODE_OFF = 0
_FLASH_MODE_AUTO = 1
_FLASH_MODE_ON = 2
_FLASH_MODE_TORCH = 3


# Shared letterbox-math helper — now lives in camera_widgets next to
# ImageChrome (its primary consumer). Re-imported here so the existing
# _compute_image_rect call sites in CameraWindow keep working.
from .camera_widgets import compute_image_rect as _compute_image_rect


_CSS_PATH = Path(__file__).parent / "data" / "camera.css"

_corner_css_installed = False


def _ensure_css() -> None:
    global _corner_css_installed
    if _corner_css_installed:
        return
    display = Gdk.Display.get_default()
    if display is None:
        return
    provider = Gtk.CssProvider()
    provider.load_from_path(str(_CSS_PATH))
    Gtk.StyleContext.add_provider_for_display(
        display, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
    )
    _corner_css_installed = True


class CameraError(RuntimeError):
    pass


def _gst() -> Any:
    try:
        from gi.repository import Gst as _Gst
    except (ImportError, ValueError) as exc:
        raise CameraError("GStreamer Python bindings not found (python3-gst-1.0)") from exc
    _Gst.init(None)
    return _Gst


def camera_supported() -> bool:
    try:
        gst = _gst()
    except CameraError:
        return False
    return (
        gst.ElementFactory.find("v4l2src") is not None
        or gst.ElementFactory.find("autovideosrc") is not None
        or gst.ElementFactory.find("droidcamsrc") is not None
    )


# Device enumeration + caps helpers live in camera_devices. We import
# under the original underscore-prefixed names so the existing call
# sites in CameraWindow don't need updating.
from .camera_devices import (
    enumerate_devices as _enumerate_devices,
    modes_from_caps as _modes_from_caps,
    resolutions_from_caps as _resolutions_from_caps,
)


# Custom drawing widgets live in camera_widgets. They were renamed to
# drop the leading underscore (now they're public to the camera_*
# module set); we alias back to the original names so the call sites
# in CameraWindow don't move.
from .camera_widgets import (
    ImageChrome as _ImageChrome,
    MirroredPicture,
    RotatableIcon as _RotatableIcon,
    RotatableLabel as _RotatableLabel,
)


# ----------------------------------------------------------------------
# Main window
# ----------------------------------------------------------------------


class CameraWindow(
    CameraCaptureIOMixin,
    CameraMenusMixin,
    CameraVideoMixin,
    Adw.Window,
):
    def __init__(
        self,
        parent: Gtk.Window,
        save_dir: Path,
        translator: Callable[[str], str] | None = None,
        on_captured: Callable[[Path], None] | None = None,
        handedness: str = "right",
        video_dir: Path | None = None,
        settings: Any = None,
    ) -> None:
        super().__init__()
        _ensure_css()
        self._ = translator or (lambda s: s)
        self.set_transient_for(parent)
        self.set_modal(False)
        self.set_decorated(False)
        self.set_default_size(820, 540)
        # Fullscreen the camera window. Phosh's top status bar otherwise
        # overlaps the window's top edge and eats clicks on the upper
        # icon row (the user can see the icons but presses go to the
        # system bar). Fullscreen also matches the typical phone-camera
        # experience and means the picture rect uses the entire screen.
        self.fullscreen()
        self.set_title(self._("Camera"))
        self.add_css_class("camera-root")

        self._save_dir = Path(save_dir)
        self._video_dir = Path(video_dir) if video_dir is not None else self._save_dir
        self._on_captured = on_captured
        self._handedness = (
            handedness if handedness in ("left", "right", "neutral") else "right"
        )
        # Seed orientation state up front: the timer button is created
        # in the options bar before the orientation backend starts, and
        # its _RotatableIcon needs to know the current rotation.
        self._device_orientation: str = ORIENT_NORMAL
        # Orientation latched when the shutter fired. Saving happens
        # hundreds of ms (Halium: seconds, the mode-switch rebuilds the
        # whole pipeline) after the frame was taken, so reading
        # _device_orientation at save time tags the photo with wherever
        # the phone has drifted to since — not with how the shot was
        # framed.
        self._capture_orientation: str = ORIENT_NORMAL
        self._applied_layout: str | None = None
        # Tracks the active layout's landscape-ness (bool). Renamed
        # from _layout_landscape to dodge the name clash with the
        # _layout_landscape() method — assigning the bool was
        # shadowing the method on the instance.
        self._layout_is_landscape: bool | None = None
        # List of widgets whose glyph/text needs to rotate with device
        # orientation. Initialised up front because the countdown label
        # and the options-bar icon buttons (all _Rotatable*) register
        # themselves into it as they're built.
        self._rotatable_icons: list = []
        # Settings object (muga.config.Settings) for persisting camera
        # picks (quality, image size, bitrate) across sessions. None
        # means transient — settings won't be saved but defaults apply.
        self._settings = settings
        self._settings_persist_source: int | None = None
        # Photo quality (jpegenc quality, 0-100) and video bitrate (kbps).
        # Initial values come from persisted settings when available.
        if settings is not None:
            self._jpeg_quality: int = int(
                getattr(settings, "camera_jpeg_quality", 92)
            )
            self._video_bitrate_kbps: int = int(
                getattr(settings, "camera_video_bitrate_kbps", 4000)
            )
        else:
            self._jpeg_quality = 92
            self._video_bitrate_kbps = 4000
        self._Gst = _gst()
        self._pipeline: Any = None
        self._bus: Any = None
        self._appsink: Any = None
        # Halium-only: droidcamsrc's imgsrc pad. When present we route
        # the shutter through this instead of the (capped-resolution)
        # vfsrc+jpegenc path, so photos come out at the sensor's native
        # resolution as a HAL-encoded JPEG.
        self._imgsink: Any = None
        self._capture_signal_sink: Any = None
        # Caps-swap state: when we capture on the vfsrc+jpegenc fallback
        # with the Halium 720p cap in place, we temporarily lift the
        # cap to force droidcamsrc to renegotiate to native resolution,
        # then restore. Low-res frames still in flight from before the
        # renegotiation are filtered out via _capture_min_width. (Used
        # only when the image-mode pipeline path fails / is unavailable.)
        self._capture_saved_caps: Any = None
        self._capture_min_width: int = 0
        # Transient image-mode pipeline state. On Halium, the vfsrc pad
        # caps the resolution at ~2560 px even with the capsfilter
        # lifted; full sensor res (e.g. 3864x5152) only comes through
        # droidcamsrc's imgsrc pad in mode=1. We tear down the preview
        # pipeline, build this image-mode pipeline transiently, emit
        # start-capture, save the HAL JPEG, then restore preview. The
        # ~2-3 s during HAL mode-switch is bridged by a spinner overlay.
        self._image_pipeline: Any = None
        self._image_src: Any = None
        self._image_signal_id: int | None = None
        self._image_bus: Any = None
        self._image_timeout_id: int | None = None
        # Deciding when the HAL is ready for start-capture: viewfinder
        # buffers seen so far, the probe counting them, the ceiling that
        # fires anyway if none arrive, and the guard that keeps those two
        # triggers to one capture.
        self._image_vf_probe_pad: Any = None
        self._image_vf_probe_id: int | None = None
        self._image_vf_frames: int = 0
        self._image_capture_delay_id: int | None = None
        self._image_capture_emitted: bool = False
        # Video-record transient pipeline state.
        self._video_pipeline: Any = None
        self._video_src: Any = None
        self._video_bus: Any = None
        self._video_path: Path | None = None
        self._video_finalize_source: int | None = None
        self._preview_appsink: Any = None
        self._preview_signal_id: int | None = None
        self._preview_paintable: Any = None
        self._preview_paintable_signal_id: int | None = None
        self._preview_frame_count = 0
        self._source_frame_count = 0
        self._sink_frame_count = 0
        self._source_probe_pad: Any = None
        self._source_probe_id: int | None = None
        self._sink_probe_pad: Any = None
        self._sink_probe_id: int | None = None
        self._valve: Any = None
        self._capture_signal_id: int | None = None
        self._capture_timeout_id: int | None = None
        self._capsfilter: Any = None
        self._devices: list[dict[str, Any]] = _enumerate_devices(self._Gst)
        self._device_index = 0
        self._busy_capture = False
        # The worker writing the last photo, if one is still in flight.
        # _busy_capture gates the *shutter*, which is re-armed as soon as
        # the frame is in hand; this covers the write that follows it.
        self._save_thread: threading.Thread | None = None
        # Set once the window starts tearing down. GStreamer streaming-thread
        # callbacks (preview/capture sample) and idle_add-deferred pipeline
        # rebuilds can still fire after close; they must bail rather than touch
        # destroyed widgets or build a fresh pipeline that re-grabs the camera.
        self._closing = False
        self._toast_timer: int | None = None
        self._timer_choices = (0, 3, 10)
        self._timer_idx = 0
        self._countdown_value = 0
        self._countdown_source: int | None = None
        self._grid_on = False
        self._zoom = 1.0
        self._zoom_base = 1.0
        self._zoom_max = 4.0
        self._selected_resolution: tuple[int, int] | None = None
        # Halium image-capture target. The transient capture pipeline
        # always asks the HAL for native resolution (HAL's preferred
        # image-resolution is the only one we can reliably get out of
        # gst-droid). If this is non-None, we Pillow-downscale the JPEG
        # to fit inside (w, h) before saving — keeps aspect ratio.
        self._image_resolution: tuple[int, int] | None = None
        if settings is not None:
            stored = getattr(settings, "camera_image_resolution", None)
            if stored and len(stored) == 2:
                try:
                    self._image_resolution = (int(stored[0]), int(stored[1]))
                except Exception:
                    self._image_resolution = None
        self._controls: dict[str, V4l2Control] = {}
        self._controls_built: bool = False
        # Per-device cache so re-opening the popover after a camera switch
        # doesn't trigger another v4l2-ctl probe.
        self._controls_cache: dict[str, dict[str, V4l2Control]] = {}
        self._focus_point: tuple[float, float] | None = None
        self._focus_hide_source: int | None = None
        self._geo: GeoClient | None = None

        overlay = Gtk.Overlay()
        self.set_content(overlay)

        self._picture = MirroredPicture()
        self._picture.set_hexpand(True)
        self._picture.set_vexpand(True)
        self._picture.set_can_shrink(True)
        self._picture.set_content_fit(Gtk.ContentFit.CONTAIN)
        overlay.set_child(self._picture)

        # Brackets + rule-of-thirds grid in a single overlay that tracks
        # the actual letterboxed image rect (not the widget allocation).
        # On a tall phone window the camera image is letterboxed inside
        # the picture widget, so widget-anchored brackets land on the
        # black bars; this places them on the image instead.
        self._chrome = _ImageChrome(self._picture)
        overlay.add_overlay(self._chrome)

        # Tap-to-focus indicator — full-size invisible drawing area that
        # only paints when self._focus_point is set. Picture click coords
        # map 1:1 to this area's coords because both are children of the
        # same Overlay and span the same allocation.
        self._focus_rect = Gtk.DrawingArea()
        self._focus_rect.set_hexpand(True)
        self._focus_rect.set_vexpand(True)
        self._focus_rect.set_can_target(False)
        self._focus_rect.set_draw_func(self._draw_focus_rect)
        overlay.add_overlay(self._focus_rect)

        # Countdown — large centered number shown only while self-timer runs.
        self._countdown = _RotatableLabel()
        self._countdown.set_label("")
        self._countdown.add_css_class("camera-countdown")
        self._countdown.set_halign(Gtk.Align.CENTER)
        self._countdown.set_valign(Gtk.Align.CENTER)
        self._countdown.set_visible(False)
        self._countdown.set_can_target(False)
        overlay.add_overlay(self._countdown)
        # Register so _apply_layout_for rotates the countdown number
        # along with the other icon glyphs.
        self._register_rotatable(self._countdown)

        # Capturing spinner — shown over the (frozen) preview while the
        # transient image-mode pipeline reconfigures the HAL to capture
        # at native sensor resolution. Vertical stack: spinner + label.
        self._capture_spinner_box = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL, spacing=12,
        )
        self._capture_spinner_box.add_css_class("camera-capture-overlay")
        self._capture_spinner_box.set_halign(Gtk.Align.CENTER)
        self._capture_spinner_box.set_valign(Gtk.Align.CENTER)
        self._capture_spinner_box.set_visible(False)
        self._capture_spinner_box.set_can_target(False)
        self._capture_spinner = Gtk.Spinner()
        self._capture_spinner.set_size_request(72, 72)
        self._capture_spinner.set_halign(Gtk.Align.CENTER)
        self._capture_spinner_box.append(self._capture_spinner)
        capture_label = _RotatableLabel()
        capture_label.set_label(self._("Capturing…"))
        capture_label.add_css_class("title-3")
        self._capture_spinner_box.append(capture_label)
        # Register the label so the orientation tick rotates it upright.
        self._register_rotatable(capture_label)
        overlay.add_overlay(self._capture_spinner_box)

        # Recording indicator: red dot that blinks in the user's
        # top-right corner whenever a video recording is in progress.
        # Position adjusts per orientation via _apply_layout_for.
        self._record_dot = Gtk.Box()
        self._record_dot.add_css_class("camera-record-dot")
        self._record_dot.set_visible(False)
        self._record_dot.set_can_target(False)
        self._record_dot.set_halign(Gtk.Align.END)
        self._record_dot.set_valign(Gtk.Align.START)
        self._record_dot.set_margin_top(28)
        self._record_dot.set_margin_end(28)
        overlay.add_overlay(self._record_dot)
        self._record_dot_blink_id: int | None = None

        # Swipe-hint: a small "<- swipe ->" pill that pulses twice when
        # the camera opens, teaching the user that horizontal swipe on
        # the shutter switches photo <-> video. Hides for good after
        # the two pulse cycles.
        self._swipe_hint = _RotatableLabel()
        self._swipe_hint.set_label(self._("←  swipe  →"))
        self._swipe_hint.add_css_class("camera-swipe-hint")
        # Initial alignment; overwritten by _position_swipe_hint as
        # soon as the layout runs for the actual orientation.
        self._swipe_hint.set_halign(Gtk.Align.CENTER)
        self._swipe_hint.set_valign(Gtk.Align.END)
        # Hidden by opacity, not by visibility: _position_swipe_hint
        # measures the pill to stack it against the shutter, and GTK
        # measures an invisible widget as 0x0. can-target is off, so an
        # always-visible-but-transparent pill still swallows no input.
        self._swipe_hint.set_can_target(False)
        self._swipe_hint.set_opacity(0.0)
        overlay.add_overlay(self._swipe_hint)
        self._register_rotatable(self._swipe_hint)
        self._swipe_hint_cycles_left: int = 2
        self._swipe_hint_phase: float = 0.0
        self._swipe_hint_direction: int = 1
        self._swipe_hint_pulse_id: int | None = None

        # Escape closes the window. There's no on-screen close button —
        # on phones the system swipe-from-bottom is used; on desktops the
        # Escape key. (window-close shortcut intentionally omitted from
        # the overlay so it doesn't compete with viewfinder real estate.)
        esc = Gtk.ShortcutController()
        esc.set_scope(Gtk.ShortcutScope.LOCAL)
        esc.add_shortcut(
            Gtk.Shortcut.new(
                Gtk.ShortcutTrigger.parse_string("Escape"),
                Gtk.CallbackAction.new(lambda *_a: (self.close() or True)),
            )
        )
        self.add_controller(esc)

        # Mode-options bar (grid toggle, self-timer, resolution picker,
        # camera gear, geotag). Orientation and anchoring are managed by
        # _apply_layout_for so the bar always sits outside the
        # camera image rect, never on top of it:
        #   portrait  -> horizontal row centred above the picture (fits
        #                in the top letterbox even when it's only ~80 px)
        #   landscape -> vertical column on the side opposite the
        #                shutter (so the user's thumb doesn't shadow it).
        self._options_bar = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL, spacing=10,
        )
        self._options_bar.set_halign(Gtk.Align.CENTER)
        self._options_bar.set_valign(Gtk.Align.START)
        self._options_bar.set_margin_top(16)
        overlay.add_overlay(self._options_bar)
        top_right = self._options_bar  # alias for the appends below

        # Each icon button gets a _RotatableIcon as its child so the
        # glyph can rotate with the device orientation. The list lets us
        # walk all of them in _apply_layout_for. The Gtk.Label-based
        # buttons (timer, resolution) are intentionally not rotated;
        # rotating Pango text inside a narrow pill clips badly.
        # (self._rotatable_icons was initialised earlier so the
        # countdown label can register before this point.)

        def _icon(name: str) -> _RotatableIcon:
            img = _RotatableIcon()
            img.set_from_icon_name(name)
            # Explicit pixel_size so MenuButton's internal layout (which
            # ignored our CSS -gtk-icon-size in some Adwaita versions)
            # renders at the same size as Button/ToggleButton-hosted
            # icons. Matches the .camera-iconbtn image CSS rule.
            img.set_pixel_size(26)
            self._register_rotatable(img)
            return img

        self._grid_button = Gtk.ToggleButton()
        self._grid_button.set_child(_icon("view-grid-symbolic"))
        self._grid_button.add_css_class("camera-iconbtn")
        self._grid_button.set_tooltip_text(self._("Grid"))
        self._grid_button.connect("toggled", self._on_grid_toggled)
        top_right.append(self._grid_button)

        self._timer_button = Gtk.Button()
        self._timer_button.add_css_class("camera-iconbtn")
        self._timer_button.set_tooltip_text(self._("Self-timer"))
        self._timer_button.connect("clicked", lambda _b: self._cycle_timer())
        self._refresh_timer_button()
        top_right.append(self._timer_button)

        # Flash (photo) / Torch (video). Single toggle button — semantics
        # change with capture mode. Hardware is Halium-only; the button
        # hides on non-droidcamsrc devices via _start_pipeline.
        # _capture_mode needs to exist before _update_flash_tooltip
        # reads it; the later assignment near _quality_button is just a
        # confirmation, this is the real initialiser.
        self._capture_mode: str = "photo"
        self._flash_enabled: bool = bool(
            getattr(settings, "camera_flash_enabled", False)
        ) if settings is not None else False
        self._flash_button = Gtk.ToggleButton()
        # Icon swaps between flash-on and flash-off per toggle state via
        # _update_flash_icon. The icons ship under
        # data/icons/hicolor/symbolic/apps/ — added there at camera
        # window load.
        self._flash_icon = _RotatableIcon()
        self._flash_icon.set_pixel_size(_ICON_PIXEL_SIZE)
        self._register_rotatable(self._flash_icon)
        self._flash_button.set_child(self._flash_icon)
        self._flash_button.add_css_class("camera-iconbtn")
        self._flash_button.add_css_class("camera-flash-btn")
        self._flash_button.set_active(self._flash_enabled)
        self._update_flash_icon()
        self._flash_button.connect("toggled", self._on_flash_toggled)
        self._update_flash_tooltip()
        self._torch_warning_shown = False
        top_right.append(self._flash_button)

        self._res_button = Gtk.MenuButton()
        self._res_button.add_css_class("camera-resbtn")
        self._res_button.set_tooltip_text(self._("Resolution"))
        self._res_button.set_label("—")
        self._res_button.set_visible(False)
        self._res_popover: Gtk.Popover | None = None
        top_right.append(self._res_button)

        # Manual-controls gear — only shown when v4l2-ctl is installed.
        self._gear_button = Gtk.MenuButton()
        self._gear_button.set_child(_icon("emblem-system-symbolic"))
        self._gear_button.add_css_class("camera-iconbtn")
        self._gear_button.set_tooltip_text(self._("Camera controls"))
        self._gear_button.set_visible(False)
        self._gear_popover: Gtk.Popover | None = None
        self._gear_button.connect("notify::active", self._on_gear_toggled)
        top_right.append(self._gear_button)

        # Geotag opt-in — default OFF; enabling spins up a GeoClue client
        # and embeds GPS into EXIF on subsequent captures. We don't persist
        # this across sessions on purpose; geotagging is intentional state
        # the user re-confirms each time they open the camera.
        # Geotag toggle lives inside the Camera Settings popover as a
        # second-level boolean (Gtk.Switch). The flag below is the
        # user-intent source-of-truth; self._geo is the actual
        # GeoClient handle, which is None when GeoClue is unavailable
        # (silent fail).
        self._geo_enabled: bool = bool(
            getattr(settings, "camera_geo_enabled", False)
        ) if settings is not None else False
        # Auto-attach the GeoClient at startup if the user previously
        # enabled it. Silent if GeoClue isn't on the system.
        if self._geo_enabled:
            self._try_start_geo_silent()

        # Quality picker — popover with photo (jpeg quality) and video
        # (bitrate) presets. Photo quality updates live on the running
        # jpegenc element; video applies once the recording branch is
        # wired up.
        self._quality_button = Gtk.MenuButton()
        self._quality_button.set_child(_icon("applications-graphics-symbolic"))
        self._quality_button.add_css_class("camera-iconbtn")
        self._quality_button.set_tooltip_text(self._("Quality"))
        self._photo_quality_buttons: list[tuple[Gtk.Button, int]] = []
        self._video_quality_buttons: list[tuple[Gtk.Button, int]] = []
        self._image_size_buttons: list[
            tuple[Gtk.Button, tuple[int, int] | None]
        ] = []
        # _capture_mode initialised earlier (near _flash_button) so
        # _update_flash_tooltip can read it; the Quality popover build
        # below also reads it via _build_quality_popover.
        self._quality_button.set_popover(self._build_quality_popover())
        top_right.append(self._quality_button)

        # Settings popover — quick-access toggles that aren't really
        # "quality" or "camera-control". Currently: handedness
        # (right / left / neutral). Built fresh on every orientation
        # change so the layout transposes like the quality popover.
        self._settings_button = Gtk.MenuButton()
        self._settings_button.set_child(_icon("preferences-system-symbolic"))
        self._settings_button.add_css_class("camera-iconbtn")
        self._settings_button.set_tooltip_text(self._("Settings"))
        self._handedness_buttons: list[tuple[Gtk.Button, str]] = []
        self._settings_button.set_popover(self._build_settings_popover())
        top_right.append(self._settings_button)

        # Camera-switch lives in the same options row as the other
        # icons — only present when more than one capture device exists.
        self._rotate_button: Gtk.Button | None = None
        if len(self._devices) > 1:
            self._rotate_button = Gtk.Button()
            self._rotate_button.set_child(_icon("camera-switch-symbolic"))
            self._rotate_button.add_css_class("camera-iconbtn")
            self._rotate_button.set_tooltip_text(self._("Switch camera"))
            self._rotate_button.connect("clicked", lambda _b: self._switch_camera())
            top_right.append(self._rotate_button)

        # Single capture button. Positioned on the handedness side and
        # repositioned by _on_orientation_tick: lower-third in portrait,
        # vertically centred in landscape.
        primary_align = (
            Gtk.Align.START if self._handedness == "left" else Gtk.Align.END
        )
        # Box (not Button) so our own GestureClick has clean access to
        # press/release without competing with Gtk.Button's internal
        # click handling. The .shutter-button CSS class still gives it
        # the white ring + icon styling.
        self._shutter = Gtk.Box()
        self._shutter.add_css_class("shutter-button")
        self._shutter.set_halign(primary_align)
        self._shutter.set_size_request(_SHUTTER_SIZE, _SHUTTER_SIZE)
        self._shutter_icon = _RotatableIcon()
        self._shutter_icon.set_from_icon_name("camera-photo-symbolic")
        self._shutter_icon.set_halign(Gtk.Align.CENTER)
        self._shutter_icon.set_valign(Gtk.Align.CENTER)
        self._shutter_icon.set_hexpand(True)
        self._shutter_icon.set_vexpand(True)
        self._shutter.append(self._shutter_icon)
        self._register_rotatable(self._shutter_icon)
        self._recording: bool = False
        if self._handedness == "left":
            self._shutter.set_margin_start(24)
        else:
            self._shutter.set_margin_end(24)
        self._shutter.set_tooltip_text(self._("Capture"))
        # Click + horizontal-swipe via a single GestureClick that tracks
        # press/release positions. A tap (small dx) fires the shutter
        # action; a horizontal drag past the swipe threshold flips
        # photo ↔ video mode.
        self._shutter_press_x: float | None = None
        click = Gtk.GestureClick()
        click.set_button(1)
        click.connect("pressed", self._on_shutter_pressed)
        click.connect("released", self._on_shutter_released)
        self._shutter.add_controller(click)
        overlay.add_overlay(self._shutter)
        # Initial valign — overwritten as soon as the sensor (or, on
        # desktops without an accelerometer, the tick fallback) reports a
        # real orientation.
        self._shutter.set_valign(Gtk.Align.CENTER)
        # Prefer the device accelerometer over window dimensions. On
        # phones with Phosh the surface size doesn't change on screen
        # rotation — the compositor rotates the buffer instead — so
        # polling get_width/get_height never sees the transition. The
        # sensor signals it cleanly. If the sensor isn't available the
        # tick callback fills in.
        # Pre-apply the portrait-normal layout BEFORE the window is
        # shown, so the shutter/options-bar don't snap into place on
        # the first sensor callback (which fires asynchronously a few
        # hundred ms after window-show).
        self._apply_layout_for(ORIENT_NORMAL)

        self._orientation: OrientationClient | None = OrientationClient()
        # Frame-clock tick id for the no-sensor fallback, so it can be paused
        # while the window is hidden and torn down on close instead of running
        # ~60 Hz for the window's whole life (CPU/battery on a phone).
        self._orient_tick_id: int | None = None
        if not self._orientation.start(self._on_orientation_changed):
            self._orientation = None
            self._orient_tick_id = self.add_tick_callback(self._on_orientation_tick)

        # Toast for status / errors.
        self._toast = Gtk.Label(label="")
        self._toast.add_css_class("camera-toast")
        self._toast.set_halign(Gtk.Align.CENTER)
        self._toast.set_valign(Gtk.Align.END)
        self._toast.set_margin_bottom(28)
        self._toast.set_visible(False)
        overlay.add_overlay(self._toast)

        # Viewfinder gestures attach to the PICTURE (not the window).
        # On Phosh, window-level gestures coordinate touch sequences
        # before they reach overlay children, so a press on an icon
        # button could get claimed by GestureZoom/GestureDrag and the
        # button's "clicked" never fires. Attaching to the picture means
        # these gestures only see events whose target is in the picture
        # subtree — i.e. taps and pinches on the actual image, not the
        # icons that sit above it.

        # Pinch-to-zoom on the preview.
        zoom_gesture = Gtk.GestureZoom()
        zoom_gesture.connect("begin", self._on_zoom_begin)
        zoom_gesture.connect("scale-changed", self._on_zoom_changed)
        self._picture.add_controller(zoom_gesture)

        # Tap-to-focus — attached to the picture in TARGET phase so it
        # only fires when the picture itself is the actual click target.
        # Default BUBBLE would also fire for clicks consumed by overlay
        # buttons (button is the target, gesture bubbles up through the
        # picture's ancestor chain), making the icons feel non-responsive
        # because the focus pulse paints on top of where the user just
        # pressed.
        click = Gtk.GestureClick()
        click.set_button(1)
        click.set_propagation_phase(Gtk.PropagationPhase.TARGET)
        click.connect("released", self._on_tap_to_focus)
        self._picture.add_controller(click)

        # ESC / Space / Return shortcuts — keys are global; stays on window.
        keys = Gtk.EventControllerKey()
        keys.connect("key-pressed", self._on_key)
        self.add_controller(keys)

        # Scroll-to-zoom for desktops without touch — only meaningful
        # when the pointer is over the picture, so it also moves there.
        scroll = Gtk.EventControllerScroll.new(Gtk.EventControllerScrollFlags.VERTICAL)
        scroll.connect("scroll", self._on_scroll)
        self._picture.add_controller(scroll)

        self.connect("close-request", self._on_close)
        # Trigger the swipe-hint pulse once the window is actually
        # mapped (visible on screen). Doing this before "map" would
        # animate against an off-screen widget.
        self.connect("map", lambda _w: self._start_swipe_hint())
        # Energy gating: when the camera window isn't visible (user
        # switched apps, screen blanked, etc.), pause the GStreamer
        # pipeline and stop the orientation + GeoClue subscriptions.
        # Each is significant battery cost on a phone — 30 Hz video
        # buffer pool churn especially. Resume on map.
        self.connect("map", self._on_window_map)
        self.connect("unmap", self._on_window_unmap)

        if not self._devices:
            self._shutter.set_sensitive(False)
            self._show_toast(self._("No camera detected"))
        else:
            GLib.idle_add(self._start_pipeline)

    # ------------------------------------------------------------------
    # Pipeline lifecycle
    # ------------------------------------------------------------------

    def _current_device(self) -> dict[str, Any] | None:
        if not self._devices:
            return None
        return self._devices[self._device_index % len(self._devices)]

    def _build_downstream_description(self, device: dict[str, Any]) -> str:
        """Build everything from the first videoconvert onwards. The source
        (and optional capsfilter / jpegdec) are added programmatically in
        _start_pipeline so we can use Gst.Device.create_element(), which
        picks pipewiresrc vs v4l2src per the device's provider."""
        gst = self._Gst
        has_gtk_sink = gst.ElementFactory.find("gtk4paintablesink") is not None
        has_jpeg = gst.ElementFactory.find("jpegenc") is not None
        has_appsink = gst.ElementFactory.find("appsink") is not None

        on_halium = _is_halium_device(device)
        preview_queue = "queue leaky=downstream max-size-buffers=2"
        # sync=false on the preview sink: with sync=true (the default), the
        # sink compares buffer timestamps to the pipeline clock and drops
        # anything it considers "late", emitting a "buffers are being
        # dropped / computer too slow" warning. On phones that's a noisy,
        # CPU-wasting loop. There's no audio to sync to here — we want the
        # newest frame, not "the frame the clock says is due now".
        if has_gtk_sink:
            preview_branch = (
                f"t. ! {preview_queue} ! videoconvert "
                "   ! gtk4paintablesink name=preview sync=false"
            )
        elif has_appsink:
            preview_branch = (
                f"t. ! {preview_queue} "
                "   ! videoconvert "
                "   ! appsink name=preview_sink emit-signals=true "
                "             caps=video/x-raw,format=RGBA "
                "             max-buffers=2 drop=true sync=false"
            )
        else:
            preview_branch = (
                f"t. ! {preview_queue} ! fakesink sync=false"
            )
        # The snap branch is gated by a valve so jpegenc only runs when the
        # user actually presses the shutter. Running jpegenc on every frame
        # at 30 fps on a Halium phone causes memory pile-up and OOM crash.
        # On capture: open valve, wait for new-sample signal, close valve.
        #
        # `async=false` on the snap appsink is critical: by default, an
        # async sink blocks the pipeline's READY→PAUSED→PLAYING transition
        # until it gets a preroll buffer. With the valve closed (drop=true)
        # at startup, no buffer ever reaches the snap appsink, so without
        # async=false the whole pipeline stays stuck at "pending PLAYING".
        # The preview sink prerolls and drives playback by itself.
        #
        # On Halium the valve sits BEFORE the queue — with valve drop=true
        # (the default state), no buffers flow, and the queue stays empty.
        # If the queue were upstream of the valve it would always hold the
        # last 2 source-pool buffers even while idle, just adding pressure
        # on droidcamsrc's pool.
        if has_jpeg and has_appsink:
            # Name the jpegenc element so _set_jpeg_quality can live-
            # update its quality property without rebuilding the pipeline.
            q = max(0, min(100, self._jpeg_quality))
            if on_halium:
                snapshot_branch = (
                    "t. ! valve name=shutter drop=true "
                    "   ! queue leaky=downstream max-size-buffers=2 "
                    f"   ! videoconvert ! jpegenc name=snap_jpeg quality={q} "
                    "   ! appsink name=snap emit-signals=true "
                    "             max-buffers=1 drop=true sync=false async=false"
                )
            else:
                snapshot_branch = (
                    "t. ! queue leaky=downstream max-size-buffers=2 "
                    "   ! valve name=shutter drop=true "
                    f"   ! videoconvert ! jpegenc name=snap_jpeg quality={q} "
                    "   ! appsink name=snap emit-signals=true "
                    "             max-buffers=1 drop=true sync=false async=false"
                )
        else:
            snapshot_branch = ""

        parts = ["videoconvert ! tee name=t", preview_branch]
        if snapshot_branch:
            parts.append(snapshot_branch)
        return " ".join(parts)

    def _selected_format_kind(self, device: dict[str, Any]) -> str:
        """For the user-picked resolution, was it advertised as raw or jpeg?"""
        if self._selected_resolution is None:
            return "raw"
        sel_w, sel_h = self._selected_resolution
        for w, h, k in _modes_from_caps(device.get("caps")):
            if w == sel_w and h == sel_h:
                return k
        return "raw"

    def _make_source_element(self, device: dict[str, Any]) -> Any:
        """Pick a Gst source element for `device`, falling back through:
          (a) droidcamsrc for Halium/Hybris phones tagged in the device
              dict (`source_factory == "droidcamsrc"`).
          (b) Gst.Device.create_element() — picks pipewiresrc for
              PipeWire-managed cameras, v4l2src for raw v4l2 nodes.
              Critical when PipeWire holds an exclusive lock on the
              /dev/videoN node (direct v4l2src would fail with ENOTTY).
          (c) Manual v4l2src device=… — for the /dev backup-scan path
              or when create_element returns nothing.
          (d) autovideosrc as a last resort.

        Each path lives in its own helper so failures are scoped and
        the dispatcher reads as a straight fallback ladder."""
        if _is_halium_device(device):
            src = self._make_droidcam_source(device)
            if src is not None:
                return src
        src = self._make_gst_device_source(device)
        if src is not None:
            return src
        src = self._make_v4l2_source(device)
        if src is not None:
            return src
        return self._make_autovideo_source()

    def _apply_exposure_ceiling(self, src: Any, log_prefix: str) -> None:
        """Cap the HAL's automatic exposure so a hand-held shot in a dim
        room comes back sharp rather than smeared. See
        _MAX_EXPOSURE_TIME_US for why this is not left to the HAL."""
        try:
            src.set_property("max-exposure-time", _MAX_EXPOSURE_TIME_US)
            _dlog(
                f"[muga.camera] {log_prefix}: max-exposure-time set to "
                f"{_MAX_EXPOSURE_TIME_US} us"
            )
        except Exception as exc:
            # Not every droidcamsrc build carries the Photography
            # properties. Nothing breaks without it — the photo is just
            # exposed the way it was before.
            _dlog(
                f"[muga.camera] {log_prefix}: max-exposure-time "
                f"unavailable ({exc})"
            )

    def _make_droidcam_source(self, device: dict[str, Any]) -> Any:
        gst = self._Gst
        src = gst.ElementFactory.make("droidcamsrc", "src")
        if src is None:
            return None
        try:
            src.set_property("camera-device", device.get("droidcam_id", 0))
        except Exception:
            LOGGER.debug("droidcamsrc camera-device set failed", exc_info=True)
        self._apply_exposure_ceiling(src, "preview")
        # mode=2 (video) keeps the viewfinder rolling continuously
        # without the per-frame Photography reconfiguration that
        # mode=1 (image) does — on the user's FuriOS device that
        # extra reconfigure causes the visible stream of
        # "setting focus-mode 6 / flash-mode 0 not supported"
        # warnings, and after the first frame the preview stops
        # updating. We don't need imgsrc anyway because the snap
        # appsink branch encodes JPEGs from the viewfinder feed.
        try:
            src.set_property("mode", 2)  # 2 = video
        except Exception:
            LOGGER.debug("camera cleanup/op failed", exc_info=True)
        return src

    def _make_gst_device_source(self, device: dict[str, Any]) -> Any:
        gst_device = device.get("gst_device")
        if gst_device is None:
            return None
        try:
            return gst_device.create_element("src")
        except Exception:
            LOGGER.debug("Gst.Device.create_element failed", exc_info=True)
            return None

    def _make_v4l2_source(self, device: dict[str, Any]) -> Any:
        gst = self._Gst
        path = device.get("path") or ""
        if not path or gst.ElementFactory.find("v4l2src") is None:
            return None
        src = gst.ElementFactory.make("v4l2src", "src")
        if src is not None:
            src.set_property("device", path)
        return src

    def _make_autovideo_source(self) -> Any:
        gst = self._Gst
        if gst.ElementFactory.find("autovideosrc") is None:
            return None
        return gst.ElementFactory.make("autovideosrc", "src")

    def _source_output_pad(self, source: Any) -> Any:
        """Get the right output pad. droidcamsrc uses request pads named
        vfsrc / imgsrc / vidsrc; everything else has a static src pad."""
        # Try named viewfinder first (droidcamsrc convention).
        pad = source.get_static_pad("vfsrc")
        if pad is not None:
            return pad
        templates = []
        try:
            templates = [
                t.name_template for t in source.get_pad_template_list() or []
            ]
        except Exception:
            LOGGER.debug("camera cleanup/op failed", exc_info=True)
        if "vfsrc" in templates:
            try:
                pad = source.request_pad_simple("vfsrc")
                if pad is not None:
                    return pad
            except Exception:
                LOGGER.debug("request_pad_simple(vfsrc) failed", exc_info=True)
        return source.get_static_pad("src")

    def _start_pipeline(self) -> bool:
        if self._closing:
            return False
        device = self._current_device()
        if device is None:
            return False
        gst = self._Gst
        self._stop_pipeline()

        # v4l2 controls are probed lazily on gear-popover open; doing it
        # before the source opens the device corrupts descriptor state
        # on some UVC kernels (ENUM_FMT -> ENOTTY).
        self._mark_controls_dirty_for_device(device)

        source = self._make_source_element(device)
        if source is None:
            self._fail(self._("No camera source element available"))
            return False

        # Optional capsfilter pinning the user-picked resolution. Format
        # (raw vs jpeg) is also pinned because for MJPG we have to insert
        # jpegdec, and the two need to agree.
        #
        # On Halium without a user pick, cap the source to a 720p/24fps
        # ceiling. droidcamsrc otherwise negotiates the HAL's max (often
        # 1080p@30) and the resulting GPU/memory bandwidth — videoconvert,
        # tee fan-out, gtk4paintablesink GL upload — competes with phosh
        # for the same GPU and the compositor crashes under sustained
        # load. 720p@24 is well below most HAL modes so droidcamsrc still
        # has a valid mode to pick.
        capsfilter = None
        jpegdec = None
        if self._selected_resolution is not None:
            sel_w, sel_h = self._selected_resolution
            kind = self._selected_format_kind(device)
            capsfilter = gst.ElementFactory.make("capsfilter", "resfilter")
            if kind == "jpeg":
                caps_str = f"image/jpeg,width={sel_w},height={sel_h}"
                if gst.ElementFactory.find("jpegdec") is not None:
                    jpegdec = gst.ElementFactory.make("jpegdec", "jpegdec")
            else:
                caps_str = f"video/x-raw,width={sel_w},height={sel_h}"
            capsfilter.set_property("caps", gst.Caps.from_string(caps_str))
        elif _is_halium_device(device):
            # Width/height only — no framerate constraint. Many Halium
            # HALs only advertise discrete framerates (commonly just 30/1)
            # and a [1, 24] range gives them no valid value, which
            # silently stalls negotiation at READY->PAUSED.
            capsfilter = gst.ElementFactory.make("capsfilter", "halium_default_cap")
            caps_str = (
                "video/x-raw,"
                "width=(int)[1,1280],"
                "height=(int)[1,720]"
            )
            capsfilter.set_property("caps", gst.Caps.from_string(caps_str))

        bin_desc = self._build_downstream_description(device)
        LOGGER.debug(
            "Camera pipeline: src=%s caps=%s downstream=%s",
            source.get_factory().get_name() if source.get_factory() else "?",
            (capsfilter.get_property("caps").to_string()
                if capsfilter is not None else "<auto>"),
            bin_desc,
        )
        try:
            downstream = gst.parse_bin_from_description(bin_desc, True)
        except Exception as exc:
            self._fail(f"Pipeline error: {exc}")
            return False

        pipeline = gst.Pipeline.new("muga-camera")
        pipeline.add(source)
        if capsfilter is not None:
            pipeline.add(capsfilter)
        if jpegdec is not None:
            pipeline.add(jpegdec)
        pipeline.add(downstream)

        # Link the chain. For droidcamsrc the first link has to go through
        # the named viewfinder request-pad (vfsrc); for everything else
        # the source's static src pad is fine and Element.link() handles
        # it transparently.
        src_pad = self._source_output_pad(source)
        if src_pad is None:
            self._fail(self._("Source element has no usable output pad"))
            return False
        chain_tail = [downstream]
        if jpegdec is not None:
            chain_tail.insert(0, jpegdec)
        if capsfilter is not None:
            chain_tail.insert(0, capsfilter)
        # First link: source-pad → first-tail's sink pad.
        first_tail = chain_tail[0]
        first_sink = first_tail.get_static_pad("sink")
        if first_sink is None:
            self._fail(self._("Downstream element has no sink pad"))
            return False
        if src_pad.link(first_sink) != gst.PadLinkReturn.OK:
            fa = source.get_factory().get_name() if source.get_factory() else "?"
            fb = first_tail.get_factory().get_name() if first_tail.get_factory() else "?"
            self._fail(f"Could not link {fa} → {fb}")
            return False
        # Remaining links go via Element.link() since they're all static.
        for a, b in zip(chain_tail, chain_tail[1:]):
            if not a.link(b):
                fa = a.get_factory().get_name() if a.get_factory() else "?"
                fb = b.get_factory().get_name() if b.get_factory() else "?"
                self._fail(f"Could not link {fa} → {fb}")
                return False

        self._pipeline = pipeline
        self._appsink = pipeline.get_by_name("snap")
        self._valve = pipeline.get_by_name("shutter")
        self._capsfilter = capsfilter
        self._imgsink = None
        self._preview_frame_count = 0
        self._source_frame_count = 0
        self._sink_frame_count = 0
        self._zoom = 1.0
        self._picture.set_zoom(1.0)

        # Note: we explicitly do NOT hook the in-pipeline imgsrc branch
        # on this preview pipeline. The main pipeline runs droidcamsrc
        # in mode=2 (video) to avoid mode=1's per-frame Photography
        # reconfigure stall — but gst-droid's `start-capture` action
        # signal is mode-dependent: in mode=2 it starts video recording
        # ("cannot record video in raw mode"), only in mode=1 does it
        # take a picture. Halium captures therefore go through the
        # transient mode=1 pipeline in _capture_via_image_pipeline.
        if _is_halium_device(device):
            try:
                templates = [
                    t.name_template
                    for t in (source.get_pad_template_list() or [])
                ]
            except Exception:
                templates = []
            _dlog(f"[muga.camera] droidcamsrc pad templates: {templates}")

        # Diagnostic buffer probes. Tells us — without enabling GST_DEBUG —
        # whether droidcamsrc is producing a continuous stream and whether
        # those buffers reach the sink. Crucial for "one frame then freeze"
        # debugging: if source >> sink, the stall is downstream; if both
        # stop at 1, the source itself stops producing.
        if src_pad is not None:
            self._source_probe_pad = src_pad
            self._source_probe_id = src_pad.add_probe(
                gst.PadProbeType.BUFFER, self._on_source_buffer,
            )

        self._bus = pipeline.get_bus()
        if self._bus is not None:
            self._bus.add_signal_watch()
            self._bus.connect("message", self._on_bus_message)

        sink = pipeline.get_by_name("preview")
        if sink is not None:
            try:
                paintable = sink.get_property("paintable")
                if paintable is not None:
                    self._picture.set_paintable(paintable)
                    # The paintable's intrinsic size becomes known when the
                    # first frame arrives and changes when the source
                    # renegotiates caps; the chrome needs to redraw at
                    # those points so the brackets snap onto the new image
                    # rect instead of staying around the previous one.
                    # Track the (paintable, signal-id) pair so the next
                    # _stop_pipeline can disconnect — otherwise the
                    # closure-bound `self` keeps the window alive as long
                    # as the paintable does, and a video-mode swap leaks
                    # the previous paintable's handler.
                    try:
                        self._preview_paintable = paintable
                        self._preview_paintable_signal_id = paintable.connect(
                            "invalidate-size",
                            lambda _p: self._chrome.queue_draw(),
                        )
                    except Exception:
                        LOGGER.debug("invalidate-size hookup failed", exc_info=True)
            except Exception:
                LOGGER.debug("Could not bind preview paintable", exc_info=True)
        else:
            preview_app = pipeline.get_by_name("preview_sink")
            if preview_app is not None:
                self._preview_appsink = preview_app
                self._preview_signal_id = preview_app.connect(
                    "new-sample", self._on_preview_sample
                )

        # Probe the preview sink's input so we can compare source-side vs
        # sink-side buffer counts in the logs.
        preview_sink_element = sink or pipeline.get_by_name("preview_sink")
        if preview_sink_element is not None:
            sink_pad = preview_sink_element.get_static_pad("sink")
            if sink_pad is not None:
                self._sink_probe_pad = sink_pad
                self._sink_probe_id = sink_pad.add_probe(
                    gst.PadProbeType.BUFFER, self._on_sink_buffer,
                )

        self._picture.set_mirrored(device.get("location") == "front")

        result = pipeline.set_state(gst.State.PLAYING)
        if result == gst.StateChangeReturn.FAILURE:
            self._fail(self._("Could not start camera"))
            return False

        preview_path = (
            "gtk4paintablesink" if pipeline.get_by_name("preview") is not None
            else "appsink" if pipeline.get_by_name("preview_sink") is not None
            else "fakesink"
        )
        src_factory = source.get_factory().get_name() if source.get_factory() else "?"
        result_nick = {
            gst.StateChangeReturn.SUCCESS: "SUCCESS",
            gst.StateChangeReturn.ASYNC: "ASYNC",
            gst.StateChangeReturn.NO_PREROLL: "NO_PREROLL",
            gst.StateChangeReturn.FAILURE: "FAILURE",
        }.get(result, str(result))
        _dlog(f"[muga.camera] pipeline PLAYING source={src_factory} "
            f"preview={preview_path} set_state={result_nick}")

        self._shutter.set_sensitive(self._appsink is not None)
        if self._appsink is None:
            self._show_toast(self._("Capture unavailable"))
        self._populate_resolutions(device)
        # Flash / torch button: only relevant on Halium / droidcamsrc.
        # Hide on plain v4l2 devices so the user doesn't see a control
        # that silently does nothing. Apply the current toggle to the
        # new source so it's primed for the first capture.
        self._flash_button.set_visible(_is_halium_device(device))
        self._apply_flash_to_pipeline()
        return False

    def _stop_pipeline(self) -> None:
        # Tear down any in-flight capture state before disposing the pipeline.
        self._close_valve_and_disconnect()
        self._valve = None
        # Clearing the busy flag here is the only place that catches
        # the "user hit camera-switch (or something else that triggers
        # _stop_pipeline) mid-capture" path — otherwise _busy_capture
        # stays True forever and the shutter is locked.
        self._busy_capture = False
        if self._preview_appsink is not None and self._preview_signal_id is not None:
            try:
                self._preview_appsink.disconnect(self._preview_signal_id)
            except Exception:
                LOGGER.debug("camera cleanup/op failed", exc_info=True)
        self._preview_signal_id = None
        self._preview_appsink = None
        if (
            self._preview_paintable is not None
            and self._preview_paintable_signal_id is not None
        ):
            try:
                self._preview_paintable.disconnect(
                    self._preview_paintable_signal_id
                )
            except Exception:
                LOGGER.debug("camera cleanup/op failed", exc_info=True)
        self._preview_paintable_signal_id = None
        self._preview_paintable = None
        if self._source_probe_pad is not None and self._source_probe_id is not None:
            try:
                self._source_probe_pad.remove_probe(self._source_probe_id)
            except Exception:
                LOGGER.debug("camera cleanup/op failed", exc_info=True)
        self._source_probe_pad = None
        self._source_probe_id = None
        if self._sink_probe_pad is not None and self._sink_probe_id is not None:
            try:
                self._sink_probe_pad.remove_probe(self._sink_probe_id)
            except Exception:
                LOGGER.debug("camera cleanup/op failed", exc_info=True)
        self._sink_probe_pad = None
        self._sink_probe_id = None
        if self._bus is not None:
            try:
                self._bus.remove_signal_watch()
            except Exception:
                LOGGER.debug("camera cleanup/op failed", exc_info=True)
            self._bus = None
        if self._pipeline is not None:
            try:
                self._pipeline.set_state(self._Gst.State.NULL)
                # Wait for the state-change to complete; the v4l2 device
                # is only released once the transition has actually
                # finished, and a subsequent start would otherwise race
                # against the same descriptor.
                self._pipeline.get_state(self._Gst.SECOND // 2)  # 500ms cap: HAL release is normally ms; don't freeze the UI for 2s
            except Exception:
                LOGGER.debug("camera cleanup/op failed", exc_info=True)
            self._pipeline = None
        self._appsink = None
        self._imgsink = None
        self._capture_signal_sink = None
        self._capsfilter = None

    def _on_source_buffer(self, _pad: Any, _info: Any) -> Any:
        # First-frames diagnostic so logs show whether the source is
        # actually producing. Silent after the first few; the upstream
        # preview path is the source of truth for "is it running?".
        gst = self._Gst
        self._source_frame_count += 1
        if self._source_frame_count <= 3:
            _dlog(f"[muga.camera] source buffer #{self._source_frame_count}")
        if self._source_frame_count >= 3:
            # Diagnostic window done — detach the probe instead of paying a
            # C→Python hop (plus GIL) on every single frame for the rest of
            # the pipeline's life. Clear the id so _stop_pipeline doesn't try
            # to remove an already-removed probe.
            self._source_probe_id = None
            return gst.PadProbeReturn.REMOVE
        return gst.PadProbeReturn.OK

    def _on_sink_buffer(self, _pad: Any, _info: Any) -> Any:
        # Same idea as the source probe, on the preview sink's input.
        gst = self._Gst
        self._sink_frame_count += 1
        if self._sink_frame_count <= 3:
            _dlog(f"[muga.camera] sink buffer #{self._sink_frame_count} "
                f"(source so far: {self._source_frame_count})")
        if self._sink_frame_count >= 3:
            self._sink_probe_id = None
            return gst.PadProbeReturn.REMOVE
        return gst.PadProbeReturn.OK

    def _on_preview_sample(self, sink: Any) -> Any:
        """Fallback preview path — invoked on the streaming thread when
        gtk4paintablesink isn't installed. Pulls one RGBA buffer, wraps
        it in a Gdk.MemoryTexture, then hands the texture to the picture
        widget from the main loop.

        Memory copy budget: one bytes(...) per frame (~1.2 MB at 640x480
        RGBA, ~36 MB/s at 30 fps). Negligible on any modern desktop and
        not worth the complexity of zero-copy buffer-pool tricks.
        """
        gst = self._Gst
        if self._closing:
            return gst.FlowReturn.OK
        try:
            sample = sink.emit("pull-sample")
        except Exception:
            return gst.FlowReturn.OK
        if sample is None:
            return gst.FlowReturn.OK
        buf = sample.get_buffer()
        caps = sample.get_caps()
        if buf is None or caps is None or caps.get_size() == 0:
            return gst.FlowReturn.OK
        s = caps.get_structure(0)
        ok_w, w = s.get_int("width")
        ok_h, h = s.get_int("height")
        if not (ok_w and ok_h) or w <= 0 or h <= 0:
            return gst.FlowReturn.OK
        # First-frame diagnostic — print to stderr so users on phones can
        # confirm frames are reaching the Python side at all (LOGGER.info
        # wouldn't show without console-handler configuration).
        if self._preview_frame_count == 0:
            _dlog(f"[muga.camera] first preview frame {w}x{h} "
                f"format={s.get_string('format') or '?'}")
        self._preview_frame_count += 1
        ok, mapinfo = buf.map(gst.MapFlags.READ)
        if not ok:
            return gst.FlowReturn.OK
        try:
            data = GLib.Bytes.new(bytes(mapinfo.data))
        finally:
            buf.unmap(mapinfo)
        try:
            texture = Gdk.MemoryTexture.new(
                w, h, Gdk.MemoryFormat.R8G8B8A8, data, w * 4,
            )
        except Exception:
            LOGGER.debug("MemoryTexture.new failed", exc_info=True)
            return gst.FlowReturn.OK
        # set_paintable must run on the main loop.
        GLib.idle_add(self._picture.set_paintable, texture)
        return gst.FlowReturn.OK

    def _on_bus_message(self, _bus: Any, message: Any) -> None:
        gst = self._Gst
        t = message.type
        if t == gst.MessageType.ERROR:
            err, dbg = message.parse_error()
            err_msg = err.message if err else "?"
            dbg_text = (dbg or "").strip()
            LOGGER.error(
                "GStreamer pipeline error: %s (debug: %s)",
                err_msg, dbg_text or "<none>",
            )

            # Best-effort interpretation of common v4l2 failure modes so
            # the toast tells the user something they can act on.
            hint = self._interpret_v4l2_error(err_msg, dbg_text)
            self._fail(hint if hint else f"Camera error: {err_msg}")
        elif t == gst.MessageType.WARNING:
            err, dbg = message.parse_warning()
            _dlog(f"[muga.camera] bus WARNING from {message.src.get_name() if message.src else '?'}: "
                f"{err.message if err else '?'} | {(dbg or '').strip()}")
        elif t == gst.MessageType.EOS:
            _dlog(f"[muga.camera] bus EOS from {message.src.get_name() if message.src else '?'}")
        elif t == gst.MessageType.STATE_CHANGED:
            if message.src is self._pipeline:
                old, new, pending = message.parse_state_changed()
                if new == gst.State.PLAYING or pending != gst.State.VOID_PENDING:
                    _dlog(f"[muga.camera] pipeline state {old.value_nick} -> "
                        f"{new.value_nick} (pending {pending.value_nick})")

    def _interpret_v4l2_error(self, message: str, debug: str) -> str | None:
        combined = (message + " " + debug).lower()
        device = self._current_device()
        path = device.get("path") if device else ""
        suffix = f" ({path})" if path else ""
        if "inappropriate ioctl" in combined or "enotty" in combined:
            return self._(
                "Camera node%s isn't a v4l2 capture device. Try the "
                "switch-camera button or open a different node."
            ) % suffix
        if "busy" in combined or "ebusy" in combined or "resource busy" in combined:
            return self._(
                "Camera%s is in use by another app — close it and retry."
            ) % suffix
        if "permission" in combined or "eacces" in combined:
            return self._(
                "No permission to open %s. Add yourself to the 'video' "
                "group: sudo usermod -a -G video $USER"
            ) % (path or self._("camera"))
        if "not-negotiated" in combined or "no common" in combined:
            return self._(
                "Camera and preview pipeline couldn't agree on a format. "
                "Pick a lower resolution from the menu."
            )
        return None

    def _fail(self, message: str) -> None:
        LOGGER.warning("Camera pipeline failed: %s", message)
        self._stop_pipeline()
        self._show_toast(message)
        self._shutter.set_sensitive(False)

    # ------------------------------------------------------------------
    # Resolution picker
    # ------------------------------------------------------------------

    def _populate_resolutions(self, device: dict[str, Any]) -> None:
        # On Halium / droidcamsrc, the image-size presets live inside
        # the Quality popover ("Photo size" section), so we hide the
        # standalone resolution chip here.
        if _is_halium_device(device):
            self._res_button.set_visible(False)
            return
        # Uses raw-or-jpeg union so devices that only expose MJPG (most
        # UVC cams at high resolutions) still get a working picker.
        resolutions = _resolutions_from_caps(device.get("caps"))
        if len(resolutions) < 2:
            self._res_button.set_visible(False)
            return

        # Limit to a reasonable handful so the popover stays compact.
        if len(resolutions) > 8:
            # Always keep max + min, then a spread in between.
            keep = [resolutions[0], resolutions[-1]]
            step = max(1, (len(resolutions) - 2) // 6)
            keep.extend(resolutions[1:-1:step])
            resolutions = sorted(set(keep), key=lambda wh: -(wh[0] * wh[1]))

        popover = Gtk.Popover()
        popover.set_autohide(True)
        list_box = Gtk.ListBox()
        list_box.set_selection_mode(Gtk.SelectionMode.NONE)
        list_box.add_css_class("boxed-list")
        popover.set_child(list_box)

        current = self._selected_resolution or resolutions[0]
        for w, h in resolutions:
            ratio = self._aspect_label(w, h)
            row_label = Gtk.Label(
                label=f"{w}×{h}  {ratio}",
                xalign=0.0,
            )
            row_label.set_margin_top(8); row_label.set_margin_bottom(8)
            row_label.set_margin_start(12); row_label.set_margin_end(12)
            row = Gtk.ListBoxRow()
            row.set_child(row_label)
            row.set_activatable(True)
            row._muga_res = (w, h)  # type: ignore[attr-defined]
            list_box.append(row)

        def on_activated(_lb: Gtk.ListBox, row: Gtk.ListBoxRow) -> None:
            wh = getattr(row, "_muga_res", None)
            popover.popdown()
            if wh is None or wh == self._selected_resolution:
                return
            self._selected_resolution = wh
            self._res_button.set_label(f"{wh[0]}×{wh[1]}")
            GLib.idle_add(self._start_pipeline)

        list_box.connect("row-activated", on_activated)

        self._res_popover = popover
        self._res_button.set_popover(popover)
        self._res_button.set_label(f"{current[0]}×{current[1]}")
        self._res_button.set_visible(True)

    # ------------------------------------------------------------------
    # V4L2 controls panel
    # ------------------------------------------------------------------

    @staticmethod
    def _aspect_label(w: int, h: int) -> str:
        if w == 0 or h == 0:
            return ""
        # Common-case aspects first.
        from math import gcd
        g = gcd(w, h)
        a, b = w // g, h // g
        # Snap to recognized aspects when close.
        candidates = {(16, 9), (4, 3), (3, 2), (21, 9), (1, 1), (5, 4)}
        for ca, cb in candidates:
            if abs(a / b - ca / cb) < 0.02:
                return f"{ca}:{cb}"
        return f"{a}:{b}" if a < 30 else ""

    # ------------------------------------------------------------------
    # Shutter / self-timer
    # ------------------------------------------------------------------

    def _on_shutter(self) -> None:
        # If a countdown is running, treat shutter-press as cancel.
        if self._countdown_source is not None:
            self._cancel_countdown()
            return
        # Video mode: shutter toggles recording. Self-timer doesn't apply.
        if self._capture_mode == "video":
            if self._recording:
                self._stop_video_recording()
            else:
                self._start_video_recording()
            return
        delay = self._timer_choices[self._timer_idx]
        if delay <= 0:
            self._capture()
        else:
            self._start_countdown(delay)

    def _on_shutter_pressed(
        self, _gesture: Gtk.GestureClick, _n: int, x: float, _y: float,
    ) -> None:
        self._shutter_press_x = x

    def _on_shutter_released(
        self, _gesture: Gtk.GestureClick, _n: int, x: float, _y: float,
    ) -> None:
        if self._shutter_press_x is None:
            return
        dx = x - self._shutter_press_x
        self._shutter_press_x = None
        # |dx| > 40 px treats the gesture as a horizontal swipe that
        # toggles photo ↔ video mode. Anything smaller fires the
        # normal shutter action.
        if abs(dx) > 40 and not self._recording:
            new_mode = "video" if self._capture_mode == "photo" else "photo"
            self._set_capture_mode(new_mode)
            return
        self._on_shutter()

    def _update_shutter_icon(self) -> None:
        if self._recording:
            # Stop-glyph indicator while a recording is in progress.
            self._shutter_icon.set_from_icon_name("media-playback-stop-symbolic")
            self._shutter.add_css_class("recording")
        elif self._capture_mode == "video":
            self._shutter_icon.set_from_icon_name("camera-video-symbolic")
            self._shutter.remove_css_class("recording")
        else:
            self._shutter_icon.set_from_icon_name("camera-photo-symbolic")
            self._shutter.remove_css_class("recording")

    def _on_orientation_changed(self, orientation: str) -> None:
        # Sensor callback. Stores the full 4-state value (used by the
        # EXIF writer to tag captured photos with the right rotation)
        # and reapplies the shutter / options-bar layout.
        self._device_orientation = orientation
        self._apply_layout_for(orientation)

    def _register_rotatable(self, w: Any) -> None:
        """Register a widget for orientation-driven rotation. Prunes
        orphaned (no-parent) entries first — popover rebuilds add fresh
        _RotatableLabels every cycle, and the old ones must drop out as
        new ones go in or the list grows unbounded. Replaces both the
        ad-hoc filter blocks in _refresh_timer_button and the prune
        step at the top of _apply_layout_for."""
        self._rotatable_icons = [
            x for x in self._rotatable_icons if x.get_parent() is not None
        ]
        self._rotatable_icons.append(w)

    def _apply_layout_for(self, orientation: str) -> None:
        # Position the shutter + options bar per the user's spec.
        # The two flipped lays (`bottom-up`, `right-up`) are the
        # 180-deg-rotated mirrors of `normal` / `left-up` respectively,
        # so when those fire the shutter "wanders" to the corner that
        # ends up under the user's preferred-hand thumb after the flip.
        if orientation == self._applied_layout:
            return
        self._applied_layout = orientation
        self._layout_is_landscape = orientation_is_landscape(orientation)

        # Rotate every icon glyph so it stays upright relative to the
        # user's view. Empirically the GSK rotate() direction lands on
        # the opposite sign from what I'd guess, so the 90/270 values
        # are swapped compared to the standard "compensate for device
        # orientation" cookbook.
        icon_rotation = _ICON_ROTATION_DEG.get(orientation, 0)
        # The Quality popover lays out its sections + button rows
        # differently in portrait vs. landscape (transposed orientation
        # + rotated text labels), so rebuild it whenever orientation
        # flips. _build_quality_popover reads self._layout_is_landscape
        # / self._device_orientation directly.
        try:
            self._quality_button.set_popover(self._build_quality_popover())
        except Exception:
            LOGGER.debug("quality popover rebuild failed", exc_info=True)
        try:
            self._settings_button.set_popover(self._build_settings_popover())
        except Exception:
            LOGGER.debug("settings popover rebuild failed", exc_info=True)
        # Drop widgets that have been orphaned. Must run AFTER the
        # popover rebuilds because set_popover() is what orphans the
        # _RotatableLabels from the old popover — pruning before
        # set_popover would leave the just-replaced labels in the list
        # until the next layout cycle.
        self._rotatable_icons = [
            w for w in self._rotatable_icons if w.get_parent() is not None
        ]
        for img in self._rotatable_icons:
            img.set_rotation_deg(icon_rotation)
        # Recording dot follows the orientation too.
        try:
            self._position_record_dot()
        except Exception:
            LOGGER.debug("record-dot reposition failed", exc_info=True)

        neutral = (self._handedness == "neutral")
        right = (self._handedness == "right")

        # Always reset every margin first so we can express each case
        # purely in terms of the margins it needs (avoids stale values
        # from the previous orientation leaking through).
        for w in (self._shutter, self._options_bar):
            w.set_margin_top(0)
            w.set_margin_bottom(0)
            w.set_margin_start(0)
            w.set_margin_end(0)

        h = max(0, self.get_height())
        third = max(48, h // 6)            # lower/upper third offset
        user_vertical = max(120, self.get_width() // 3)

        kw: dict[str, Any] = dict(neutral=neutral, right=right, third=third,
                                  user_vertical=user_vertical)
        is_landscape = orientation_is_landscape(orientation)
        if neutral:
            # Neutral handedness: keep the portrait layout (icons row
            # across the top, shutter centred at the bottom) regardless
            # of device orientation. flip_180 still applies for
            # BOTTOM_UP so an upside-down portrait swaps icons and
            # shutter.
            flip_180 = (orientation == ORIENT_BOTTOM_UP)
            self._layout_portrait(flip_180=flip_180, **kw)
        elif right and is_landscape:
            # Right-handed in landscape: shutter pinned at the USER'S
            # right edge, vertically centred ("rechts mitte" — the
            # natural reach position when holding the phone landscape
            # with the right hand). Icons mirror to user's left side.
            # The user's right edge maps to widget top in LEFT_UP and
            # widget bottom in RIGHT_UP, so the helper takes
            # is_right_up to flip both axes.
            self._layout_landscape_right_center(
                is_right_up=(orientation == ORIENT_RIGHT_UP),
                **kw,
            )
        elif orientation == ORIENT_NORMAL:
            self._layout_portrait(flip_180=False, **kw)
        elif orientation == ORIENT_BOTTOM_UP:
            self._layout_portrait(flip_180=True, **kw)
        elif orientation == ORIENT_LEFT_UP:
            self._layout_landscape(is_right_up=False, **kw)
        elif orientation == ORIENT_RIGHT_UP:
            self._layout_landscape(is_right_up=True, **kw)

        # Last: the swipe hint is stacked against the shutter, so it can
        # only be placed once the shutter has its placement for this
        # orientation.
        try:
            self._position_swipe_hint()
        except Exception:
            LOGGER.debug("swipe-hint reposition failed", exc_info=True)

    # ------------------------------------------------------------------
    # Layout helpers
    #
    # The four orientations come in two mirror-pairs:
    #   - Portrait NORMAL <-> BOTTOM_UP  (180° rotation)
    #   - Landscape LEFT_UP <-> RIGHT_UP (180° rotation)
    # Each pair shares its placement math; only the axis flips differ.
    # The pair-helpers below express their canonical case explicitly
    # and apply a mechanical flip when the mirror flag is set, so a
    # tweak to e.g. landscape-left-up can't drift out of sync with
    # landscape-right-up.
    # ------------------------------------------------------------------

    @staticmethod
    def _flip_align(a: Gtk.Align) -> Gtk.Align:
        if a == Gtk.Align.START:
            return Gtk.Align.END
        if a == Gtk.Align.END:
            return Gtk.Align.START
        return a

    def _apply_placement(
        self,
        widget: Any,
        *,
        halign: Gtk.Align,
        valign: Gtk.Align,
        m_top: int = 0,
        m_bottom: int = 0,
        m_start: int = 0,
        m_end: int = 0,
        flip: bool = False,
    ) -> None:
        """Set halign/valign and the four margins on `widget`. When
        flip=True, mirrors both axes (start<->end on aligns,
        top<->bottom and start<->end on margins). Margins are reset
        upstream in _apply_layout_for, so non-set values stay at 0."""
        if flip:
            halign = self._flip_align(halign)
            valign = self._flip_align(valign)
            m_top, m_bottom = m_bottom, m_top
            m_start, m_end = m_end, m_start
        widget.set_halign(halign)
        widget.set_valign(valign)
        widget.set_margin_top(m_top)
        widget.set_margin_bottom(m_bottom)
        widget.set_margin_start(m_start)
        widget.set_margin_end(m_end)

    def _layout_portrait(
        self,
        *,
        flip_180: bool,
        neutral: bool,
        right: bool,
        third: int,
        user_vertical: int,
    ) -> None:
        # Canonical case (flip_180=False) is ORIENT_NORMAL: phone
        # upright, shutter in the lower third on the handedness side,
        # options bar pinned to the top centre clear of the notch.
        # flip_180=True is ORIENT_BOTTOM_UP — same layout, 180° mirror.
        notch = _OPTIONS_NOTCH_MARGIN
        side = _SHUTTER_SIDE_MARGIN
        end, start, center = Gtk.Align.END, Gtk.Align.START, Gtk.Align.CENTER
        if neutral:
            self._apply_placement(
                self._shutter,
                halign=center, valign=end,
                m_bottom=_SHUTTER_LANDSCAPE_INSET,
                flip=flip_180,
            )
        elif right:
            self._apply_placement(
                self._shutter,
                halign=end, valign=end,
                m_bottom=third, m_end=side,
                flip=flip_180,
            )
        else:
            self._apply_placement(
                self._shutter,
                halign=start, valign=end,
                m_bottom=third, m_start=side,
                flip=flip_180,
            )
        self._options_bar.set_orientation(Gtk.Orientation.HORIZONTAL)
        self._apply_placement(
            self._options_bar,
            halign=center, valign=start,
            m_top=notch,
            flip=flip_180,
        )

    def _layout_landscape_right_center(
        self,
        *,
        is_right_up: bool,
        neutral: bool,
        right: bool,
        third: int,
        user_vertical: int,
    ) -> None:
        # Right-handed in landscape: shutter pinned at the USER'S right
        # edge, vertically centred (in the user's view). Icons mirror
        # to the user's left side so they don't collide with the
        # shutter.
        #
        # The user's right edge maps to a different widget edge per
        # device orientation:
        #   - LEFT_UP  (phone CW 90°): user's right = widget TOP
        #   - RIGHT_UP (phone CCW 90°): user's right = widget BOTTOM
        # We define the canonical layout for LEFT_UP and flip both
        # axes (top<->bottom, start<->end) for RIGHT_UP — same
        # mechanical mirror as `_layout_landscape` proper.
        inset = _SHUTTER_LANDSCAPE_INSET
        bar_inset = _OPTIONS_BAR_SIDE
        end, start, center = Gtk.Align.END, Gtk.Align.START, Gtk.Align.CENTER
        # Shutter at widget top-center (= user's right-center in
        # LEFT_UP). Flips to widget bottom-center for RIGHT_UP.
        self._apply_placement(
            self._shutter,
            halign=center, valign=start, m_top=inset,
            flip=is_right_up,
        )
        # Icons at widget bottom-center (= user's left-center in
        # LEFT_UP). Flips to widget top-center for RIGHT_UP.
        self._options_bar.set_orientation(Gtk.Orientation.HORIZONTAL)
        self._apply_placement(
            self._options_bar,
            halign=center, valign=end, m_bottom=bar_inset,
            flip=is_right_up,
        )

    def _layout_landscape(
        self,
        *,
        is_right_up: bool,
        neutral: bool,
        right: bool,
        third: int,
        user_vertical: int,
    ) -> None:
        # Canonical case (is_right_up=False) is ORIENT_LEFT_UP: phone
        # rotated CW 90°, left side physically up. The compositor
        # keeps widget dims in portrait orientation, so the user's
        # "right" lands on the widget's top edge. The options bar
        # stays HORIZONTAL (icons aligned along widget-x) so after the
        # 90° view tilt it reads as a single vertical column on the
        # user's left/right side. is_right_up=True is ORIENT_RIGHT_UP
        # — pure 180° mirror across both axes.
        inset = _SHUTTER_LANDSCAPE_INSET
        bar_inset = _OPTIONS_BAR_SIDE
        end, start, center = Gtk.Align.END, Gtk.Align.START, Gtk.Align.CENTER
        flip = is_right_up
        self._options_bar.set_orientation(Gtk.Orientation.HORIZONTAL)
        if neutral:
            # Shutter on user's right (widget top), icons on user's
            # left (widget bottom).
            self._apply_placement(
                self._shutter,
                halign=center, valign=start, m_top=inset,
                flip=flip,
            )
            self._apply_placement(
                self._options_bar,
                halign=center, valign=end, m_bottom=bar_inset,
                flip=flip,
            )
        elif right:
            # User's bottom-right = widget top-right.
            self._apply_placement(
                self._shutter,
                halign=end, valign=start,
                m_top=inset, m_end=user_vertical,
                flip=flip,
            )
            self._apply_placement(
                self._options_bar,
                halign=center, valign=end, m_bottom=bar_inset,
                flip=flip,
            )
        else:
            # User's bottom-left = widget bottom-right.
            self._apply_placement(
                self._shutter,
                halign=end, valign=end,
                m_bottom=inset, m_end=user_vertical,
                flip=flip,
            )
            self._apply_placement(
                self._options_bar,
                halign=center, valign=start, m_top=bar_inset,
                flip=flip,
            )

    def _on_orientation_tick(self, _widget: Any, _clock: Any) -> bool:
        # Fallback path when the accelerometer isn't available (desktop
        # builds, kiosks, etc.). Without a sensor we can only infer
        # portrait/landscape from the window size, so we collapse the
        # 4-state space to `normal` / `left-up`. Hysteresis avoids
        # flapping near 1:1 aspect ratios.
        w = self.get_width()
        h = self.get_height()
        if w <= 0 or h <= 0:
            return True  # GLib.SOURCE_CONTINUE
        if self._layout_is_landscape:
            landscape = w > h * 1.05
        else:
            landscape = w > h * 1.25
        new = ORIENT_LEFT_UP if landscape else ORIENT_NORMAL
        if new != self._applied_layout:
            self._device_orientation = new
            self._apply_layout_for(new)
        return True

    def _refresh_timer_button(self) -> None:
        value = self._timer_choices[self._timer_idx]
        if value == 0:
            # Use a _RotatableIcon so the alarm glyph follows device
            # orientation like the other icon buttons. Track it in
            # _rotatable_icons (replacing any previous timer icon there)
            # so the next _apply_layout_for picks it up.
            icon = _RotatableIcon()
            icon.set_from_icon_name("alarm-symbolic")
            icon.set_pixel_size(24)
            # Apply current rotation right away so the freshly created
            # icon doesn't appear upright for a frame after the swap.
            rot = _ICON_ROTATION_DEG.get(self._device_orientation, 0)
            icon.set_rotation_deg(rot)
            # set_child first so the previous timer icon gets orphaned;
            # _register_rotatable then prunes orphans and adds the new
            # one — replaces the ad-hoc "filter by parent" block.
            self._timer_button.set_child(icon)
            self._register_rotatable(icon)
            self._timer_button.set_tooltip_text(self._("Self-timer off"))
        else:
            # Label mode. Use a _RotatableLabel so the "3s" / "10s"
            # text rotates with device orientation just like the icon
            # variants. Bold/large styling comes from .camera-timer-text.
            label = _RotatableLabel()
            label.set_label(f"{value}s")
            label.add_css_class("camera-timer-text")
            rot = _ICON_ROTATION_DEG.get(self._device_orientation, 0)
            label.set_rotation_deg(rot)
            self._timer_button.set_child(label)
            self._register_rotatable(label)
            self._timer_button.set_tooltip_text(
                self._("Self-timer: %d seconds") % value
            )

    def _cycle_timer(self) -> None:
        self._timer_idx = (self._timer_idx + 1) % len(self._timer_choices)
        self._refresh_timer_button()
        if self._countdown_source is not None:
            self._cancel_countdown()

    def _start_countdown(self, seconds: int) -> None:
        self._countdown_value = seconds
        self._countdown.set_text(str(seconds))
        self._countdown.set_visible(True)
        self._countdown_source = GLib.timeout_add_seconds(1, self._tick_countdown)

    def _tick_countdown(self) -> bool:
        self._countdown_value -= 1
        if self._countdown_value <= 0:
            self._countdown.set_visible(False)
            self._countdown_source = None
            self._capture()
            return False
        self._countdown.set_text(str(self._countdown_value))
        return True

    def _cancel_countdown(self) -> None:
        if self._countdown_source is not None:
            GLib.source_remove(self._countdown_source)
            self._countdown_source = None
        self._countdown.set_visible(False)

    # ------------------------------------------------------------------
    # Grid toggle
    # ------------------------------------------------------------------

    def _on_grid_toggled(self, btn: Gtk.ToggleButton) -> None:
        self._grid_on = btn.get_active()
        self._chrome.set_grid_visible(self._grid_on)

    # ------------------------------------------------------------------
    # Quality picker (photo: jpegenc quality, video: bitrate)
    # ------------------------------------------------------------------

    def _orient_seq(self, items: list) -> list:
        """Order children so the first item lands at the user's
        top/left regardless of device orientation. BOTTOM_UP and
        RIGHT_UP flip the user-view axis vs the widget axis, so we
        reverse the children for those."""
        if self._device_orientation in (ORIENT_BOTTOM_UP, ORIENT_RIGHT_UP):
            return list(reversed(items))
        return list(items)

    def _on_flash_toggled(self, btn: Gtk.ToggleButton) -> None:
        self._flash_enabled = bool(btn.get_active())
        self._update_flash_icon()
        self._update_flash_tooltip()
        self._persist_settings()
        self._apply_flash_to_pipeline()

    def _update_flash_icon(self) -> None:
        # Always the same lightning-bolt glyph; state is conveyed by
        # color via the .camera-flash-btn CSS rules (grey when the
        # toggle is off, yellow when it's on). The previous version
        # swapped a flash-off variant with a slash through the bolt,
        # which the user found visually noisy.
        self._flash_icon.set_from_icon_name("flash-on-symbolic")
        self._flash_icon.set_pixel_size(_ICON_PIXEL_SIZE)

    def _update_flash_tooltip(self) -> None:
        # Photo mode = flash (Blitz). Video mode = continuous torch
        # (Licht). Same button, different semantics per the user's
        # spec — only the tooltip and the underlying activation method
        # change.
        if self._capture_mode == "video":
            on, off = self._("Light on"), self._("Light off")
        else:
            on, off = self._("Flash on"), self._("Flash off")
        self._flash_button.set_tooltip_text(on if self._flash_enabled else off)

    def _apply_flash_to_pipeline(self) -> None:
        """Apply the current flash/torch state.

        Two different mechanisms per FuriLabs' pattern in
        flashlightcontroller.cpp + Camera.qml:

        * **Photo flash** (one-shot at capture) — set droidcamsrc's
          ``flash-mode`` property to ON. The HAL fires the LED during
          the capture.
        * **Video torch** (continuous light) — write
          ``1`` to the kernel LED sysfs node (e.g.
          ``/sys/class/leds/torch-light/brightness``). gst-droid's
          ``flash-mode=TORCH`` proved unreliable across HALs; the
          direct sysfs path is what FuriLabs' own camera uses and what
          most Halium phones expose. The light follows the video-mode
          toggle immediately, so it is already on in preview before the
          recording starts.

        Silent on non-Halium devices (no droidcamsrc, no LED nodes)."""
        # Photo path — droidcamsrc flash-mode property.
        if self._pipeline is not None:
            src = self._pipeline.get_by_name("src")
            if src is not None:
                if self._capture_mode == "photo":
                    mode = _FLASH_MODE_ON if self._flash_enabled else _FLASH_MODE_OFF
                else:
                    # Don't poke flash-mode on the camera source in
                    # video mode — the sysfs path below handles it.
                    mode = _FLASH_MODE_OFF
                try:
                    src.set_property("flash-mode", mode)
                except Exception:
                    LOGGER.debug("flash-mode set failed", exc_info=True)
        # Video torch — direct sysfs write to the kernel LED node.
        if self._capture_mode == "video":
            want_on = self._flash_enabled
            ok = set_torch_sysfs(want_on)
            if want_on and not ok and not self._torch_warning_shown:
                self._torch_warning_shown = True
                self._show_toast(self._("Video light unavailable"))
        else:
            # Ensure the torch is off when not in video mode.
            set_torch_sysfs(False)

    def _apply_mode_visibility(self) -> None:
        """Hide options-bar buttons that don't apply to the current
        capture mode. Currently the self-timer is photo-only; everything
        else is useful in both modes."""
        photo_only = (self._capture_mode == "photo")
        try:
            self._timer_button.set_visible(photo_only)
        except Exception:
            LOGGER.debug("camera cleanup/op failed", exc_info=True)

    # ------------------------------------------------------------------
    # Zoom (digital, widget-snapshot only)
    # ------------------------------------------------------------------

    def _apply_zoom(self, zoom: float) -> None:
        zoom = max(1.0, min(self._zoom_max, zoom))
        self._zoom = zoom
        self._picture.set_zoom(zoom)
        # Brackets/grid follow the zoomed image rect, so redraw them too.
        self._chrome.queue_draw()

    def _on_zoom_begin(self, _gesture: Gtk.GestureZoom, _seq: Any) -> None:
        self._zoom_base = self._zoom

    def _on_zoom_changed(self, _gesture: Gtk.GestureZoom, scale: float) -> None:
        self._apply_zoom(self._zoom_base * scale)

    def _on_scroll(self, _ctl: Gtk.EventControllerScroll, _dx: float, dy: float) -> bool:
        if dy == 0:
            return False
        factor = 0.9 if dy > 0 else 1.1
        self._apply_zoom(self._zoom * factor)
        return True

    # ------------------------------------------------------------------
    # Geotagging
    # ------------------------------------------------------------------

    def _try_start_geo_silent(self) -> None:
        """Best-effort GeoClue handshake. Quietly does nothing if
        GeoClue isn't available — the geotag flag stays in the user's
        intended state, captures just won't get GPS embedded."""
        if self._geo is not None:
            return
        self._geo = GeoClient(app_id="muga")
        ok = self._geo.start(
            accuracy=8,
            on_update=self._on_geo_update,
            on_error=lambda msg: GLib.idle_add(self._on_geo_error, msg),
        )
        if not ok:
            self._geo = None

    def _on_geo_switch_state_set(self, _sw: Gtk.Switch, state: bool) -> bool:
        # Gtk.Switch fires "state-set" with the requested new state.
        # Return False so the Switch accepts the state change visually.
        self._geo_enabled = bool(state)
        self._persist_settings()
        if self._geo_enabled:
            self._try_start_geo_silent()
        else:
            if self._geo is not None:
                try:
                    self._geo.stop()
                except Exception:
                    LOGGER.debug("camera cleanup/op failed", exc_info=True)
                self._geo = None
        return False

    def _on_geo_update(self, location: dict[str, Any] | None) -> None:
        # Silent — no toast on first fix. The capture path reads the
        # GeoClient's `latest()` directly so we don't need to surface
        # progress to the UI.
        pass

    def _on_geo_error(self, message: str) -> bool:
        # Silent fail: log for debugging, stop the GeoClient, leave the
        # user-intent flag (_geo_enabled) alone so the next attempt can
        # succeed if GeoClue becomes available later. No toast.
        LOGGER.debug("GeoClue error: %s", message)
        # Null first so a re-entrant error fired during stop() can't
        # double-stop or read a partially-torn-down client.
        client = self._geo
        self._geo = None
        if client is not None:
            try:
                client.stop()
            except Exception:
                LOGGER.debug("camera cleanup/op failed", exc_info=True)
        return False

    # ------------------------------------------------------------------
    # Tap-to-focus
    # ------------------------------------------------------------------

    def _on_tap_to_focus(
        self,
        gesture: Gtk.GestureClick,
        n_press: int,
        x: float,
        y: float,
    ) -> None:
        if n_press != 1:
            return
        # The GestureClick on the picture is in BUBBLE phase, so it
        # still fires for clicks that the overlay icons consumed first.
        # Drop any click that didn't actually land inside the visible
        # image rect (i.e. clicks on letterbox / icon bar): no focus
        # pulse, no AF call, no flicker over the icon the user pressed.
        rect = self._chrome._image_rect(
            self._picture.get_width(), self._picture.get_height()
        )
        rx, ry, rw, rh = rect
        if rw <= 0 or rh <= 0 or not (rx <= x <= rx + rw and ry <= y <= ry + rh):
            return
        # Picture coords -> overlay coords. Since the focus_rect drawing
        # area shares the overlay allocation with the picture, no
        # translation is required.
        self._focus_point = (x, y)
        self._focus_rect.queue_draw()
        if self._focus_hide_source is not None:
            GLib.source_remove(self._focus_hide_source)
        self._focus_hide_source = GLib.timeout_add(700, self._hide_focus_rect)
        self._fire_autofocus()

    def _hide_focus_rect(self) -> bool:
        self._focus_point = None
        self._focus_hide_source = None
        self._focus_rect.queue_draw()
        return False

    def _draw_focus_rect(
        self, _da: Gtk.DrawingArea, cr: Any, _w: int, _h: int
    ) -> None:
        if self._focus_point is None:
            return
        fx, fy = self._focus_point
        size = 60
        cr.set_line_width(2.0)
        # Outer shadow for contrast on bright scenes.
        cr.set_source_rgba(0, 0, 0, 0.6)
        cr.rectangle(fx - size / 2 + 1, fy - size / 2 + 1, size, size)
        cr.stroke()
        cr.set_source_rgba(1.0, 0.82, 0.10, 0.95)
        cr.rectangle(fx - size / 2, fy - size / 2, size, size)
        cr.stroke()
        # Tiny corner ticks like classic AF indicators.
        for ox, oy in ((-size / 2, 0), (size / 2, 0), (0, -size / 2), (0, size / 2)):
            cr.move_to(fx + ox * 0.6, fy + oy * 0.6)
            cr.line_to(fx + ox, fy + oy)
        cr.stroke()

    def _fire_autofocus(self) -> None:
        """Trigger one autofocus cycle if the device exposes the V4L2
        button control for it. Visual indicator runs regardless so the
        user gets feedback even when the hardware can't act on it."""
        af = camera_controls.resolve(self._controls, "auto_focus_start")
        if af is None:
            return
        camera_controls.set_control(self._current_device_path(), af.name, 1)

    # ------------------------------------------------------------------
    # Capture
    # ------------------------------------------------------------------

    def _switch_camera(self) -> None:
        if len(self._devices) <= 1:
            return
        self._device_index = (self._device_index + 1) % len(self._devices)
        self._selected_resolution = None
        GLib.idle_add(self._start_pipeline)

    def _emit_start_capture_async(
        self,
        *,
        get_pipeline: Callable[[], Any],
        get_src: Callable[[Any], Any],
        delay_ms: int,
        log_prefix: str,
        thread_name: str,
        extra_guard: Callable[[], bool] | None = None,
    ) -> None:
        """Emit gst-droid's `start-capture` signal after `delay_ms`,
        on the GLib main loop.

        Earlier versions ran the emit on a worker thread to avoid
        droid_media_camera_take_picture deadlocking against the
        preview-frame-pull thread. That deadlock is specifically about
        the GStreamer *streaming* thread (where appsink new-sample
        callbacks originate), not the GLib main loop — so a main-loop
        emit is safe AND it serialises with `_stop_pipeline` /
        `_image_teardown` automatically (single-threaded by virtue of
        the GLib loop). The previous threaded version had a window
        between get_state() and emit() in which teardown could drop
        refs, leaving us emitting against an unparented element.

        We keep the `thread_name` arg for call-site compatibility; it
        is unused now."""
        del thread_name  # kept for backwards-compat with callers
        GLib.timeout_add(
            delay_ms,
            lambda: self._emit_start_capture(
                get_pipeline=get_pipeline,
                get_src=get_src,
                log_prefix=log_prefix,
                extra_guard=extra_guard,
            ),
        )

    def _emit_start_capture(
        self,
        *,
        get_pipeline: Callable[[], Any],
        get_src: Callable[[Any], Any],
        log_prefix: str,
        extra_guard: Callable[[], bool] | None = None,
    ) -> bool:
        """Emit `start-capture` now, on the calling (main-loop) thread.

        Returns False so it doubles as a one-shot GLib callback."""
        gst = self._Gst
        pipeline = get_pipeline()
        if pipeline is None:
            return False
        if extra_guard is not None and not extra_guard():
            return False
        try:
            _, state, _ = pipeline.get_state(0)
            if state not in (gst.State.PAUSED, gst.State.PLAYING):
                _dlog(
                    f"[muga.camera] {log_prefix}: skip start-capture, "
                    f"pipeline in {state}"
                )
                return False
        except Exception:
            return False
        src = get_src(pipeline)
        if src is None:
            return False
        try:
            src.emit("start-capture")
            _dlog(f"[muga.camera] {log_prefix}: start-capture emitted")
        except Exception as exc:
            _dlog(f"[muga.camera] {log_prefix}: start-capture failed: {exc}")
        return False

    def _capture(self) -> None:
        if self._busy_capture:
            return
        # Latch the orientation now, while it still describes how the
        # user framed the shot — every path below reaches _write_sample
        # asynchronously.
        self._capture_orientation = self._device_orientation
        # Routing:
        #   1. In-pipeline imgsrc (Halium with cooperative gst-droid) —
        #      best case, instant + full res. Currently unavailable on
        #      this user's HAL but kept for other builds.
        #   2. Halium with the 720p preview cap in place — tear down
        #      preview, run a transient mode=1 image pipeline to get
        #      full sensor res via imgsrc, restore preview.
        #   3. Default vfsrc + jpegenc with the valve gating jpegenc.
        is_halium_capped = (
            self._capsfilter is not None
            and self._capsfilter.get_name() == "halium_default_cap"
            and self._imgsink is None
        )
        if is_halium_capped:
            self._capture_via_image_pipeline()
            return

        sink = self._imgsink if self._imgsink is not None else self._appsink
        if sink is None:
            _dlog(f"[muga.camera] capture: ignored (imgsink={self._imgsink is not None}, "
                f"appsink={self._appsink is not None})")
            return
        path_name = "imgsrc" if sink is self._imgsink else "vfsrc+jpegenc"
        _dlog(f"[muga.camera] capture: start path={path_name}")
        self._busy_capture = True
        self._shutter.set_sensitive(False)

        # If we're on the vfsrc+jpegenc fallback path and the source is
        # currently 720p-capped (Halium default), temporarily change
        # the capsfilter to forbid the 720p range. That triggers a
        # caps renegotiation through to droidcamsrc, which then
        # reconfigures its HAL session to the sensor-native resolution.
        # The original cap is restored in _close_valve_and_disconnect.
        self._capture_min_width = 0
        self._capture_saved_caps = None
        if (sink is self._appsink
                and self._capsfilter is not None
                and self._capsfilter.get_name() == "halium_default_cap"):
            try:
                self._capture_saved_caps = self._capsfilter.get_property("caps")
                highres = self._Gst.Caps.from_string(
                    "video/x-raw,width=(int)[1281,99999]"
                )
                self._capsfilter.set_property("caps", highres)
                self._capture_min_width = 1281
                _dlog("[muga.camera] capture: caps swapped to high-res "
                    "(waiting for renegotiated frame)")
            except Exception as exc:
                self._capture_saved_caps = None
                self._capture_min_width = 0
                _dlog(f"[muga.camera] capture: caps swap failed: {exc}")

        # connect + emit + timeout setup wrapped so a mid-setup failure
        # (e.g. OOM during GLib.timeout_add_seconds) doesn't leak the
        # signal handler — a second _capture() would then connect again
        # and produce duplicate saves.
        try:
            self._capture_signal_id = sink.connect(
                "new-sample", self._on_capture_sample
            )
            self._capture_signal_sink = sink
        except Exception:
            LOGGER.debug("capture: sink connect failed", exc_info=True)
            self._capture_signal_id = None
            self._capture_signal_sink = None
            self._busy_capture = False
            self._shutter.set_sensitive(True)
            return

        if sink is self._imgsink:
            # Trigger the HAL still-capture. There are two issues we
            # have to dodge on gst-droid pre-PR#39:
            #   1. Race between caps-negotiation on the imgsrc branch
            #      and start-capture, which otherwise asserts
            #      `gst_buffer_pool_set_flushing: pool is not a buffer
            #      pool`. We pin caps=image/jpeg on the imgsink to make
            #      negotiation deterministic, plus add a small delay.
            #   2. droid_media_camera_take_picture can deadlock when
            #      called from the same thread that pulls preview
            #      frames. We dispatch the emit from a worker thread so
            #      it doesn't compete with the GLib main loop.
            self._emit_start_capture_async(
                get_pipeline=lambda: self._pipeline,
                get_src=lambda p: p.get_by_name("src"),
                delay_ms=150,
                log_prefix="capture",
                thread_name="muga-start-capture",
                extra_guard=lambda: self._busy_capture,
            )
        else:
            # vfsrc path: open the valve so jpegenc gets one frame.
            if self._valve is not None:
                self._valve.set_property("drop", False)
                _dlog("[muga.camera] capture: valve opened")

        # Safety timeout — generous because the HAL may take a moment
        # to capture (AF, exposure, encode) at full resolution, and the
        # caps-swap path also has to wait for HAL reconfigure. Wrapped
        # so a failure here also disconnects the signal handler above
        # rather than leaving it dangling.
        try:
            self._capture_timeout_id = GLib.timeout_add_seconds(
                15, self._on_capture_timeout
            )
        except Exception:
            LOGGER.debug("capture: timeout setup failed", exc_info=True)
            self._close_valve_and_disconnect()
            self._busy_capture = False
            self._shutter.set_sensitive(True)

    def _close_valve_and_disconnect(self) -> None:
        if self._valve is not None:
            try:
                self._valve.set_property("drop", True)
            except Exception:
                LOGGER.debug("valve close failed", exc_info=True)
        if self._capture_signal_id is not None and self._capture_signal_sink is not None:
            try:
                self._capture_signal_sink.disconnect(self._capture_signal_id)
            except Exception:
                LOGGER.debug("camera cleanup/op failed", exc_info=True)
        self._capture_signal_id = None
        self._capture_signal_sink = None
        if self._capture_timeout_id is not None:
            GLib.source_remove(self._capture_timeout_id)
            self._capture_timeout_id = None
        # Put the Halium 720p cap back if we lifted it for this capture.
        if self._capture_saved_caps is not None and self._capsfilter is not None:
            try:
                self._capsfilter.set_property("caps", self._capture_saved_caps)
                _dlog("[muga.camera] capture: restored 720p preview cap")
            except Exception:
                LOGGER.debug("camera cleanup/op failed", exc_info=True)
        self._capture_saved_caps = None
        self._capture_min_width = 0

    def _on_capture_sample(self, sink: Any) -> Any:
        gst = self._Gst
        # The signal can fire again between the moment we accept a
        # sample and the moment idle_add runs _finish_capture, which
        # would queue a second save. Bail out if we've already started
        # handing off (signal id cleared below).
        if self._capture_signal_id is None:
            return gst.FlowReturn.OK
        try:
            sample = sink.emit("pull-sample")
        except Exception as exc:
            sample = None
            _dlog(f"[muga.camera] capture: pull-sample failed: {exc}")
        if sample is None:
            return gst.FlowReturn.OK
        # If a caps-swap is in progress, drop in-flight low-res frames
        # so the saved photo is from after the HAL renegotiation.
        if self._capture_min_width > 0:
            caps = sample.get_caps()
            s = caps.get_structure(0) if caps is not None and caps.get_size() > 0 else None
            ok_w, w = (s.get_int("width") if s is not None else (False, 0))
            if ok_w and w < self._capture_min_width:
                _dlog(f"[muga.camera] capture: skipping low-res frame "
                    f"({w}px, waiting for >={self._capture_min_width}px)")
                return gst.FlowReturn.OK
            # First matching frame — stop filtering.
            self._capture_min_width = 0
            _dlog(f"[muga.camera] capture: high-res frame received ({w}px)")
        # One-shot: disconnect immediately so the next new-sample doesn't
        # trigger a duplicate save while _finish_capture is still queued.
        sig_id = self._capture_signal_id
        self._capture_signal_id = None
        sig_sink = self._capture_signal_sink
        if sig_sink is not None and sig_id is not None:
            try:
                sig_sink.disconnect(sig_id)
            except Exception:
                LOGGER.debug("camera cleanup/op failed", exc_info=True)
        _dlog("[muga.camera] capture: new-sample accepted")
        GLib.idle_add(self._finish_capture, sample)
        return gst.FlowReturn.OK

    def _finish_capture(self, sample: Any) -> bool:
        self._close_valve_and_disconnect()
        # Persist the captured frame even mid-close so a shot in flight when
        # the window closes isn't lost; skip the widget updates afterwards.
        # Mid-close the write has to be synchronous — the worker would
        # outlive the window it reports back to.
        if sample is not None:
            _dlog("[muga.camera] capture: writing sample")
            if self._closing:
                self._write_sample(sample)
            else:
                self._write_sample_async(sample)
        self._busy_capture = False
        if self._closing:
            return False
        if sample is None:
            _dlog("[muga.camera] capture: finish with no sample")
            self._show_toast(self._("No frame available"))
        self._shutter.set_sensitive(True)
        return False

    def _on_capture_timeout(self) -> bool:
        # Reached only when no sample showed up — pipeline stalled or the
        # camera produces no frames. Reset state and tell the user.
        _dlog("[muga.camera] capture: TIMEOUT — no sample arrived in 10 s")
        self._capture_timeout_id = None
        self._close_valve_and_disconnect()
        self._show_toast(self._("No frame available"))
        self._busy_capture = False
        self._shutter.set_sensitive(True)
        return False

    # ------------------------------------------------------------------
    # Transient image-mode pipeline for full-resolution Halium captures
    # ------------------------------------------------------------------

    def _show_capture_spinner(self, visible: bool) -> None:
        self._capture_spinner_box.set_visible(visible)
        if visible:
            self._capture_spinner.start()
        else:
            self._capture_spinner.stop()

    def _start_swipe_hint(self) -> None:
        if self._swipe_hint_pulse_id is not None:
            return  # already running
        self._swipe_hint_cycles_left = 2
        self._swipe_hint_phase = 0.0
        self._swipe_hint_direction = 1
        self._swipe_hint.set_visible(True)
        self._swipe_hint.set_opacity(0.0)
        # Re-run the placement now that the window is mapped: only then
        # does measure() return the pill's real extents, so the initial
        # (pre-map) placement may have used the fallback constants.
        try:
            self._position_swipe_hint()
        except Exception:
            LOGGER.debug("swipe-hint reposition failed", exc_info=True)
        self._swipe_hint_pulse_id = GLib.timeout_add(40, self._swipe_hint_tick)

    def _swipe_hint_tick(self) -> bool:
        # Fade in to 1.0, fade back to 0.0, count one full cycle. After
        # 2 cycles hide the widget permanently.
        self._swipe_hint_phase += 0.035 * self._swipe_hint_direction
        if self._swipe_hint_phase >= 1.0:
            self._swipe_hint_phase = 1.0
            self._swipe_hint_direction = -1
        elif self._swipe_hint_phase <= 0.0:
            self._swipe_hint_phase = 0.0
            self._swipe_hint_direction = 1
            self._swipe_hint_cycles_left -= 1
            if self._swipe_hint_cycles_left <= 0:
                # Stays visible-but-transparent (see the ctor) so it
                # remains measurable for later repositions.
                self._swipe_hint.set_opacity(0.0)
                self._swipe_hint_pulse_id = None
                return False
        self._swipe_hint.set_opacity(self._swipe_hint_phase)
        return True

    def _start_record_blink(self) -> None:
        self._position_record_dot()
        self._record_dot.set_visible(True)
        self._record_dot.set_opacity(1.0)
        if self._record_dot_blink_id is None:
            self._record_dot_blink_id = GLib.timeout_add(
                650, self._toggle_record_dot,
            )

    def _toggle_record_dot(self) -> bool:
        opaque = self._record_dot.get_opacity() > 0.5
        self._record_dot.set_opacity(0.0 if opaque else 1.0)
        return True  # keep ticking

    def _stop_record_blink(self) -> None:
        if self._record_dot_blink_id is not None:
            try:
                GLib.source_remove(self._record_dot_blink_id)
            except Exception:
                LOGGER.debug("camera cleanup/op failed", exc_info=True)
            self._record_dot_blink_id = None
        self._record_dot.set_visible(False)
        self._record_dot.set_opacity(1.0)

    def _position_record_dot(self) -> None:
        """Place the recording indicator in the user's top-right
        corner OF THE VIDEO IMAGE (not the widget bounds). With
        letterboxing, widget bounds extend past the visible image —
        we want the dot sitting inside the live frame so it reads as
        "this image is recording". Falls back to widget corner when
        the paintable hasn't supplied an intrinsic size yet."""
        # Reset all margins so we can additively set just the two
        # margins that pin the dot to the right edge per orientation.
        self._record_dot.set_margin_top(0)
        self._record_dot.set_margin_bottom(0)
        self._record_dot.set_margin_start(0)
        self._record_dot.set_margin_end(0)

        orient = self._device_orientation
        inset = _RECORD_DOT_INSET

        # Image rect (in widget coords) via the shared helper.
        pic_w = max(0, self._picture.get_width())
        pic_h = max(0, self._picture.get_height())
        rect = _compute_image_rect(self._picture, pic_w, pic_h)
        left, top, img_w, img_h = rect

        if img_w <= 0 or img_h <= 0:
            # No paintable yet — fall back to widget corner.
            mapping = {
                ORIENT_NORMAL:    (Gtk.Align.END,   Gtk.Align.START, 28, 28),
                ORIENT_BOTTOM_UP: (Gtk.Align.START, Gtk.Align.END,   28, 28),
                ORIENT_LEFT_UP:   (Gtk.Align.START, Gtk.Align.START, 28, 28),
                ORIENT_RIGHT_UP:  (Gtk.Align.END,   Gtk.Align.END,   28, 28),
            }
            halign, valign, m_h, m_v = mapping.get(
                orient, (Gtk.Align.END, Gtk.Align.START, 28, 28)
            )
            self._record_dot.set_halign(halign)
            self._record_dot.set_valign(valign)
            if halign == Gtk.Align.END:
                self._record_dot.set_margin_end(m_h)
            else:
                self._record_dot.set_margin_start(m_h)
            if valign == Gtk.Align.START:
                self._record_dot.set_margin_top(m_v)
            else:
                self._record_dot.set_margin_bottom(m_v)
            return

        # Letterbox widths (computed from the image rect via the shared
        # helper above) so the dot sits inside the image rect, not at
        # the widget edge.
        right = left + img_w
        bottom = top + img_h
        lb_top = int(top)
        lb_bottom = int(pic_h - bottom)
        lb_left = int(left)
        lb_right = int(pic_w - right)

        if orient == ORIENT_NORMAL:
            # User top-right = image top-right corner of widget.
            self._record_dot.set_halign(Gtk.Align.END)
            self._record_dot.set_valign(Gtk.Align.START)
            self._record_dot.set_margin_end(lb_right + inset)
            self._record_dot.set_margin_top(lb_top + inset)
        elif orient == ORIENT_BOTTOM_UP:
            # User top-right = image bottom-left in widget.
            self._record_dot.set_halign(Gtk.Align.START)
            self._record_dot.set_valign(Gtk.Align.END)
            self._record_dot.set_margin_start(lb_left + inset)
            self._record_dot.set_margin_bottom(lb_bottom + inset)
        elif orient == ORIENT_LEFT_UP:
            # User top-right = image top-left in widget.
            self._record_dot.set_halign(Gtk.Align.START)
            self._record_dot.set_valign(Gtk.Align.START)
            self._record_dot.set_margin_start(lb_left + inset)
            self._record_dot.set_margin_top(lb_top + inset)
        elif orient == ORIENT_RIGHT_UP:
            # User top-right = image bottom-right in widget.
            self._record_dot.set_halign(Gtk.Align.END)
            self._record_dot.set_valign(Gtk.Align.END)
            self._record_dot.set_margin_end(lb_right + inset)
            self._record_dot.set_margin_bottom(lb_bottom + inset)

    @staticmethod
    def _stack_along(
        *,
        align: Gtk.Align,
        m_pos: int,
        m_neg: int,
        other_extent: int,
        extent: int,
        offset: float,
        pos_align: Gtk.Align,
        inset: int,
    ) -> tuple[Gtk.Align, int, int]:
        """Place a widget of size `extent` on one axis so its centre sits
        `offset` px toward the positive edge from the centre of an anchor
        widget of size `other_extent` placed as (align, m_pos, m_neg).

        `pos_align` says which Gtk.Align means "positive edge" on this
        axis (END for bottom/right, START for top/left), so the caller
        can point the positive direction wherever the user's "down" is.
        Returns (align, margin_pos, margin_neg) for the placed widget.
        """
        neg_align = (
            Gtk.Align.START if pos_align == Gtk.Align.END else Gtk.Align.END
        )
        half = (other_extent - extent) / 2
        if align == pos_align:
            return pos_align, max(inset, int(round(m_pos + half - offset))), 0
        if align == neg_align:
            return neg_align, 0, max(inset, int(round(m_neg + half + offset)))
        # Anchor is centred: a centred widget's own centre is displaced
        # toward the positive edge by (m_neg - m_pos) / 2, so the same
        # relation run backwards turns the wanted displacement into a
        # single margin.
        centre = (m_neg - m_pos) / 2 + offset
        if centre >= 0:
            return Gtk.Align.CENTER, 0, int(round(2 * centre))
        return Gtk.Align.CENTER, int(round(-2 * centre)), 0

    def _hint_extent(self, orientation: Gtk.Orientation, fallback: int) -> int:
        """Natural size of the swipe pill on one widget axis. Falls back
        to a constant while there is nothing to measure against (before
        the window is up)."""
        try:
            nat = self._swipe_hint.measure(orientation, -1)[1]
        except Exception:
            return fallback
        return int(nat) if nat and nat > 0 else fallback

    def _position_swipe_hint(self) -> None:
        """Park the swipe hint directly below the shutter — or directly
        above it when the shutter sits too close to the user's bottom
        edge for the pill to fit underneath.

        The photo <-> video swipe is a gesture on the SHUTTER, not on the
        preview, so a hint pinned to the screen's bottom centre pointed
        at the wrong target: users swiped over the image, where nothing
        listens. Everything here is derived from the shutter's own
        applied placement (align + margins, already set for this
        orientation by _apply_layout_for), so the pill tracks the shutter
        through every orientation/handedness combination without
        restating the layout rules.
        """
        hint = self._swipe_hint
        shutter = self._shutter
        # Clear first: GTK folds a widget's margins into its measured
        # size, so measuring before the reset would add the previous
        # orientation's margins to the pill's extents and make it drift
        # further out on every reposition.
        hint.set_margin_top(0); hint.set_margin_bottom(0)
        hint.set_margin_start(0); hint.set_margin_end(0)
        down = _USER_DOWN_EDGE.get(self._device_orientation, "bottom")
        # In portrait the user's vertical axis is the widget's y axis; in
        # landscape it is the widget's x axis (the compositor rotates the
        # buffer, not the surface).
        vertical = down in ("bottom", "top")
        if vertical:
            main_pos = Gtk.Align.END if down == "bottom" else Gtk.Align.START
            main_align = shutter.get_valign()
            m_pos, m_neg = shutter.get_margin_bottom(), shutter.get_margin_top()
            if down == "top":
                m_pos, m_neg = m_neg, m_pos
            cross_align = shutter.get_halign()
            c_pos, c_neg = shutter.get_margin_end(), shutter.get_margin_start()
            main_axis, cross_axis = (
                Gtk.Orientation.VERTICAL, Gtk.Orientation.HORIZONTAL,
            )
        else:
            main_pos = Gtk.Align.END if down == "end" else Gtk.Align.START
            main_align = shutter.get_halign()
            m_pos, m_neg = shutter.get_margin_end(), shutter.get_margin_start()
            if down == "start":
                m_pos, m_neg = m_neg, m_pos
            cross_align = shutter.get_valign()
            c_pos, c_neg = shutter.get_margin_bottom(), shutter.get_margin_top()
            main_axis, cross_axis = (
                Gtk.Orientation.HORIZONTAL, Gtk.Orientation.VERTICAL,
            )

        thickness = self._hint_extent(main_axis, _SWIPE_HINT_THICKNESS)
        length = self._hint_extent(cross_axis, _SWIPE_HINT_LENGTH)
        # Centre-to-centre distance for a pill sitting rim-to-rim with
        # the shutter, plus the gap.
        step = (_SHUTTER_SIZE + thickness) / 2 + _SWIPE_HINT_GAP
        # Below by default. Only the "shutter pinned to the user's bottom
        # edge" case can run out of room down there; when it does, put
        # the pill above the shutter instead of letting it slide under
        # the shutter or off-screen.
        below = True
        if main_align == main_pos:
            below = m_pos - _SWIPE_HINT_GAP - thickness >= _SWIPE_HINT_INSET
        main_a, mp, mn = self._stack_along(
            align=main_align, m_pos=m_pos, m_neg=m_neg,
            other_extent=_SHUTTER_SIZE, extent=thickness,
            offset=step if below else -step,
            pos_align=main_pos, inset=_SWIPE_HINT_INSET,
        )
        # Across the axis the pill is simply centred on the shutter.
        cross_a, cp, cn = self._stack_along(
            align=cross_align, m_pos=c_pos, m_neg=c_neg,
            other_extent=_SHUTTER_SIZE, extent=length, offset=0.0,
            pos_align=Gtk.Align.END, inset=_SWIPE_HINT_INSET,
        )

        if vertical:
            hint.set_valign(main_a)
            hint.set_halign(cross_a)
            if down == "bottom":
                hint.set_margin_bottom(mp); hint.set_margin_top(mn)
            else:
                hint.set_margin_top(mp); hint.set_margin_bottom(mn)
            hint.set_margin_end(cp); hint.set_margin_start(cn)
        else:
            hint.set_halign(main_a)
            hint.set_valign(cross_a)
            if down == "end":
                hint.set_margin_end(mp); hint.set_margin_start(mn)
            else:
                hint.set_margin_start(mp); hint.set_margin_end(mn)
            hint.set_margin_bottom(cp); hint.set_margin_top(cn)

    def _capture_via_image_pipeline(self) -> None:
        """Stop the preview pipeline, build a droidcamsrc mode=1 ->
        imgsrc -> appsink pipeline, emit start-capture, save the HAL
        JPEG, then restore the preview pipeline. The frozen-preview
        window during HAL mode switch is bridged by a spinner sitting
        on top of the last live frame (instead of a black background)."""
        self._busy_capture = True
        self._shutter.set_sensitive(False)
        # Snapshot the current preview paintable to a static one so the
        # picture keeps showing the last live frame while the preview
        # pipeline is torn down for the capture. When _start_pipeline
        # runs again afterwards it sets the new live paintable from
        # gtk4paintablesink, replacing this frozen still.
        self._freeze_preview_frame()
        self._show_capture_spinner(True)

        device = self._current_device() or {}
        cam_id = device.get("droidcam_id", 0)
        _dlog(f"[muga.camera] image-capture: stopping preview for cam {cam_id}")
        self._stop_pipeline()
        # Defer the build by one idle tick so the spinner actually
        # renders before the synchronous parts of the build (state
        # changes, get_state waits) block the main loop.
        GLib.idle_add(self._image_pipeline_build, cam_id)

    def _freeze_preview_frame(self) -> None:
        paintable = self._picture.get_paintable()
        if paintable is None:
            return
        intr_w = paintable.get_intrinsic_width()
        intr_h = paintable.get_intrinsic_height()
        if intr_w <= 0 or intr_h <= 0:
            return
        try:
            snap = Gtk.Snapshot()
            paintable.snapshot(snap, intr_w, intr_h)
            size = Graphene.Size().init(intr_w, intr_h)
            still = snap.to_paintable(size)
            if still is not None:
                self._picture.set_paintable(still)
        except Exception:
            LOGGER.debug("freeze_preview_frame failed", exc_info=True)

    def _image_pipeline_build(self, cam_id: int) -> bool:
        gst = self._Gst
        # Fresh per capture: the viewfinder counter that decides when the
        # HAL is ready, and the guard that keeps the two racing triggers
        # (that counter and the ceiling timeout) to one start-capture.
        self._image_vf_frames = 0
        self._image_capture_emitted = False

        # Transient image-capture pipeline:
        #   droidcamsrc(mode=1) → vfsrc → fakesink   (HAL needs an
        #                                              active viewfinder
        #                                              to function)
        #                       → imgsrc → queue → appsink (capture)
        # We are in mode=1 here because gst-droid's start-capture
        # semantics are mode-dependent: in mode=2 it tries to start
        # video recording (hence the "cannot record video in raw mode"
        # error we hit when emitting start-capture against the main
        # mode=2 preview pipeline); in mode=1 it triggers a still
        # capture. imgsrc is a static ALWAYS pad on this droidcamsrc
        # build (per gst_droidcamsrc_init), so we fetch it with
        # get_static_pad — request_pad_simple silently returns None
        # for static pads, which was our earlier dead end.
        pipeline = gst.Pipeline.new("muga-image-capture")
        src = gst.ElementFactory.make("droidcamsrc", "src")
        if src is None:
            return self._image_capture_failed("droidcamsrc element unavailable")
        try:
            src.set_property("camera-device", cam_id)
        except Exception:
            LOGGER.debug("camera cleanup/op failed", exc_info=True)
        try:
            src.set_property("mode", 1)
        except Exception:
            LOGGER.debug("camera cleanup/op failed", exc_info=True)
        # This is the session that actually takes the photo, and the one
        # that was picking the exposure that smeared it.
        self._apply_exposure_ceiling(src, "image-capture")
        pipeline.add(src)

        # vfsrc → fakesink. droidcamsrc's HAL setup expects a live
        # viewfinder pad even when we only care about imgsrc.
        vf_fakesink = gst.ElementFactory.make("fakesink", "vf_fakesink")
        if vf_fakesink is not None:
            vf_fakesink.set_property("sync", False)
            vf_fakesink.set_property("async", False)
            pipeline.add(vf_fakesink)
            vf_pad = src.get_static_pad("vfsrc")
            if vf_pad is None:
                try:
                    vf_pad = src.request_pad_simple("vfsrc")
                except Exception:
                    vf_pad = None
            if vf_pad is not None:
                vf_pad.link(vf_fakesink.get_static_pad("sink"))
                # Buffers here are the HAL saying it is up and running —
                # which is what we actually want to wait for before
                # asking it to take a picture.
                self._image_vf_probe_pad = vf_pad
                self._image_vf_probe_id = vf_pad.add_probe(
                    gst.PadProbeType.BUFFER, self._on_image_vf_buffer,
                )

        # imgsrc → queue → appsink. Pin caps=image/jpeg on the sink so
        # negotiation completes without a downstream buffer query —
        # otherwise gst-droid asserts on a missing buffer pool when
        # start-capture fires before negotiation propagates upstream.
        queue = gst.ElementFactory.make("queue", "img_queue")
        sink = gst.ElementFactory.make("appsink", "img_sink")
        if queue is None or sink is None:
            return self._image_capture_failed("queue/appsink unavailable")
        queue.set_property("leaky", 2)
        queue.set_property("max-size-buffers", 1)
        sink.set_property("emit-signals", True)
        sink.set_property("max-buffers", 1)
        sink.set_property("drop", True)
        sink.set_property("sync", False)
        sink.set_property("async", False)
        sink.set_property("caps", gst.Caps.from_string("image/jpeg"))
        pipeline.add(queue)
        pipeline.add(sink)
        queue.link(sink)

        imgsrc_pad = src.get_static_pad("imgsrc")
        if imgsrc_pad is None:
            try:
                imgsrc_pad = src.request_pad_simple("imgsrc")
            except Exception:
                imgsrc_pad = None
        if imgsrc_pad is None:
            pipeline.set_state(gst.State.NULL)
            return self._image_capture_failed("imgsrc pad unavailable")
        if imgsrc_pad.link(queue.get_static_pad("sink")) != gst.PadLinkReturn.OK:
            pipeline.set_state(gst.State.NULL)
            return self._image_capture_failed("imgsrc -> queue link failed")

        self._image_pipeline = pipeline
        self._image_src = src
        self._image_signal_id = sink.connect(
            "new-sample", self._on_image_capture_sample
        )

        bus = pipeline.get_bus()
        bus.add_signal_watch()
        bus.connect("message::error", self._on_image_pipeline_error)
        self._image_bus = bus

        result = pipeline.set_state(gst.State.PLAYING)
        _dlog(f"[muga.camera] image-capture: pipeline PLAYING -> "
            f"{result.value_nick if result else '?'}")

        # start-capture fires from _image_start_capture, whichever of its
        # two triggers gets there first: the viewfinder probe above (the
        # normal case, ~100 ms) or this ceiling (a HAL that never produced
        # a viewfinder buffer). Both land on the main loop — never on the
        # streaming thread, which is the one gst-droid pre-PR#39 deadlocks
        # against.
        self._image_capture_delay_id = GLib.timeout_add(
            _IMAGE_CAPTURE_CEILING_MS, self._image_start_capture,
        )

        self._image_timeout_id = GLib.timeout_add_seconds(
            15, self._on_image_capture_timeout,
        )
        return False  # one-shot idle

    def _on_image_vf_buffer(self, _pad: Any, _info: Any) -> Any:
        """Streaming thread: count viewfinder buffers on the transient
        image pipeline and trigger the capture once the stream is clearly
        running.

        The emit itself is handed to the main loop rather than done here:
        `droid_media_camera_take_picture` deadlocks when it is called from
        the thread delivering frames, and this is that thread."""
        gst = self._Gst
        self._image_vf_frames += 1
        if self._image_vf_frames < _IMAGE_VF_FRAMES_BEFORE_CAPTURE:
            return gst.PadProbeReturn.OK
        _dlog(
            f"[muga.camera] image-capture: viewfinder live after "
            f"{self._image_vf_frames} frames"
        )
        # Cleared here rather than in _remove_image_vf_probe: returning
        # REMOVE drops the probe itself, and removing it a second time
        # from the main loop would be removing an id that no longer exists.
        self._image_vf_probe_id = None
        self._image_vf_probe_pad = None
        GLib.idle_add(self._image_start_capture)
        return gst.PadProbeReturn.REMOVE

    def _image_start_capture(self) -> bool:
        """Fire `start-capture` on the transient image pipeline, exactly
        once. Two triggers race for it — the viewfinder probe and the
        ceiling timeout — and the first one through wins.

        Returns False so it works as a one-shot GLib callback either way."""
        if self._image_capture_emitted:
            return False
        self._image_capture_emitted = True
        self._image_capture_delay_id = None
        self._remove_image_vf_probe()
        return self._emit_start_capture(
            get_pipeline=lambda: self._image_pipeline,
            get_src=lambda _p: self._image_src,
            log_prefix="image-capture",
        )

    def _remove_image_vf_probe(self) -> None:
        pad = self._image_vf_probe_pad
        probe_id = self._image_vf_probe_id
        self._image_vf_probe_pad = None
        self._image_vf_probe_id = None
        if pad is None or probe_id is None:
            return
        try:
            pad.remove_probe(probe_id)
        except Exception:
            LOGGER.debug("image viewfinder probe removal failed", exc_info=True)

    def _on_image_capture_sample(self, sink: Any) -> Any:
        gst = self._Gst
        if self._image_signal_id is None:
            return gst.FlowReturn.OK
        try:
            sample = sink.emit("pull-sample")
        except Exception as exc:
            _dlog(f"[muga.camera] image-capture: pull-sample failed: {exc}")
            sample = None
        if sample is None:
            return gst.FlowReturn.OK
        # One-shot disconnect so we don't queue more saves.
        sid = self._image_signal_id
        self._image_signal_id = None
        try:
            sink.disconnect(sid)
        except Exception:
            LOGGER.debug("camera cleanup/op failed", exc_info=True)

        caps = sample.get_caps()
        s = caps.get_structure(0) if caps is not None and caps.get_size() > 0 else None
        if s is not None:
            ok_w, w = s.get_int("width")
            ok_h, h = s.get_int("height")
            _dlog(f"[muga.camera] image-capture: sample received {w}x{h}")

        GLib.idle_add(self._image_capture_finish, sample)
        return gst.FlowReturn.OK

    def _image_capture_finish(self, sample: Any) -> bool:
        if self._image_timeout_id is not None:
            GLib.source_remove(self._image_timeout_id)
            self._image_timeout_id = None
        self._image_teardown()
        # Mid-close: still persist the captured frame so the shot isn't lost,
        # but skip the preview rebuild and widget updates that would touch the
        # destroyed window.
        if self._closing:
            if sample is not None:
                self._write_sample(sample)
            self._busy_capture = False
            return False
        # Kick the preview-restart idle FIRST, then hand the frame to a
        # worker. Both are needed: the idle only queues the rebuild, so
        # while the save was synchronous it still had to wait for the
        # ~530 ms rotate-and-re-encode to return before it could run.
        # Off the main loop the two genuinely overlap, and the preview
        # comes back roughly a rebuild's worth sooner.
        GLib.idle_add(self._start_pipeline)
        if sample is not None:
            _dlog("[muga.camera] image-capture: writing sample")
            self._write_sample_async(sample)
        else:
            self._show_toast(self._("No frame available"))
        self._show_capture_spinner(False)
        self._busy_capture = False
        self._shutter.set_sensitive(True)
        return False

    def _on_image_capture_timeout(self) -> bool:
        _dlog("[muga.camera] image-capture: TIMEOUT — no sample arrived in 15 s")
        self._image_timeout_id = None
        self._image_teardown()
        self._show_toast(self._("No frame available"))
        self._show_capture_spinner(False)
        self._busy_capture = False
        self._shutter.set_sensitive(True)
        GLib.idle_add(self._start_pipeline)
        return False

    def _image_capture_failed(self, reason: str) -> bool:
        _dlog(f"[muga.camera] image-capture: {reason}")
        self._image_teardown()
        if self._closing:
            self._busy_capture = False
            return False
        # Restore the 720p preview cap on the failure path too — the
        # vfsrc+jpegenc fallback may have swapped it for full-res; if
        # the swap stayed in effect, the next preview pipeline would
        # come up at native sensor resolution and crush phosh.
        if self._capture_saved_caps is not None and self._capsfilter is not None:
            try:
                self._capsfilter.set_property("caps", self._capture_saved_caps)
            except Exception:
                LOGGER.debug("caps restore after failure failed", exc_info=True)
        self._capture_saved_caps = None
        self._capture_min_width = 0
        self._show_toast(self._("Capture failed: %s") % reason)
        self._show_capture_spinner(False)
        self._busy_capture = False
        self._shutter.set_sensitive(True)
        GLib.idle_add(self._start_pipeline)
        return False

    def _image_teardown(self) -> None:
        self._remove_image_vf_probe()
        if self._image_capture_delay_id is not None:
            try:
                GLib.source_remove(self._image_capture_delay_id)
            except Exception:
                LOGGER.debug("camera cleanup/op failed", exc_info=True)
            self._image_capture_delay_id = None
        if self._image_bus is not None:
            try:
                self._image_bus.remove_signal_watch()
            except Exception:
                LOGGER.debug("camera cleanup/op failed", exc_info=True)
            self._image_bus = None
        if self._image_pipeline is not None:
            try:
                self._image_pipeline.set_state(self._Gst.State.NULL)
                self._image_pipeline.get_state(self._Gst.SECOND // 2)  # 500ms cap: HAL release is normally ms; don't freeze the UI for 2s
            except Exception:
                LOGGER.debug("camera cleanup/op failed", exc_info=True)
            self._image_pipeline = None
        self._image_src = None
        self._image_signal_id = None

    def _on_image_pipeline_error(self, _bus: Any, msg: Any) -> None:
        # Don't just log — route through _image_capture_failed so the
        # user gets feedback (toast, shutter re-armed, preview restored)
        # instead of staring at the spinner for the full 15 s timeout.
        # Bail if state was already torn down (timeout fired first).
        reason = "image-capture bus error"
        try:
            err, dbg = msg.parse_error()
            _dlog(f"[muga.camera] image-capture bus error: "
                f"{err.message if err else '?'} | {(dbg or '').strip()}")
            if err is not None and err.message:
                reason = err.message
        except Exception:
            LOGGER.debug("camera cleanup/op failed", exc_info=True)
        if self._image_pipeline is None:
            return
        GLib.idle_add(self._image_capture_failed, reason)

    # ------------------------------------------------------------------
    # Video recording (Halium)
    # ------------------------------------------------------------------


    # ------------------------------------------------------------------
    # Window chrome substitutes
    # ------------------------------------------------------------------

    def _on_key(self, _ctl: Gtk.EventControllerKey, keyval: int, _kc: int, _mods: Any) -> bool:
        if keyval == Gdk.KEY_Escape:
            if self._countdown_source is not None:
                self._cancel_countdown()
                return True
            self.close()
            return True
        if keyval in (Gdk.KEY_space, Gdk.KEY_Return):
            self._on_shutter()
            return True
        if keyval in (Gdk.KEY_g, Gdk.KEY_G):
            self._grid_button.set_active(not self._grid_button.get_active())
            return True
        return False

    def _show_toast(self, text: str, sticky: bool = False) -> None:
        self._toast.set_text(text)
        self._toast.set_visible(True)
        if self._toast_timer is not None:
            GLib.source_remove(self._toast_timer)
            self._toast_timer = None
        if not sticky:
            self._toast_timer = GLib.timeout_add_seconds(3, self._hide_toast)

    def _hide_toast(self) -> bool:
        self._toast.set_visible(False)
        self._toast_timer = None
        return False

    def _on_window_unmap(self, _win: Any) -> None:
        # Pipeline → PAUSED stops buffer-pool churn (the biggest single
        # battery cost while the window is hidden). We keep state alive
        # so re-mapping doesn't pay the full PIPELINE_STARTUP_MS again.
        if self._pipeline is not None:
            try:
                self._pipeline.set_state(self._Gst.State.PAUSED)
            except Exception:
                LOGGER.debug("pipeline pause on unmap failed", exc_info=True)
        # Orientation: the sensord 10 Hz stream and D-Bus subscription
        # serve no purpose while we aren't drawing.
        if self._orientation is not None:
            try:
                self._orientation.stop()
            except Exception:
                LOGGER.debug("orientation stop on unmap failed", exc_info=True)
        # No-sensor fallback: stop the ~60 Hz orientation tick while hidden.
        if self._orient_tick_id is not None:
            self.remove_tick_callback(self._orient_tick_id)
            self._orient_tick_id = None
        # GeoClue: stop the location subscription. Resume on map only
        # when the user-intent flag is still set.
        if self._geo is not None:
            try:
                self._geo.stop()
            except Exception:
                LOGGER.debug("geo stop on unmap failed", exc_info=True)
            self._geo = None

    def _on_window_map(self, _win: Any) -> None:
        # Counterpart to _on_window_unmap. Wakes the pipeline + sensors
        # back up. First-map skipped because the constructor already
        # spun everything up.
        if self._pipeline is not None:
            try:
                _, state, _ = self._pipeline.get_state(0)
                if state == self._Gst.State.PAUSED:
                    self._pipeline.set_state(self._Gst.State.PLAYING)
            except Exception:
                LOGGER.debug("pipeline resume on map failed", exc_info=True)
        if self._orientation is not None:
            try:
                self._orientation.start(on_change=self._on_orientation_changed)
            except Exception:
                LOGGER.debug("orientation restart on map failed", exc_info=True)
        elif self._orient_tick_id is None:
            # No-sensor fallback: resume the orientation tick we paused on unmap.
            self._orient_tick_id = self.add_tick_callback(self._on_orientation_tick)
        if self._geo_enabled and self._geo is None:
            self._try_start_geo_silent()

    def _on_close(self, _win: Any) -> bool:
        # Flag teardown first so any streaming-thread sample callback or
        # idle_add-deferred pipeline rebuild that fires during/after cleanup
        # bails out instead of touching destroyed widgets / re-opening the HAL.
        self._closing = True
        # Force the torch off — if the user closed the window mid-
        # recording with the light on, the kernel LED would keep
        # burning until the next reboot.
        set_torch_sysfs(False)
        # Tear down ALL pipelines: the main preview AND any transient
        # capture/record pipeline that might still be running. Without
        # the latter, closing the window mid-recording leaves a stray
        # droidcamsrc holding the HAL.
        self._stop_pipeline()
        try:
            self._image_teardown()
        except Exception:
            LOGGER.debug("image-pipeline teardown failed", exc_info=True)
        try:
            self._video_teardown()
        except Exception:
            LOGGER.debug("video-pipeline teardown failed", exc_info=True)
        # Frame-clock orientation tick (separate API from GLib sources below).
        if self._orient_tick_id is not None:
            try:
                self.remove_tick_callback(self._orient_tick_id)
            except Exception:
                LOGGER.debug("camera cleanup/op failed", exc_info=True)
            self._orient_tick_id = None
        # GLib sources.
        for src_attr in (
            "_toast_timer", "_countdown_source",
            "_focus_hide_source", "_record_dot_blink_id",
            "_swipe_hint_pulse_id", "_image_timeout_id",
            "_image_capture_delay_id", "_video_finalize_source",
        ):
            src_id = getattr(self, src_attr, None)
            if src_id is not None:
                try:
                    GLib.source_remove(src_id)
                except Exception:
                    LOGGER.debug("camera cleanup/op failed", exc_info=True)
                setattr(self, src_attr, None)
        # Flush any pending debounced settings write so values touched
        # within _PERSIST_DELAY_MS of close still make it to disk.
        if self._settings_persist_source is not None:
            try:
                GLib.source_remove(self._settings_persist_source)
            except Exception:
                LOGGER.debug("camera cleanup/op failed", exc_info=True)
            self._settings_persist_source = None
            self._persist_settings_flush()
        if self._geo is not None:
            try:
                self._geo.stop()
            except Exception:
                LOGGER.debug("camera cleanup/op failed", exc_info=True)
            self._geo = None
        if self._orientation is not None:
            try:
                self._orientation.stop()
            except Exception:
                LOGGER.debug("camera cleanup/op failed", exc_info=True)
            self._orientation = None
        return False
