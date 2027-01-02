"""Tests for the fullscreen photo/video viewer.

The navigation, zoom and gesture rules carry real decisions — a swipe has to
be told apart from a pinch and from a tap, browsing photos should not stop on
every video clip, and zoom has to anchor on the pinch centre rather than the
top-left. Those are pure logic and run headless.

The construction and item-switching tests build a real ViewerWindow (skipped
without a display, since GTK aborts rather than raises there).
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from tests.conftest import requires_display

viewer = pytest.importorskip("muga.viewer")

from muga.models import MediaItem  # noqa: E402


def _item(path="/x/a.jpg", name="a.jpg", media_type="image") -> MediaItem:
    return MediaItem(id=1, path=path, category="photos", media_type=media_type,
                     folder="/x", name=name, mtime=1.7e9, size=1, thumb_path=None)


# ---------------------------------------------------------------------------
# Stepping through the list
# ---------------------------------------------------------------------------

def _nav_win(items, index=0):
    return SimpleNamespace(items=items, index=index, show_item=MagicMock())


def test_step_advances_and_wraps() -> None:
    win = _nav_win([_item(name=f"{i}.jpg") for i in range(3)])
    viewer.ViewerWindow._step(win, 1)
    assert win.index == 1
    win.index = 2
    viewer.ViewerWindow._step(win, 1)
    assert win.index == 0, "did not wrap to the start"


def test_step_backwards_wraps() -> None:
    win = _nav_win([_item(name=f"{i}.jpg") for i in range(3)], index=0)
    viewer.ViewerWindow._step(win, -1)
    assert win.index == 2


def test_step_skips_videos_while_browsing_photos() -> None:
    """Browsing a holiday folder should not stop on every clip."""
    items = [_item(name="a.jpg"), _item(name="b.mp4", media_type="video"),
             _item(name="c.jpg")]
    win = _nav_win(items, index=0)
    viewer.ViewerWindow._step(win, 1)
    assert win.index == 2, "stopped on the video"


def test_step_does_not_skip_when_already_on_a_video() -> None:
    """Once the user opened a video, next/previous should walk clips too."""
    items = [_item(name="a.mp4", media_type="video"),
             _item(name="b.mp4", media_type="video"), _item(name="c.jpg")]
    win = _nav_win(items, index=0)
    viewer.ViewerWindow._step(win, 1)
    assert win.index == 1


def test_step_wraps_back_to_the_only_photo() -> None:
    """One photo among videos: the skip loop comes all the way round to it."""
    items = [_item(name="a.jpg"), _item(name="b.mp4", media_type="video")]
    win = _nav_win(items, index=0)
    viewer.ViewerWindow._step(win, 1)
    assert win.index == 0


def test_step_always_lands_somewhere_in_a_video_only_list() -> None:
    """All videos: skipping is off (the current item is a video too), so the
    step is an ordinary one and must not hang looking for a photo."""
    items = [_item(name=f"{i}.mp4", media_type="video") for i in range(4)]
    win = _nav_win(items, index=0)
    viewer.ViewerWindow._step(win, 1)
    assert win.index == 1
    win.show_item.assert_called_once()


def test_step_skip_loop_always_terminates() -> None:
    """Exhaustive check over every photo/video arrangement up to five items.

    Note this also shows _step's ``for ... else`` branch ("Only videos in the
    list — keep current item") is dead code: skipping is only enabled when the
    *current* item is a photo, which guarantees the loop finds at least that
    item again before it runs out. Harmless, but it is not a safety net.
    """
    import itertools

    for n in range(1, 6):
        for kinds in itertools.product(["image", "video"], repeat=n):
            items = [_item(name=f"{i}.x", media_type=k) for i, k in enumerate(kinds)]
            for start in range(n):
                for direction in (1, -1):
                    win = _nav_win(list(items), index=start)
                    viewer.ViewerWindow._step(win, direction)
                    assert 0 <= win.index < n


def test_step_on_an_empty_list_is_a_noop() -> None:
    win = _nav_win([])
    viewer.ViewerWindow._step(win, 1)
    win.show_item.assert_not_called()


def test_step_by_zero_is_the_current_item() -> None:
    win = _nav_win([_item(name=f"{i}.jpg") for i in range(3)], index=1)
    viewer.ViewerWindow._step(win, 0)
    assert win.index == 1


# ---------------------------------------------------------------------------
# Swipe navigation
# ---------------------------------------------------------------------------

def _gesture_win(**extra):
    defaults = dict(_panorama=None,
        zoom_scale=1.0, _zoom_committed=False, last_gesture_nav_at=0,
        _sensor_angle=0,
        previous=MagicMock(), next=MagicMock(),
    )
    defaults.update(extra)
    return SimpleNamespace(**defaults)


def test_swipe_left_goes_forward() -> None:
    win = _gesture_win()
    viewer.ViewerWindow._navigate_from_horizontal_motion(win, -200, 0)
    win.next.assert_called_once()


def test_a_drag_inside_a_sphere_looks_around() -> None:
    """In a 360° photo the fingers turn the view; browsing must not jump."""
    pano = SimpleNamespace(drag_started_at_edge=lambda: False, motion_active=lambda: True)
    win = _gesture_win(_panorama=pano)
    viewer.ViewerWindow._navigate_from_horizontal_motion(win, -200, 0)
    win.next.assert_not_called()


def test_a_drag_from_the_edge_of_a_sphere_turns_the_page() -> None:
    pano = SimpleNamespace(drag_started_at_edge=lambda: True, motion_active=lambda: True)
    win = _gesture_win(_panorama=pano)
    viewer.ViewerWindow._navigate_from_horizontal_motion(win, -200, 0)
    win.next.assert_called_once()


def test_swipe_right_goes_back() -> None:
    win = _gesture_win()
    viewer.ViewerWindow._navigate_from_horizontal_motion(win, 200, 0)
    win.previous.assert_called_once()


def test_swipe_is_ignored_while_zoomed_in() -> None:
    """Panning a zoomed photo must not flip to the next one."""
    win = _gesture_win(zoom_scale=2.0)
    viewer.ViewerWindow._navigate_from_horizontal_motion(win, -300, 0)
    win.next.assert_not_called()


def test_swipe_is_ignored_during_a_pinch() -> None:
    win = _gesture_win(_zoom_committed=True)
    viewer.ViewerWindow._navigate_from_horizontal_motion(win, -300, 0)
    win.next.assert_not_called()


def test_short_swipes_are_ignored() -> None:
    win = _gesture_win()
    viewer.ViewerWindow._navigate_from_horizontal_motion(win, -50, 0)
    win.next.assert_not_called()


def test_vertical_swipes_are_ignored() -> None:
    """A mostly-vertical drag is a scroll, not a page turn."""
    win = _gesture_win()
    viewer.ViewerWindow._navigate_from_horizontal_motion(win, -100, -200)
    win.next.assert_not_called()


def test_diagonal_swipe_needs_to_be_clearly_horizontal() -> None:
    win = _gesture_win()
    viewer.ViewerWindow._navigate_from_horizontal_motion(win, -200, -150)
    win.next.assert_not_called()
    viewer.ViewerWindow._navigate_from_horizontal_motion(win, -200, -50)
    win.next.assert_called_once()


def test_rapid_swipes_are_rate_limited() -> None:
    """A flick can emit both swipe and drag-end; without the guard one gesture
    skips two photos."""
    from gi.repository import GLib

    win = _gesture_win(last_gesture_nav_at=GLib.get_monotonic_time())
    viewer.ViewerWindow._navigate_from_horizontal_motion(win, -300, 0)
    win.next.assert_not_called()


def test_swipe_records_its_timestamp() -> None:
    win = _gesture_win()
    viewer.ViewerWindow._navigate_from_horizontal_motion(win, -300, 0)
    assert win.last_gesture_nav_at > 0


# ---------------------------------------------------------------------------
# Swipe navigation while the picture follows the device orientation
# ---------------------------------------------------------------------------
# The gesture controllers live on the stack, so their deltas are in window
# space, while RotatedContainer turns the picture inside that window. These
# pin the axes to what the *user* sees, whichever way the phone is held.

def _rotated(angle):
    win = _gesture_win(_sensor_angle=angle)
    return win, lambda x, y: viewer.ViewerWindow._navigate_from_horizontal_motion(win, x, y)


def test_left_up_landscape_swipes_along_the_users_horizon() -> None:
    """Held sideways at 90 degrees, the user's right is the window's down."""
    win, swipe = _rotated(90)
    swipe(0, 200)  # window: down -> view: right
    win.previous.assert_called_once()
    win.next.assert_not_called()


def test_left_up_landscape_swipe_the_other_way_goes_forward() -> None:
    win, swipe = _rotated(90)
    swipe(0, -200)
    win.next.assert_called_once()


def test_rotated_90_window_horizontal_is_no_longer_navigation() -> None:
    """What used to page turn is now a vertical drag for the user."""
    win, swipe = _rotated(90)
    swipe(-200, 0)
    win.next.assert_not_called()
    win.previous.assert_not_called()


def test_upside_down_swipes_are_mirrored() -> None:
    win, swipe = _rotated(180)
    swipe(-200, 0)  # window: left -> view: right
    win.previous.assert_called_once()


def test_right_up_landscape_swipes_along_the_users_horizon() -> None:
    win, swipe = _rotated(270)
    swipe(0, -200)  # window: up -> view: right
    win.previous.assert_called_once()


def test_right_up_landscape_swipe_the_other_way_goes_forward() -> None:
    win, swipe = _rotated(270)
    swipe(0, 200)
    win.next.assert_called_once()


def test_rotated_swipe_still_needs_to_clear_the_distance_threshold() -> None:
    win, swipe = _rotated(90)
    swipe(0, 50)
    win.previous.assert_not_called()


def test_rotated_swipe_still_needs_to_be_clearly_along_the_horizon() -> None:
    """Diagonals stay diagonals — the check just runs in view space now."""
    win, swipe = _rotated(90)
    swipe(-150, 200)  # view: (200, 150) -> not clearly horizontal
    win.previous.assert_not_called()


# ---------------------------------------------------------------------------
# Zoom
# ---------------------------------------------------------------------------

def _zoom_win(**extra):
    defaults = dict(_panorama=None, zoom_scale=1.0, zoom_start_scale=1.0,
                    zoom_view=None, zoom_scroller=None, _apply_zoom=MagicMock(),
                    _stop_zoom_animation=MagicMock())
    defaults.update(extra)
    return SimpleNamespace(**defaults)


@pytest.mark.parametrize(
    ("requested", "expected"),
    [(0.2, 1.0), (1.0, 1.0), (2.5, 2.5), (6.0, 6.0), (99.0, 6.0)],
)
def test_zoom_is_clamped(requested, expected) -> None:
    """Below 1 the photo would shrink inside the viewport; above 6 it is just
    a wall of pixels."""
    win = _zoom_win()
    viewer.ViewerWindow._set_zoom(win, requested)
    assert win.zoom_scale == expected


def test_reset_zoom_returns_to_fit() -> None:
    win = _zoom_win(zoom_scale=3.0, zoom_start_scale=3.0)
    viewer.ViewerWindow._reset_zoom(win)
    assert win.zoom_scale == 1.0
    assert win.zoom_start_scale == 1.0
    # A glide still under way would otherwise zoom straight back in.
    win._stop_zoom_animation.assert_called_once()


def test_pinch_below_one_percent_is_not_a_zoom() -> None:
    """Stray two-finger touches would otherwise nudge the zoom on every tap."""
    win = _zoom_win(_zoom_committed=False, _set_zoom=MagicMock(), _zoom_anchor=None)
    viewer.ViewerWindow._on_zoom_scale_changed(win, None, 1.005)
    win._set_zoom.assert_not_called()
    assert win._zoom_committed is False


def test_pinch_past_the_threshold_commits() -> None:
    win = _zoom_win(_zoom_committed=False, _set_zoom=MagicMock(), _zoom_anchor=None)
    viewer.ViewerWindow._on_zoom_scale_changed(win, None, 1.5)
    assert win._zoom_committed is True
    win._set_zoom.assert_called_once()


def test_pinch_is_damped() -> None:
    """Fingers spreading to twice their distance must not double the photo
    at once — with the fingers starting close together that is a leap."""
    win = _zoom_win(_zoom_committed=True, _set_zoom=MagicMock(), _zoom_anchor=None)
    viewer.ViewerWindow._on_zoom_scale_changed(win, None, 2.0)
    scale = win._set_zoom.call_args.args[0]
    assert 1.4 < scale < 1.8


def test_adjustment_focus_keeps_the_pinch_centre_still() -> None:
    """Zooming should magnify what is under the fingers, not the top-left."""
    adj = MagicMock()
    adj.get_lower.return_value = 0.0
    adj.get_upper.return_value = 2000.0
    adj.get_page_size.return_value = 500.0
    viewer.ViewerWindow._set_adjustment_for_focus(
        SimpleNamespace(), adj, content_pos=400, scale=2.0, focus_pos=300,
    )
    adj.set_value.assert_called_once_with(500.0)


def test_adjustment_focus_clamps_to_the_scrollable_range() -> None:
    adj = MagicMock()
    adj.get_lower.return_value = 0.0
    adj.get_upper.return_value = 1000.0
    adj.get_page_size.return_value = 400.0
    viewer.ViewerWindow._set_adjustment_for_focus(
        SimpleNamespace(), adj, content_pos=5000, scale=4.0, focus_pos=0,
    )
    adj.set_value.assert_called_once_with(600.0)   # upper - page_size

    adj.reset_mock()
    viewer.ViewerWindow._set_adjustment_for_focus(
        SimpleNamespace(), adj, content_pos=0, scale=1.0, focus_pos=900,
    )
    adj.set_value.assert_called_once_with(0.0)


def test_apply_zoom_leaves_the_natural_size_at_fit() -> None:
    view_widget = MagicMock()
    win = _zoom_win(zoom_scale=1.0, zoom_view=view_widget,
                    zoom_scroller=MagicMock(), _apply_zoom=None)
    viewer.ViewerWindow._apply_zoom(win)
    view_widget.set_size_request.assert_called_once_with(-1, -1)


def test_apply_zoom_scales_the_request() -> None:
    view_widget = MagicMock()
    scroller = MagicMock()
    scroller.get_width.return_value = 800
    scroller.get_height.return_value = 600
    win = _zoom_win(zoom_scale=2.0, zoom_view=view_widget, zoom_scroller=scroller,
                    _apply_zoom=None, get_width=lambda: 800, get_height=lambda: 600)
    win._zoom_base_size = lambda: viewer.ViewerWindow._zoom_base_size(win)
    viewer.ViewerWindow._apply_zoom(win)
    view_widget.set_size_request.assert_called_once_with(1600, 1200)


def test_apply_zoom_without_a_mounted_view() -> None:
    win = _zoom_win(zoom_view=None, zoom_scroller=None, _apply_zoom=None)
    viewer.ViewerWindow._apply_zoom(win)



# ---------------------------------------------------------------------------
# Zoom from the wheel and the keyboard
# ---------------------------------------------------------------------------

def _scroll_controller(ctrl: bool, touchpad: bool = False):
    from gi.repository import Gdk
    controller = MagicMock()
    controller.get_current_event_state.return_value = (
        Gdk.ModifierType.CONTROL_MASK if ctrl else Gdk.ModifierType(0)
    )
    controller.get_unit.return_value = (
        Gdk.ScrollUnit.SURFACE if touchpad else Gdk.ScrollUnit.WHEEL
    )
    return controller


def _wheel_win(**extra):
    defaults = dict(_panorama=None, _editor=None, _current_is_video=False, zoom_scale=1.0,
                    _pointer_x=100.0, _pointer_y=50.0, _zoom_towards=MagicMock(),
                    _glide_zoom=MagicMock())
    defaults.update(extra)
    return SimpleNamespace(**defaults)


def test_ctrl_wheel_up_zooms_in() -> None:
    win = _wheel_win()
    handled = viewer.ViewerWindow._on_scroll(win, _scroll_controller(True), 0.0, -1.0)
    assert handled is True
    factor, x, y = win._glide_zoom.call_args.args
    assert factor > 1.0, "wheel up did not magnify"
    assert (x, y) == (100.0, 50.0), "zoom ignored the pointer"


def test_ctrl_wheel_down_zooms_out() -> None:
    win = _wheel_win(zoom_scale=3.0)
    viewer.ViewerWindow._on_scroll(win, _scroll_controller(True), 0.0, 1.0)
    assert win._glide_zoom.call_args.args[0] < 1.0


def test_a_wheel_notch_is_a_gentle_step() -> None:
    win = _wheel_win()
    viewer.ViewerWindow._on_scroll(win, _scroll_controller(True), 0.0, -1.0)
    assert win._glide_zoom.call_args.args[0] <= 1.12


def test_touchpad_pixels_are_not_wheel_notches() -> None:
    """A touchpad sends a dozen surface pixels per event; read as notches
    that would fling the photo to the 6x clamp in one go."""
    win = _wheel_win()
    viewer.ViewerWindow._on_scroll(win, _scroll_controller(True, touchpad=True), 0.0, -12.0)
    win._glide_zoom.assert_not_called()
    scale, x, y = win._zoom_towards.call_args.args
    assert 1.0 < scale < 1.1
    assert (x, y) == (100.0, 50.0)


def test_plain_wheel_still_scrolls_the_zoomed_photo() -> None:
    """Without Ctrl the wheel belongs to the ScrolledWindow, so we pass."""
    win = _wheel_win(zoom_scale=3.0)
    handled = viewer.ViewerWindow._on_scroll(win, _scroll_controller(False), 0.0, -1.0)
    assert handled is False
    win._zoom_towards.assert_not_called()
    win._glide_zoom.assert_not_called()


def test_ctrl_wheel_is_ignored_on_videos_and_in_the_editor() -> None:
    for win in (_wheel_win(_current_is_video=True), _wheel_win(_editor=object())):
        assert viewer.ViewerWindow._on_scroll(win, _scroll_controller(True), 0.0, -1.0) is False
        win._glide_zoom.assert_not_called()


def _towards_win(scale=1.0, h=0.0, v=0.0):
    hadj, vadj = MagicMock(), MagicMock()
    hadj.get_value.return_value = h
    vadj.get_value.return_value = v
    scroller = MagicMock()
    scroller.get_hadjustment.return_value = hadj
    scroller.get_vadjustment.return_value = vadj
    scroller.get_width.return_value = 800
    scroller.get_height.return_value = 600
    win = SimpleNamespace(
        zoom_scale=scale, zoom_scroller=scroller, _set_zoom=MagicMock(),
        _anchor_zoom=MagicMock(),
    )
    win._zoom_focus = lambda *a: viewer.ViewerWindow._zoom_focus(win, *a)
    return win, scroller


def test_wheel_zoom_keeps_the_pointer_over_the_same_pixel() -> None:
    win, _ = _towards_win(scale=1.0)
    viewer.ViewerWindow._zoom_towards(win, 2.0, 400.0, 300.0)
    win._set_zoom.assert_called_once_with(2.0)
    win._anchor_zoom.assert_called_once_with(400.0, 300.0, 400.0, 300.0)


def test_keyboard_zoom_anchors_on_the_viewport_centre() -> None:
    """Without a pointer the centre of the photo is what the user is looking at."""
    win, _ = _towards_win(scale=1.0)
    viewer.ViewerWindow._zoom_towards(win, 2.0)
    _, _, focus_x, focus_y = win._anchor_zoom.call_args.args
    assert (focus_x, focus_y) == (400.0, 300.0)


class _Adjustment:
    """Just enough Gtk.Adjustment to watch the value get clamped."""

    def __init__(self, upper: float, page_size: float) -> None:
        self.value, self.lower, self.upper, self.page_size = 0.0, 0.0, upper, page_size

    def get_value(self): return self.value
    def get_lower(self): return self.lower
    def get_upper(self): return self.upper
    def get_page_size(self): return self.page_size
    def get_step_increment(self): return 1.0
    def get_page_increment(self): return 1.0

    def set_value(self, value):
        self.value = min(max(value, self.lower), self.upper - self.page_size)

    def configure(self, value, lower, upper, _step, _page, page_size):
        self.lower, self.upper, self.page_size = lower, upper, page_size
        self.set_value(value)


def _anchor_win(scale: float):
    hadj, vadj = _Adjustment(800.0, 800.0), _Adjustment(600.0, 600.0)
    scroller = MagicMock()
    scroller.get_hadjustment.return_value = hadj
    scroller.get_vadjustment.return_value = vadj
    win = SimpleNamespace(zoom_scale=scale, zoom_scroller=scroller,
                          _zoom_base_size=lambda: (800, 600))
    win._set_adjustment_for_focus = (
        lambda *a: viewer.ViewerWindow._set_adjustment_for_focus(win, *a))
    return win, hadj, vadj


def test_anchoring_lands_in_the_same_frame() -> None:
    """The layout pass has not grown the adjustments yet when the zoom
    step runs. Scrolling against the old range clamps to 0, and the photo
    would flash grown from its top-left corner before the idle pass fixes it."""
    win, hadj, vadj = _anchor_win(scale=2.0)
    with patch.object(viewer.GLib, "idle_add") as idle_add:
        viewer.ViewerWindow._anchor_zoom(win, 400.0, 300.0, 400.0, 300.0)
    idle_add.assert_called_once()
    assert (hadj.value, vadj.value) == (400.0, 300.0)
    assert (hadj.upper, vadj.upper) == (1600.0, 1200.0)


def test_a_stale_idle_anchor_leaves_a_newer_step_alone() -> None:
    win, hadj, _ = _anchor_win(scale=2.0)
    with patch.object(viewer.GLib, "idle_add") as idle_add:
        viewer.ViewerWindow._anchor_zoom(win, 400.0, 300.0, 400.0, 300.0)
    win.zoom_scale = 2.5
    hadj.value = 123.0
    idle_add.call_args.args[0]()
    assert hadj.value == 123.0


def test_zoom_towards_fit_skips_the_anchoring() -> None:
    """At fit there is nothing to scroll, so re-anchoring would only fight
    the ScrolledWindow."""
    win, hadj, vadj = _anchor_win(scale=1.0)
    with patch.object(viewer.GLib, "idle_add") as idle_add:
        viewer.ViewerWindow._anchor_zoom(win, 400.0, 300.0, 400.0, 300.0)
    idle_add.assert_not_called()
    assert (hadj.upper, vadj.upper) == (800.0, 600.0)


def _glide_win(scale=2.0, animation=None, target=1.0):
    hadj, vadj = MagicMock(), MagicMock()
    hadj.get_value.return_value = 0.0
    vadj.get_value.return_value = 0.0
    scroller = MagicMock()
    scroller.get_hadjustment.return_value = hadj
    scroller.get_vadjustment.return_value = vadj
    scroller.get_width.return_value = 800
    scroller.get_height.return_value = 600
    win = SimpleNamespace(
        zoom_scale=scale, zoom_scroller=scroller, stack=None,
        _zoom_animation=animation, _zoom_animation_target=target,
        _set_zoom=MagicMock(), _anchor_zoom=MagicMock(),
        _on_zoom_animation_done=MagicMock(),
    )
    win._zoom_focus = lambda *a: viewer.ViewerWindow._zoom_focus(win, *a)
    win._stop_zoom_animation = lambda: viewer.ViewerWindow._stop_zoom_animation(win)
    return win


def _glide(win, factor):
    """Run _glide_zoom and hand back the per-frame callback it animates."""
    with patch.object(viewer.Adw, "TimedAnimation") as timed, \
            patch.object(viewer.Adw, "CallbackAnimationTarget") as target:
        viewer.ViewerWindow._glide_zoom(win, factor)
    timed.new.return_value.play.assert_called_once()
    return target.new.call_args.args[0]


def test_glide_eases_from_the_current_scale_to_the_target() -> None:
    win = _glide_win(scale=2.0)
    step = _glide(win, 1.5)
    assert win._zoom_animation_target == pytest.approx(3.0)
    step(0.0)
    assert win._set_zoom.call_args.args[0] == pytest.approx(2.0)
    step(1.0)
    assert win._set_zoom.call_args.args[0] == pytest.approx(3.0)
    # Scroll at 0 and 2x: the viewport centre shows fit-size point (200, 150).
    win._anchor_zoom.assert_called_with(200.0, 150.0, 400.0, 300.0)


def test_glide_steps_build_on_a_running_glide() -> None:
    """Three quick wheel notches should land three notches in, not one
    notch past wherever the second glide happened to be."""
    running = MagicMock()
    win = _glide_win(scale=2.2, animation=running, target=2.5)
    step = _glide(win, 1.2)
    running.pause.assert_called_once()
    running.reset.assert_not_called()
    step(1.0)
    assert win._set_zoom.call_args.args[0] == pytest.approx(3.0)


def test_glide_stays_inside_the_clamp() -> None:
    win = _glide_win(scale=5.8)
    step = _glide(win, 2.0)
    step(1.0)
    assert win._set_zoom.call_args.args[0] == pytest.approx(6.0)


def test_zoom_towards_without_a_mounted_scroller() -> None:
    win = SimpleNamespace(zoom_scale=1.0, zoom_scroller=None, _set_zoom=MagicMock())
    viewer.ViewerWindow._zoom_towards(win, 2.0, 10.0, 10.0)
    win._set_zoom.assert_called_once_with(2.0)


# ---------------------------------------------------------------------------
# Tap handling
# ---------------------------------------------------------------------------

def _tap_win(**extra):
    defaults = dict(_panorama=None,
        _zoom_committed=False, _click_press_x=100.0, _click_press_y=100.0,
        _chrome_visible=True, _current_is_video=False,
        _set_chrome_visible=MagicMock(), _reset_zoom=MagicMock(),
    )
    defaults.update(extra)
    return SimpleNamespace(**defaults)


def test_single_tap_toggles_the_chrome() -> None:
    win = _tap_win(_chrome_visible=True)
    viewer.ViewerWindow._on_viewer_pressed(win, None, 1, 100.0, 100.0)
    win._set_chrome_visible.assert_called_once_with(False)


def test_double_tap_resets_the_zoom() -> None:
    win = _tap_win()
    viewer.ViewerWindow._on_viewer_pressed(win, None, 2, 100.0, 100.0)
    win._reset_zoom.assert_called_once()


def test_double_tap_on_a_video_does_not_reset_zoom() -> None:
    win = _tap_win(_current_is_video=True)
    viewer.ViewerWindow._on_viewer_pressed(win, None, 2, 100.0, 100.0)
    win._reset_zoom.assert_not_called()


def test_a_drag_is_not_a_tap() -> None:
    """Anything past ~12 px is a swipe; toggling the chrome on it makes the
    overlay flicker during every navigation."""
    win = _tap_win()
    viewer.ViewerWindow._on_viewer_pressed(win, None, 1, 200.0, 100.0)
    win._set_chrome_visible.assert_not_called()


def test_a_pinch_is_not_a_tap() -> None:
    win = _tap_win(_zoom_committed=True)
    viewer.ViewerWindow._on_viewer_pressed(win, None, 1, 100.0, 100.0)
    win._set_chrome_visible.assert_not_called()


def test_press_begin_records_the_origin() -> None:
    win = SimpleNamespace()
    viewer.ViewerWindow._on_viewer_press_begin(win, None, 1, 42.0, 24.0)
    assert (win._click_press_x, win._click_press_y) == (42.0, 24.0)


# ---------------------------------------------------------------------------
# Rotation bookkeeping
# ---------------------------------------------------------------------------

@requires_display
def test_rotate_by_step_accumulates_modulo_360() -> None:
    """Builds a real spinner into the stack, so it needs a display."""
    win = SimpleNamespace(
        _current_display_path="/x/a.jpg", _rotation=270,
        stack=MagicMock(), _reset_zoom=MagicMock(),
        zoom_view=None, zoom_scroller=None, _sensor_rotator=None,
        _rotate_worker=MagicMock(),
    )
    win.stack.get_first_child.return_value = None
    with patch.object(viewer.threading, "Thread") as thread:
        viewer.ViewerWindow._rotate_by_step(win, 1)
    assert win._rotation == 0, "270 + 90 must wrap to 0, not 360"
    thread.assert_called_once()


def test_rotate_by_step_needs_a_displayed_image() -> None:
    win = SimpleNamespace(_current_display_path=None, _rotation=0)
    viewer.ViewerWindow._rotate_by_step(win, 1)
    assert win._rotation == 0


def test_rotate_by_zero_steps_is_a_noop() -> None:
    win = SimpleNamespace(_current_display_path="/x/a.jpg", _rotation=90)
    viewer.ViewerWindow._rotate_by_step(win, 0)
    assert win._rotation == 90


# ---------------------------------------------------------------------------
# Real viewer window
# ---------------------------------------------------------------------------

@pytest.fixture
def viewer_window(tmp_path, gallery_window):
    from PIL import Image

    parent = gallery_window
    made = []

    def _make(count=3):
        items = []
        for i in range(count):
            path = tmp_path / f"photo{i}.jpg"
            Image.new("RGB", (120, 90), (i * 20, 40, 60)).save(path)
            items.append(MediaItem(
                id=i, path=str(path), category="photos", media_type="image",
                folder=str(tmp_path), name=path.name, mtime=1.7e9 - i,
                size=path.stat().st_size, thumb_path=None,
            ))
        win = viewer.ViewerWindow(parent, items, 0, "")
        made.append(win)
        return win

    yield _make

    for win in made:
        win._closing = True


@requires_display
def test_viewer_builds(viewer_window) -> None:
    win = viewer_window()
    assert win.index == 0
    assert len(win.items) == 3
    assert win.zoom_scale == 1.0


@requires_display
def test_a_new_viewer_is_not_focused_on_delete(viewer_window) -> None:
    """GTK would focus the first button, and that one deletes the photo."""
    win = viewer_window()
    assert win.get_focus() is win.close_button
    win._hide_focus_ring()
    assert win.get_focus_visible() is False


@requires_display
def test_wheel_zoom_runs_ahead_of_the_scrolled_window(viewer_window) -> None:
    """In the bubble phase the ScrolledWindow would eat the wheel event as
    soon as the photo is zoomed in, and Ctrl + wheel would stop working."""
    from gi.repository import Gtk

    win = viewer_window()
    assert win.scroll_controller.get_propagation_phase() == Gtk.PropagationPhase.CAPTURE
    win._set_view_gestures_enabled(False)
    assert win.scroll_controller.get_propagation_phase() == Gtk.PropagationPhase.NONE


@requires_display
def test_viewer_shows_the_filename(viewer_window) -> None:
    win = viewer_window()
    win._update_filename_label(win.items[0])
    assert "photo0.jpg" in win.filename_label.get_text()


@requires_display
def test_viewer_navigation_moves_through_the_list(viewer_window) -> None:
    win = viewer_window()
    win._do_next()
    assert win.index == 1
    win._do_previous()
    assert win.index == 0


@requires_display
def test_viewer_rotation_resets_on_item_change(viewer_window) -> None:
    """An unsaved rotation belongs to the photo it was made on."""
    win = viewer_window()
    win._rotation = 90
    win.index = 1
    win.show_item()
    assert win._rotation == 0


# ---------------------------------------------------------------------------
# EXIF read-out for the info panel
# ---------------------------------------------------------------------------

def _photo_with_exif(tmp_path: Path, tags: dict | None = None, gps: dict | None = None) -> str:
    """Write a JPEG carrying *tags* in the 0th IFD and *gps* in the GPS IFD."""
    PILImage = pytest.importorskip("PIL.Image")
    exif = PILImage.Exif()
    for tag, value in (tags or {}).items():
        exif[tag] = value
    if gps:
        exif.get_ifd(0x8825).update(gps)
    path = tmp_path / "shot.jpg"
    PILImage.new("RGB", (40, 30), (9, 9, 9)).save(path, exif=exif.tobytes())
    return str(path)


def _dms(value: float):
    from PIL.TiffImagePlugin import IFDRational

    deg = int(value)
    minutes = int((value - deg) * 60)
    seconds = (value - deg - minutes / 60) * 3600
    return (IFDRational(deg, 1), IFDRational(minutes, 1),
            IFDRational(int(seconds * 10000), 10000))


def test_exif_readout_combines_make_and_model(tmp_path: Path) -> None:
    path = _photo_with_exif(tmp_path, {271: "Canon", 272: "EOS R5"})
    assert viewer._extract_exif(path)["Camera"] == "Canon EOS R5"


def test_exif_readout_with_only_a_model(tmp_path: Path) -> None:
    path = _photo_with_exif(tmp_path, {272: "Pixel 8"})
    assert viewer._extract_exif(path)["Camera"] == "Pixel 8"


def test_exif_readout_with_only_a_make(tmp_path: Path) -> None:
    path = _photo_with_exif(tmp_path, {271: "Muga"})
    assert viewer._extract_exif(path)["Camera"] == "Muga"


def test_exif_readout_strips_padding(tmp_path: Path) -> None:
    """Cameras routinely pad these fields with spaces or NULs."""
    path = _photo_with_exif(tmp_path, {271: "  Canon  ", 272: " EOS  "})
    assert viewer._extract_exif(path)["Camera"] == "Canon EOS"


def test_exif_readout_of_a_photo_without_tags(tmp_path: Path) -> None:
    PILImage = pytest.importorskip("PIL.Image")
    path = tmp_path / "bare.jpg"
    PILImage.new("RGB", (10, 10)).save(path)
    assert viewer._extract_exif(str(path)) == {}


def test_exif_readout_converts_gps_to_decimal(tmp_path: Path) -> None:
    path = _photo_with_exif(tmp_path, gps={1: "N", 2: _dms(52.5200), 3: "E", 4: _dms(13.4050)})
    gps = viewer._extract_exif(path)["GPS"]
    lat, lon = (float(part) for part in gps.split(","))
    assert lat == pytest.approx(52.52, abs=0.001)
    assert lon == pytest.approx(13.405, abs=0.001)


def test_exif_readout_signs_southern_and_western_coordinates(tmp_path: Path) -> None:
    path = _photo_with_exif(tmp_path, gps={1: "S", 2: _dms(33.8688), 3: "W", 4: _dms(151.2093)})
    lat, lon = (float(p) for p in viewer._extract_exif(path)["GPS"].split(","))
    assert lat < 0 and lon < 0


def test_exif_readout_skips_a_half_written_gps_block(tmp_path: Path) -> None:
    """Latitude without longitude is not a position."""
    path = _photo_with_exif(tmp_path, gps={1: "N", 2: _dms(52.52)})
    assert "GPS" not in viewer._extract_exif(path)


def test_exif_readout_survives_a_truncated_gps_triple(tmp_path: Path) -> None:
    """Degrees and minutes but no seconds — the shape a partially written or
    truncated GPS block actually has. The camera name must survive it."""
    from PIL.TiffImagePlugin import IFDRational

    two_of_three = (IFDRational(52, 1), IFDRational(31, 1))
    path = _photo_with_exif(tmp_path, {272: "TestCam"},
                            gps={1: "N", 2: two_of_three, 3: "E", 4: two_of_three})
    result = viewer._extract_exif(path)
    assert result.get("Camera") == "TestCam", "the camera name went down with the GPS"
    assert "GPS" not in result


def test_exif_readout_survives_a_zero_denominator(tmp_path: Path) -> None:
    """A 0/0 rational is what some cameras write for "no fix"."""
    from PIL.TiffImagePlugin import IFDRational

    broken = (IFDRational(52, 1), IFDRational(31, 1), IFDRational(1, 0))
    path = _photo_with_exif(tmp_path, {272: "TestCam"},
                            gps={1: "N", 2: broken, 3: "E", 4: broken})
    result = viewer._extract_exif(path)
    assert result.get("Camera") == "TestCam"


def test_exif_readout_of_a_missing_file(tmp_path: Path) -> None:
    assert viewer._extract_exif(str(tmp_path / "gone.jpg")) == {}


def test_exif_readout_of_a_non_image(tmp_path: Path) -> None:
    path = tmp_path / "notes.txt"
    path.write_text("hello")
    assert viewer._extract_exif(str(path)) == {}


# ---------------------------------------------------------------------------
# Keyboard
# ---------------------------------------------------------------------------

def _key_win(**extra):
    from gi.repository import Gdk

    defaults = dict(_panorama=None,
        _editor=None, previous=MagicMock(), next=MagicMock(),
        _toggle_fullscreen=MagicMock(), close=MagicMock(),
        _exit_edit_mode=MagicMock(), _on_editor_undo=MagicMock(),
        _on_editor_redo=MagicMock(), _current_is_video=False,
        zoom_scale=2.0, _glide_zoom=MagicMock(), _reset_zoom=MagicMock(),
        props=SimpleNamespace(fullscreened=False),
    )
    defaults.update(extra)
    return SimpleNamespace(**defaults), Gdk


@pytest.mark.parametrize("key", ["KEY_Left", "KEY_Up"])
def test_key_goes_back(key) -> None:
    win, Gdk = _key_win()
    assert viewer.ViewerWindow._on_key(win, None, getattr(Gdk, key), 0, 0) is True
    win.previous.assert_called_once()


@pytest.mark.parametrize("key", ["KEY_Right", "KEY_Down", "KEY_space"])
def test_key_goes_forward(key) -> None:
    win, Gdk = _key_win()
    assert viewer.ViewerWindow._on_key(win, None, getattr(Gdk, key), 0, 0) is True
    win.next.assert_called_once()


def test_an_edge_swipe_on_a_sphere_ignores_the_sensor_rotation() -> None:
    """A sphere that follows the phone is never turned by the viewer, so the
    swipe is read in window space even with the phone held sideways."""
    pano = SimpleNamespace(drag_started_at_edge=lambda: True, motion_active=lambda: True)
    win = _gesture_win(_panorama=pano, _sensor_angle=90)
    viewer.ViewerWindow._navigate_from_horizontal_motion(win, -200, 0)
    win.next.assert_called_once()


def test_ctrl_plus_zooms_a_sphere() -> None:
    pano = MagicMock()
    win, Gdk = _key_win(_panorama=pano)
    assert viewer.ViewerWindow._on_key(win, None, Gdk.KEY_plus, 0, Gdk.ModifierType.CONTROL_MASK) is True
    assert pano.zoom_by.call_args.args[0] > 1.0
    win._glide_zoom.assert_not_called()


def test_f11_toggles_fullscreen() -> None:
    win, Gdk = _key_win()
    viewer.ViewerWindow._on_key(win, None, Gdk.KEY_F11, 0, 0)
    win._toggle_fullscreen.assert_called_once()


def test_escape_leaves_fullscreen_before_closing() -> None:
    """Otherwise a fullscreen viewer closes the window on the first Escape and
    the user loses their place."""
    win, Gdk = _key_win(props=SimpleNamespace(fullscreened=True))
    viewer.ViewerWindow._on_key(win, None, Gdk.KEY_Escape, 0, 0)
    win._toggle_fullscreen.assert_called_once()
    win.close.assert_not_called()


def test_escape_closes_a_windowed_viewer() -> None:
    win, Gdk = _key_win()
    viewer.ViewerWindow._on_key(win, None, Gdk.KEY_Escape, 0, 0)
    win.close.assert_called_once()


def test_unhandled_keys_pass_through() -> None:
    win, Gdk = _key_win()
    assert viewer.ViewerWindow._on_key(win, None, Gdk.KEY_a, 0, 0) is False


def test_escape_leaves_edit_mode_first() -> None:
    win, Gdk = _key_win(_editor=MagicMock())
    assert viewer.ViewerWindow._on_key(win, None, Gdk.KEY_Escape, 0, 0) is True
    win._exit_edit_mode.assert_called_once()
    win.close.assert_not_called()


def test_navigation_keys_are_inert_in_edit_mode() -> None:
    """Arrow keys belong to the editor's own widgets while it is open."""
    win, Gdk = _key_win(_editor=MagicMock())
    assert viewer.ViewerWindow._on_key(win, None, Gdk.KEY_Right, 0, 0) is False
    win.next.assert_not_called()


def test_ctrl_z_undoes_in_the_editor() -> None:
    win, Gdk = _key_win(_editor=MagicMock())
    viewer.ViewerWindow._on_key(win, None, Gdk.KEY_z, 0, Gdk.ModifierType.CONTROL_MASK)
    win._on_editor_undo.assert_called_once()


def test_ctrl_shift_z_redoes() -> None:
    """GIMP/Inkscape convention, deliberately not the desktop default — the
    shortcut should not change with the desktop."""
    win, Gdk = _key_win(_editor=MagicMock())
    mods = Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.SHIFT_MASK
    viewer.ViewerWindow._on_key(win, None, Gdk.KEY_Z, 0, mods)
    win._on_editor_redo.assert_called_once()
    win._on_editor_undo.assert_not_called()


def test_ctrl_y_also_redoes() -> None:
    win, Gdk = _key_win(_editor=MagicMock())
    viewer.ViewerWindow._on_key(win, None, Gdk.KEY_y, 0, Gdk.ModifierType.CONTROL_MASK)
    win._on_editor_redo.assert_called_once()


def test_plain_z_is_not_an_undo() -> None:
    win, Gdk = _key_win(_editor=MagicMock())
    assert viewer.ViewerWindow._on_key(win, None, Gdk.KEY_z, 0, 0) is False
    win._on_editor_undo.assert_not_called()


@pytest.mark.parametrize("key", ["KEY_plus", "KEY_equal", "KEY_KP_Add", "KEY_ZoomIn"])
def test_ctrl_plus_zooms_in(key) -> None:
    """KEY_equal covers the layouts where + sits behind Shift."""
    win, Gdk = _key_win()
    handled = viewer.ViewerWindow._on_key(
        win, None, getattr(Gdk, key), 0, Gdk.ModifierType.CONTROL_MASK)
    assert handled is True
    assert win._glide_zoom.call_args.args[0] > 1.0


@pytest.mark.parametrize("key", ["KEY_minus", "KEY_KP_Subtract", "KEY_ZoomOut"])
def test_ctrl_minus_zooms_out(key) -> None:
    win, Gdk = _key_win()
    handled = viewer.ViewerWindow._on_key(
        win, None, getattr(Gdk, key), 0, Gdk.ModifierType.CONTROL_MASK)
    assert handled is True
    assert win._glide_zoom.call_args.args[0] < 1.0


def test_ctrl_zero_returns_to_fit() -> None:
    win, Gdk = _key_win()
    assert viewer.ViewerWindow._on_key(
        win, None, Gdk.KEY_0, 0, Gdk.ModifierType.CONTROL_MASK) is True
    win._reset_zoom.assert_called_once()


def test_ctrl_zoom_keys_do_nothing_on_a_video() -> None:
    win, Gdk = _key_win(_current_is_video=True)
    viewer.ViewerWindow._on_key(
        win, None, Gdk.KEY_plus, 0, Gdk.ModifierType.CONTROL_MASK)
    win._glide_zoom.assert_not_called()


def test_plain_minus_is_not_a_zoom() -> None:
    """Zoom is a deliberate Ctrl chord, like in every other viewer."""
    win, Gdk = _key_win()
    assert viewer.ViewerWindow._on_key(win, None, Gdk.KEY_minus, 0, 0) is False
    win._glide_zoom.assert_not_called()


# ---------------------------------------------------------------------------
# Item switching in a real viewer
# ---------------------------------------------------------------------------

@requires_display
def test_show_item_decodes_and_mounts_the_photo(viewer_window, pump) -> None:
    """The decode runs on a worker and lands through idle_add, so nothing is
    on screen until the loop turns."""
    win = viewer_window()
    win.show_item()
    pump()
    assert win.stack.get_first_child() is not None
    assert win._current_display_path == win.items[0].path


@requires_display
def test_show_item_discards_a_stale_decode(viewer_window, pump) -> None:
    """Swiping fast means the previous item's decode lands after the new one
    was requested; without the token it would paint over the new photo."""
    win = viewer_window()
    win.show_item()
    first_token = win._show_token
    win.index = 1
    win.show_item()
    pump()
    assert win._show_token > first_token
    assert win._current_display_path == win.items[1].path


@requires_display
def test_show_item_resets_the_view_state(viewer_window, pump) -> None:
    win = viewer_window()
    win.zoom_scale = 3.0
    win._rotation = 90
    win.index = 1
    win.show_item()
    pump()
    assert win.zoom_scale == 1.0
    assert win._rotation == 0


@requires_display
def test_show_item_enables_the_photo_actions(viewer_window, pump) -> None:
    win = viewer_window()
    win.show_item()
    pump()
    assert win.delete_button.get_visible() is True
    assert win.rotate_button.get_visible() is True


@requires_display
def test_a_photo_can_be_shared_from_the_viewer(viewer_window, pump) -> None:
    """Share sits at the top left, right of Info, and opens the gallery's
    share dialog for the photo on screen."""
    win = viewer_window()
    win.show_item()
    pump()

    assert win.share_button.get_visible() is True
    assert win.info_button.get_next_sibling() is win.share_button

    with patch.object(win.parent_window, "open_share_dialog") as share:
        win.share_button.emit("clicked")
    share.assert_called_once_with([win.items[0].path])


@requires_display
def test_a_video_has_no_share_button(viewer_window, pump) -> None:
    win = viewer_window()
    win.items[0] = MediaItem(
        id=99, path="/nowhere/clip.mp4", category="videos", media_type="video",
        folder="/nowhere", name="clip.mp4", mtime=1.7e9, size=0, thumb_path=None,
    )
    win.show_item()
    pump()

    assert win.info_button.get_visible() is True
    assert win.share_button.get_visible() is False


@requires_display
def test_the_slideshow_can_be_started_from_a_photo(viewer_window, pump) -> None:
    win = viewer_window()
    win.show_item()
    pump()

    assert win.slideshow_button.get_visible() is True
    win.slideshow_button.emit("clicked")
    assert win._slideshow_active is True
    win._stop_slideshow()


@requires_display
def test_a_single_photo_has_no_slideshow(viewer_window, pump) -> None:
    win = viewer_window(count=1)
    win.show_item()
    pump()

    assert win.slideshow_button.get_visible() is False


@requires_display
def test_a_running_slideshow_can_be_stopped_on_a_video(viewer_window, pump) -> None:
    """Swiped onto a video by hand, the button must not vanish mid-show."""
    win = viewer_window()
    win.items[1] = MediaItem(
        id=99, path="/nowhere/clip.mp4", category="videos", media_type="video",
        folder="/nowhere", name="clip.mp4", mtime=1.7e9, size=0, thumb_path=None,
    )
    win._start_slideshow()
    win.index = 1
    win.show_item()
    pump()
    assert win.slideshow_button.get_visible() is True

    win._stop_slideshow()
    assert win.slideshow_button.get_visible() is False


@requires_display
def test_edit_mode_hides_the_slideshow(viewer_window, pump) -> None:
    win = viewer_window()
    win.show_item()
    pump()
    win._enter_edit_mode()
    pump()
    assert win.slideshow_button.get_visible() is False
    win._exit_edit_mode()
    pump()
    assert win.slideshow_button.get_visible() is True


def test_a_nextcloud_photo_is_shared_from_its_downloaded_copy() -> None:
    """open_share_dialog drops nextcloud:// paths — it would do nothing."""
    parent = MagicMock()
    win = SimpleNamespace(
        items=[SimpleNamespace(path="nextcloud://Photos/a.jpg")], index=0,
        _current_display_path="/cache/muga/nc/a.jpg", parent_window=parent,
    )
    viewer.ViewerWindow._on_share_clicked(win, None)
    parent.open_share_dialog.assert_called_once_with(["/cache/muga/nc/a.jpg"])


@requires_display
def test_show_item_keeps_the_chrome_choice_across_navigation(viewer_window, pump) -> None:
    """Otherwise the header and pills snap back into view on every swipe."""
    win = viewer_window()
    win._set_chrome_visible(False)
    win.index = 1
    win.show_item()
    pump()
    assert win._chrome_visible is False


@requires_display
def test_show_item_hides_photo_actions_for_a_video(viewer_window, pump, tmp_path) -> None:
    win = viewer_window()
    video = dataclasses_replace_media_type(win.items[0], "video")
    win.items = [video]
    win.index = 0
    win.show_item()
    pump()
    assert win._current_is_video is True
    assert win.rotate_button.get_visible() is False


def dataclasses_replace_media_type(item, media_type):
    import dataclasses

    return dataclasses.replace(item, media_type=media_type)


@requires_display
def test_viewer_blocks_a_nextcloud_item_while_disconnected(viewer_window, pump) -> None:
    """Opening an NC photo with the session off must explain itself rather
    than spin on a download that cannot happen."""
    import dataclasses

    win = viewer_window()
    nc_item = dataclasses.replace(win.items[0], path="nextcloud://Photos/a.jpg")
    win.items = [nc_item]
    win.index = 0
    with patch.object(type(win.parent_window), "is_nc_active", return_value=False):
        win.show_item()
    pump()
    assert win.stack.get_first_child() is not None


@requires_display
def test_rotated_pixbuf_is_ignored_after_close(viewer_window, pump) -> None:
    """The rotate worker can land after the window went away."""
    win = viewer_window()
    win._closing = True
    win._show_rotated_pixbuf(None)   # must not touch the torn-down stack


# ---------------------------------------------------------------------------
# EXIF cache
# ---------------------------------------------------------------------------

def _cache_win(cached=None, **extra):
    database = MagicMock()
    database.get_exif_data.return_value = cached
    parent = SimpleNamespace(database=database, _=lambda s: s)
    return SimpleNamespace(parent_window=parent, **extra), database


def test_exif_cache_hit_avoids_parsing() -> None:
    """Parsing is the expensive half; a hit must not touch the file at all."""
    win, database = _cache_win(cached='{"Camera": "TestCam"}')
    assert viewer.ViewerWindow._get_cached_exif_only(win, _item()) == {"Camera": "TestCam"}
    database.get_exif_data.assert_called_once()


def test_exif_cache_miss_is_reported_as_none() -> None:
    """None means "decide for yourself whether to parse", which is not the
    same as an empty dict ("parsed, nothing found")."""
    win, _ = _cache_win(cached=None)
    assert viewer.ViewerWindow._get_cached_exif_only(win, _item()) is None
    win2, _ = _cache_win(cached="")
    assert viewer.ViewerWindow._get_cached_exif_only(win2, _item()) is None


def test_exif_cache_survives_a_corrupt_entry() -> None:
    win, _ = _cache_win(cached="{not json")
    assert viewer.ViewerWindow._get_cached_exif_only(win, _item()) is None


def test_exif_parse_persists_what_it_found(tmp_path: Path) -> None:
    path = _photo_with_exif(tmp_path, {272: "TestCam"})
    win, database = _cache_win()
    item = _item(path=path)

    result = viewer.ViewerWindow._parse_and_cache_exif(win, item)

    assert result["Camera"] == "TestCam"
    database.set_exif_data.assert_called_once()
    assert "TestCam" in database.set_exif_data.call_args[0][1]
    database.commit.assert_called_once()


def test_exif_parse_does_not_cache_an_empty_result(tmp_path: Path) -> None:
    """A photo without EXIF would otherwise write an empty row and the miss
    would be indistinguishable from a hit."""
    PILImage = pytest.importorskip("PIL.Image")
    path = tmp_path / "bare.jpg"
    PILImage.new("RGB", (10, 10)).save(path)
    win, database = _cache_win()

    assert viewer.ViewerWindow._parse_and_cache_exif(win, _item(path=str(path))) == {}
    database.set_exif_data.assert_not_called()


def test_exif_parse_returns_its_result_when_caching_fails(tmp_path: Path) -> None:
    path = _photo_with_exif(tmp_path, {272: "TestCam"})
    win, database = _cache_win()
    database.set_exif_data.side_effect = RuntimeError("database is locked")
    result = viewer.ViewerWindow._parse_and_cache_exif(win, _item(path=path))
    assert result["Camera"] == "TestCam"


# ---------------------------------------------------------------------------
# Deleting the current item
# ---------------------------------------------------------------------------

def _trashed():
    """Stand in for Gio.File.trash.

    tmpfs has no trash directory, so the real call raises and the method
    returns early — these tests are about what happens to the list and the
    index afterwards, not about GIO's trash implementation.
    """
    from gi.repository import Gio

    return patch.object(Gio.File, "trash", return_value=True)


@requires_display
def test_delete_removes_the_item_and_moves_on(viewer_window, pump) -> None:
    win = viewer_window(count=3)
    win.show_item()
    pump()
    doomed = win.items[0].path

    with _trashed(), patch.object(type(win.parent_window), "refresh"):
        win._delete_current_item()
    pump()

    assert len(win.items) == 2
    assert doomed not in [i.path for i in win.items]


@requires_display
def test_delete_drops_every_index_row_for_the_path(viewer_window, pump) -> None:
    """Overview and Videos can hold a row for the same path under another
    category, so the delete is deliberately category-agnostic — a scoped one
    left the tile behind."""
    win = viewer_window(count=2)
    win.show_item()
    pump()
    doomed = win.items[0].path
    with _trashed(), patch.object(type(win.parent_window), "refresh"), \
         patch.object(type(win.parent_window.database), "delete_path") as delete:
        win._delete_current_item()
    delete.assert_called_once_with(doomed)


@requires_display
def test_delete_of_the_last_item_closes_the_viewer(viewer_window, pump) -> None:
    win = viewer_window(count=1)
    win.show_item()
    pump()
    with _trashed(), patch.object(type(win.parent_window), "refresh"), \
         patch.object(type(win), "close") as close:
        win._delete_current_item()
    close.assert_called_once()


@requires_display
def test_delete_clamps_the_index_at_the_end(viewer_window, pump) -> None:
    """Deleting the last photo has to step back, not off the end."""
    win = viewer_window(count=3)
    win.index = 2
    win.show_item()
    pump()
    with _trashed(), patch.object(type(win.parent_window), "refresh"):
        win._delete_current_item()
    pump()
    assert win.index == 1


@requires_display
def test_delete_on_an_empty_list_closes(viewer_window) -> None:
    win = viewer_window(count=1)
    win.items = []
    with patch.object(type(win), "close") as close:
        win._delete_current_item()
    close.assert_called_once()


@requires_display
def test_delete_reports_a_failure_and_keeps_the_item(viewer_window, pump) -> None:
    from gi.repository import Gio, GLib

    win = viewer_window(count=2)
    win.show_item()
    pump()
    before = len(win.items)
    with patch.object(Gio.File, "trash", side_effect=GLib.Error("read-only fs")), \
         patch.object(type(win.parent_window), "_set_status") as status:
        win._delete_current_item()
    assert len(win.items) == before, "the item vanished from the list but not from disk"
    status.assert_called_once()


# ---------------------------------------------------------------------------
# Edit mode
# ---------------------------------------------------------------------------

@requires_display
def test_edit_mode_swaps_the_header_actions(viewer_window, pump) -> None:
    win = viewer_window()
    win.show_item()
    pump()
    win._enter_edit_mode()
    pump()

    assert win._editor is not None
    assert win.save_edit_button.get_visible() is True
    assert win.cancel_edit_button.get_visible() is True
    assert win.delete_button.get_visible() is False
    assert win.rotate_button.get_visible() is False

    win._exit_edit_mode()
    pump()
    assert win._editor is None
    assert win.save_edit_button.get_visible() is False
    assert win.close_button.get_visible() is True


@requires_display
def test_edit_mode_refuses_a_video(viewer_window, pump) -> None:
    import dataclasses

    win = viewer_window()
    win.items = [dataclasses.replace(win.items[0], media_type="video")]
    win.index = 0
    win._enter_edit_mode()
    assert win._editor is None


@requires_display
def test_edit_mode_refuses_a_raw_file(viewer_window, pump) -> None:
    """Pillow cannot open them, so the editor would come up empty."""
    import dataclasses

    win = viewer_window()
    raw = dataclasses.replace(win.items[0], path="/x/photo.dng", name="photo.dng")
    win.items = [raw]
    win.index = 0
    win._current_display_path = raw.path
    with patch.object(type(win.parent_window), "_set_status") as status:
        win._enter_edit_mode()
    assert win._editor is None
    status.assert_called_once()


@requires_display
def test_edit_mode_refuses_a_nextcloud_item(viewer_window, pump) -> None:
    """The editor works on local files; an NC path has no local original."""
    import dataclasses

    win = viewer_window()
    win.items = [dataclasses.replace(win.items[0], path="nextcloud://Photos/a.jpg")]
    win.index = 0
    win._current_display_path = None
    with patch.object(type(win.parent_window), "_set_status") as status:
        win._enter_edit_mode()
    assert win._editor is None
    status.assert_called_once()


@requires_display
def test_edit_mode_refuses_a_vanished_file(viewer_window, pump, tmp_path) -> None:
    import dataclasses

    win = viewer_window()
    win.items = [dataclasses.replace(win.items[0], path=str(tmp_path / "gone.jpg"))]
    win.index = 0
    win._current_display_path = str(tmp_path / "gone.jpg")
    with patch.object(type(win.parent_window), "_set_status"):
        win._enter_edit_mode()
    assert win._editor is None


@requires_display
def test_edit_mode_stops_a_running_slideshow(viewer_window, pump) -> None:
    win = viewer_window()
    win.show_item()
    pump()
    win._slideshow_active = True
    with patch.object(type(win), "_stop_slideshow") as stop:
        win._enter_edit_mode()
    stop.assert_called_once()
    win._exit_edit_mode()
    pump()


@requires_display
def test_exit_edit_mode_cleans_the_editor_up(viewer_window, pump) -> None:
    """A detached editor keeps its full-resolution copies alive until its
    pending timeout would have fired."""
    win = viewer_window()
    win.show_item()
    pump()
    win._enter_edit_mode()
    pump()
    editor = win._editor
    with patch.object(type(editor), "cleanup") as cleanup:
        win._exit_edit_mode()
    cleanup.assert_called_once()
    pump()


@requires_display
def test_exit_edit_mode_without_an_editor(viewer_window, pump) -> None:
    win = viewer_window()
    win.show_item()
    pump()
    win._exit_edit_mode()   # must not raise
    pump()
