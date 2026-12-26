"""The rest of the gallery with several Nextcloud folders.

One tab per folder in the navigation (each with its own spinner and badge),
new folders made inside the right one, previews and downloads through
whichever connection the settings describe, and an edited picture going back
the same way.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from tests.conftest import requires_display

app_mod = pytest.importorskip("muga.app")
viewer_mod = pytest.importorskip("muga.viewer")

from muga import online_accounts as goa  # noqa: E402
from muga.config import Settings  # noqa: E402

GalleryWindow = app_mod.GalleryWindow
ViewerWindow = viewer_mod.ViewerWindow


def _nc_settings(*paths, **kw) -> Settings:
    base = dict(nextcloud_url="https://cloud.example.com", nextcloud_user="alice",
                nextcloud_enabled=True, nextcloud_folders_migrated=True)
    base.update(kw)
    settings = Settings(**base)
    settings.add_nc_folders(list(paths))
    return settings


class _Inline:
    """threading.Thread that runs its target on start(), in this thread."""

    def __init__(self, target, args=(), daemon=None):
        self._target, self._args = target, args

    def start(self):
        self._target(*self._args)


# ---------------------------------------------------------------------------
# Navigation
# ---------------------------------------------------------------------------

def test_every_spinner_and_badge_follows_the_connection() -> None:
    spinners = [MagicMock(), MagicMock()]
    badges = [MagicMock(), MagicMock()]
    win = SimpleNamespace(_closing=False, _nc_spinners=spinners, _nc_broken_imgs=badges,
                          _nc_broken_reason="", _nc_broken_since="", _=lambda s: s)
    GalleryWindow._set_nc_syncing(win, True)
    for spinner in spinners:
        spinner.set_visible.assert_called_with(True)
        spinner.start.assert_called_once()
    GalleryWindow._set_nc_syncing(win, False)
    for spinner in spinners:
        spinner.stop.assert_called_once()
    GalleryWindow._set_nc_broken(win, True, "Could not connect to Nextcloud")
    for badge in badges:
        badge.set_visible.assert_called_with(True)
        badge.set_tooltip_text.assert_called_with("Could not connect to Nextcloud")
    GalleryWindow._set_nc_broken(win, False)
    for badge in badges:
        badge.set_tooltip_text.assert_called_with(None)


@requires_display
def test_each_folder_gets_a_tab_with_its_own_badge(gallery_window) -> None:
    win = gallery_window
    win.settings = _nc_settings("Photos", "Photos/Holidays")
    win.settings.update_nc_folder("nextcloud:1", name="Trips")
    win._nc_broken_reason = "Nextcloud authentication failed"
    win._rebuild_categories()
    assert {"nextcloud", "nextcloud:1"} <= set(win.category_buttons)
    assert len(win._nc_spinners) == 2 and len(win._nc_broken_imgs) == 2
    assert all(img.get_visible() for img in win._nc_broken_imgs)
    assert win.category_buttons["nextcloud:1"].get_tooltip_text() == "Nextcloud: /Photos/Holidays"


@requires_display
def test_settings_open_on_the_page_asked_for(gallery_window) -> None:
    page = MagicMock()
    gallery_window._settings_page = page
    try:
        gallery_window._open_settings(None, "nextcloud")
    finally:
        gallery_window._settings_page = None
    page.set_visible_page_name.assert_called_once_with("nextcloud")


def test_a_refresh_on_a_nextcloud_tab_scans_its_open_subfolder() -> None:
    started = []
    win = SimpleNamespace(
        _closing=False, category="nextcloud:1", current_folder="2024", _render=MagicMock(),
        refresh_button=MagicMock(), _scan_thread=MagicMock(),
    )
    with patch.object(app_mod.threading, "Thread",
                      lambda target, args, daemon: SimpleNamespace(
                          start=lambda: started.append(args))):
        GalleryWindow.refresh(win, scan=True)
    assert started and started[0][0] == "2024"


# ---------------------------------------------------------------------------
# New folders on the server
# ---------------------------------------------------------------------------

def _folder_win(**extra):
    settings = _nc_settings("Photos", "Shared")
    win = SimpleNamespace(
        _=lambda s: s, _closing=False, settings=settings, category="nextcloud:1",
        current_folder="2024", _show_error_dialog=MagicMock(), refresh=MagicMock(),
    )
    win._category_root = lambda c: GalleryWindow._category_root(win, c)
    win._on_nc_folder_created = lambda *a: GalleryWindow._on_nc_folder_created(win, *a)
    for key, value in extra.items():
        setattr(win, key, value)
    return win


def test_a_new_folder_is_made_inside_the_open_tab_s_folder() -> None:
    win = _folder_win()
    client = MagicMock(dav_root="/remote.php/dav/files/alice", **{"mkcol.return_value": True})
    with patch("muga.nextcloud.client_for_settings", return_value=client), \
            patch.object(app_mod.threading, "Thread", _Inline), \
            patch.object(app_mod.GLib, "idle_add", lambda fn, *a: fn(*a)):
        GalleryWindow._create_nc_folder(win, "Beach")
    client.mkcol.assert_called_once_with("/remote.php/dav/files/alice/Shared/2024/Beach")
    win._show_error_dialog.assert_not_called()


def test_a_new_folder_without_a_connection_says_why() -> None:
    win = _folder_win(current_folder=None)
    with patch("muga.nextcloud.client_for_settings",
               side_effect=goa.AccountProblem(goa.REASON_FILES_OFF)), \
            patch.object(app_mod.threading, "Thread", _Inline), \
            patch.object(app_mod.GLib, "idle_add", lambda fn, *a: fn(*a)):
        GalleryWindow._create_nc_folder(win, "Beach")
    win._show_error_dialog.assert_called_once_with("Not connected", goa.REASON_FILES_OFF)


def test_a_failed_mkcol_is_reported() -> None:
    win = _folder_win()
    client = MagicMock(dav_root="/d", **{"mkcol.side_effect": OSError("down")})
    with patch("muga.nextcloud.client_for_settings", return_value=client), \
            patch.object(app_mod.threading, "Thread", _Inline), \
            patch.object(app_mod.GLib, "idle_add", lambda fn, *a: fn(*a)):
        GalleryWindow._create_nc_folder(win, "Beach")
    assert win._show_error_dialog.call_args.args[0] == "Could not create folder"


def test_the_new_folder_button_on_a_nextcloud_tab_goes_to_the_server() -> None:
    win = _folder_win(_create_nc_folder=MagicMock())
    GalleryWindow._create_folder_in_current(win, "Beach")
    win._create_nc_folder.assert_called_once_with("Beach")


# ---------------------------------------------------------------------------
# Previews
# ---------------------------------------------------------------------------

def test_a_preview_updates_the_folder_card_of_its_own_tab() -> None:
    item = SimpleNamespace(folder="2024")
    win = SimpleNamespace(
        category="nextcloud:1",
        gallery_grid=MagicMock(**{"update_item_thumb.return_value": True}),
        database=MagicMock(**{"get_media_by_path.return_value": item}),
        _visible_child_folder_for_item=MagicMock(return_value=None),
    )
    GalleryWindow._update_item_thumb(win, "nextcloud://x.jpg", "/t.jpg")
    win.database.get_media_by_path.assert_called_once_with("nextcloud://x.jpg", "nextcloud:1")
    win._visible_child_folder_for_item.assert_called_once_with("2024")


def test_a_preview_client_failure_is_not_fatal() -> None:
    win = SimpleNamespace(_nc_thumb_shared_client=None, settings=_nc_settings("A"),
                          _on_nc_account_problem=MagicMock())
    with patch("muga.nextcloud.client_for_settings", side_effect=RuntimeError("odd")):
        assert GalleryWindow._ensure_nc_thumb_client(win) is None
    win._on_nc_account_problem.assert_not_called()


# ---------------------------------------------------------------------------
# The viewer
# ---------------------------------------------------------------------------

def _viewer(**extra):
    parent = SimpleNamespace(settings=_nc_settings("Photos"), evict_cache_async=MagicMock())
    viewer = SimpleNamespace(parent_window=parent, _nc_show_loaded=MagicMock(), _editor=None)
    for key, value in extra.items():
        setattr(viewer, key, value)
    return viewer


ITEM = SimpleNamespace(path="nextcloud://remote.php/dav/files/alice/Photos/a.jpg", mtime=5.0)


def _download(viewer, **client_kw):
    scheduled = []
    with patch("muga.nextcloud.client_for_settings", **client_kw), \
            patch.object(viewer_mod.GLib, "idle_add", lambda fn, *a: scheduled.append((fn, a))):
        ViewerWindow._nc_download_worker(viewer, ITEM)
    return scheduled


def test_the_viewer_downloads_through_the_settings_connection() -> None:
    viewer = _viewer()
    client = MagicMock(**{"download_file.return_value": "/cache/a.jpg"})
    scheduled = _download(viewer, return_value=client)
    client.download_file.assert_called_once_with(
        "/remote.php/dav/files/alice/Photos/a.jpg", remote_mtime=5.0)
    assert (viewer._nc_show_loaded, (ITEM, "/cache/a.jpg")) in scheduled
    assert (viewer.parent_window.evict_cache_async, ()) in scheduled


@pytest.mark.parametrize("error", [goa.AccountProblem(goa.REASON_REMOVED), OSError("down")])
def test_the_viewer_falls_back_when_the_download_fails(error) -> None:
    viewer = _viewer()
    scheduled = _download(viewer, side_effect=error)
    assert scheduled == [(viewer._nc_show_loaded, (ITEM, None))]


def test_an_edit_goes_back_through_the_settings_connection() -> None:
    editor = SimpleNamespace(_item=ITEM)
    viewer = _viewer(_editor=editor)
    client = MagicMock(**{"upload_file.return_value": True})
    with patch("muga.nextcloud.client_for_settings", return_value=client):
        ViewerWindow._upload_to_nextcloud(viewer, "/tmp-edit/a.jpg")
    client.upload_file.assert_called_once_with(
        "/tmp-edit/a.jpg", "/remote.php/dav/files/alice/Photos/a.jpg")
    client.upload_file.return_value = False
    with patch("muga.nextcloud.client_for_settings", return_value=client):
        ViewerWindow._upload_to_nextcloud(viewer, "/tmp-edit/a.jpg")
    client.upload_file.side_effect = OSError("down")
    with patch("muga.nextcloud.client_for_settings", return_value=client):
        ViewerWindow._upload_to_nextcloud(viewer, "/tmp-edit/a.jpg")


@pytest.mark.parametrize("error", [goa.AccountProblem(goa.REASON_SIGN_IN), RuntimeError("odd")])
def test_an_edit_without_a_connection_is_not_uploaded(error) -> None:
    viewer = _viewer(_editor=SimpleNamespace(_item=ITEM))
    with patch("muga.nextcloud.client_for_settings", side_effect=error) as make:
        ViewerWindow._upload_to_nextcloud(viewer, "/tmp-edit/a.jpg")
    make.assert_called_once()


def test_an_edit_without_an_editor_or_an_account_does_nothing() -> None:
    with patch("muga.nextcloud.client_for_settings") as make:
        ViewerWindow._upload_to_nextcloud(_viewer(), "/x.jpg")
        viewer = _viewer(_editor=SimpleNamespace(_item=ITEM))
        viewer.parent_window.settings.nextcloud_url = ""
        ViewerWindow._upload_to_nextcloud(viewer, "/x.jpg")
    make.assert_not_called()


# ---------------------------------------------------------------------------
# The client's whole-tree listing goes through the same PROPFIND path
# ---------------------------------------------------------------------------

def test_list_files_walks_the_folder_with_depth_infinity() -> None:
    import io

    from muga import nextcloud

    class _Resp:
        status = 207

        def __init__(self, body):
            self._b = io.BytesIO(body)

        def getheader(self, name, default=None):
            return default

        def read(self, size=None):
            return self._b.read(size) if size else self._b.read()

    body = (b'<?xml version="1.0"?><d:multistatus xmlns:d="DAV:"><d:response>'
            b"<d:href>/remote.php/dav/files/alice/Photos/a.jpg</d:href><d:propstat><d:prop>"
            b"<d:getcontentlength>10</d:getcontentlength><d:resourcetype/>"
            b"</d:prop></d:propstat></d:response></d:multistatus>")
    client = nextcloud.NextcloudClient("https://cloud.example.com", "alice", "pw")
    client._user_id = "alice"  # named by the server already
    conn = MagicMock()
    conn.getresponse.return_value = _Resp(body)
    with patch.object(client, "_conn", return_value=conn):
        files = client.list_files("Photos")
    assert [f["name"] for f in files] == ["a.jpg"]
    assert conn.request.call_args.args[3]["Depth"] == "infinity"


def test_unchanged_rows_of_a_second_folder_are_touched_in_batches(tmp_path) -> None:
    from muga import scanner as scanner_mod
    from muga.database import Database
    from muga.thumbnails import Thumbnailer

    db = Database(tmp_path / "index.sqlite3")
    sc = scanner_mod.MediaScanner(db, Thumbnailer())
    files = [{"dav_path": f"/remote.php/dav/files/alice/B/{i}.jpg", "name": f"{i}.jpg",
              "mtime": 1.7e9, "size": 100} for i in range(3)]
    client = SimpleNamespace(dav_root="/remote.php/dav/files/alice", list_files=lambda _f: files)
    sc.scan_nc_structure(client, "B", "nextcloud:1")
    with patch.object(scanner_mod, "_TOUCH_BATCH", 2), \
            patch.object(db, "touch_seen", wraps=db.touch_seen) as touch:
        assert sc.scan_nc_structure(client, "B", "nextcloud:1") is False
    assert [c.args[1] for c in touch.call_args_list] == ["nextcloud:1", "nextcloud:1"]
