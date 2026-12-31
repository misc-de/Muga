"""The dialog that picks folders on a Nextcloud server by browsing.

Driven with a fake client: listings come from a dict, failures from
exceptions. The worker thread is real, so each test waits on the main loop
for the listing to come back — as the dialog does.
"""

from __future__ import annotations

import ssl
import threading
import time

import pytest

from tests.conftest import requires_display, wait_for_dialog

chooser_mod = pytest.importorskip("muga.nc_folder_chooser")

from muga import online_accounts as goa  # noqa: E402

pytestmark = requires_display


class FakeClient:
    def __init__(self, tree: dict, errors: dict | None = None) -> None:
        self.tree = tree
        self.errors = dict(errors or {})
        self.listed: list[str] = []
        self.closed = False

    def list_folders(self, path=""):
        self.listed.append(path)
        if path in self.errors:
            raise self.errors.pop(path)
        return [{"name": name.rsplit("/", 1)[-1], "path": name} for name in self.tree.get(path, [])]

    def close(self):
        self.closed = True


TREE = {
    "": ["Documents", "Photos"],
    "Photos": ["Photos/2024", "Photos/Holidays"],
    "Photos/2024": [],
}


def _wait(predicate, timeout=5.0) -> None:
    from gi.repository import GLib

    context = GLib.MainContext.default()
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("timed out waiting for the chooser")
        context.iteration(False)
        time.sleep(0.005)


def _visible(page) -> str:
    return page.stack.get_visible_child_name()


def _loaded(page) -> bool:
    return _visible(page) != "loading"


def _make(gtk_app, tree=TREE, errors=None, **kw):
    client = FakeClient(tree, errors)
    made = []

    def factory():
        made.append(client)
        return client

    done: list[list[str]] = []
    chooser = chooser_mod.NcFolderChooser(
        lambda s: s, factory, on_done=done.append, **kw)
    _wait(lambda: _loaded(chooser.current_page))
    return chooser, client, done, made


def _rows(page) -> list:
    out = []
    child = page.listbox.get_first_child()
    while child is not None:
        out.append(child)
        child = child.get_next_sibling()
    return out


# ---------------------------------------------------------------------------
# Browsing
# ---------------------------------------------------------------------------

def test_the_top_level_is_listed(gtk_app) -> None:
    chooser, client, _done, made = _make(gtk_app)
    page = chooser.current_page
    assert _visible(page) == "list"
    assert [r.get_title() for r in _rows(page)] == ["Documents", "Photos"]
    assert client.listed == [""]
    assert len(made) == 1
    assert chooser.get_title() == "Choose Folders"
    assert page.page.get_title() == "Nextcloud"


def test_a_row_opens_its_folder_on_a_page_of_its_own(gtk_app) -> None:
    chooser, client, _done, made = _make(gtk_app)
    _rows(chooser.current_page)[1].emit("activated")
    page = chooser.current_page
    assert page.path == "Photos" and page.page.get_title() == "Photos"
    _wait(lambda: _loaded(page))
    assert [r.get_title() for r in _rows(page)] == ["2024", "Holidays"]
    assert len(made) == 1, "one client for the whole dialog"


def test_an_empty_folder_says_so(gtk_app) -> None:
    chooser, *_ = _make(gtk_app)
    chooser.open_folder("Photos/2024", "2024")
    _wait(lambda: _loaded(chooser.current_page))
    assert _visible(chooser.current_page) == "empty"


def test_going_back_forgets_the_page(gtk_app) -> None:
    chooser, *_ = _make(gtk_app)
    chooser.open_folder("Photos", "Photos")
    _wait(lambda: _loaded(chooser.current_page))
    sub = chooser.current_page
    chooser._on_popped(None, sub.page)
    assert chooser.current_page.path == ""


def test_folder_names_are_not_markup(gtk_app) -> None:
    chooser, *_ = _make(gtk_app, tree={"": ["<b>&amp;"]})
    (row,) = _rows(chooser.current_page)
    assert row.get_use_markup() is False
    assert row.get_title() == "<b>&amp;"


# ---------------------------------------------------------------------------
# Picking
# ---------------------------------------------------------------------------

def test_folders_from_several_levels_are_added_at_once(gtk_app) -> None:
    chooser, client, done, _made = _make(gtk_app)
    root = chooser.current_page
    assert chooser._add_button.get_label() == "Add"
    assert not chooser._add_button.get_sensitive()
    root.checks["Documents"].set_active(True)
    assert chooser._add_button.get_label() == "Add (1)"

    chooser.open_folder("Photos", "Photos")
    sub = chooser.current_page
    _wait(lambda: _loaded(sub))
    sub.checks["Photos/Holidays"].set_active(True)
    assert chooser._add_button.get_label() == "Add (2)"
    assert chooser._add_button.get_sensitive()

    from gi.repository import Adw

    window = Adw.ApplicationWindow(application=gtk_app)
    try:
        window.present()
        chooser.present(window)
        wait_for_dialog(chooser)
        chooser._add_button.emit("clicked")
        assert done == [["Documents", "Photos/Holidays"]]
        _wait(lambda: client.closed)  # the dialog's client goes with it
    finally:
        window.destroy()


def test_unticking_takes_a_folder_back(gtk_app) -> None:
    chooser, *_ = _make(gtk_app)
    check = chooser.current_page.checks["Photos"]
    check.set_active(True)
    check.set_active(False)
    assert chooser.selected == []
    assert chooser._add_button.get_label() == "Add"


def test_a_pick_survives_going_away_and_back(gtk_app) -> None:
    chooser, *_ = _make(gtk_app)
    chooser.current_page.checks["Photos"].set_active(True)
    chooser.load(chooser.current_page)
    _wait(lambda: _loaded(chooser.current_page))
    assert chooser.current_page.checks["Photos"].get_active()


def test_folders_in_use_are_shown_ticked_and_locked(gtk_app) -> None:
    chooser, *_ = _make(gtk_app, in_use=["/Photos/", ""])
    check = chooser.current_page.checks["Photos"]
    assert check.get_active() and not check.get_sensitive()
    assert chooser.selected == []


def test_confirming_nothing_does_nothing(gtk_app) -> None:
    chooser, _client, done, _made = _make(gtk_app)
    chooser.confirm()
    assert done == []


def test_single_mode_keeps_one_pick(gtk_app) -> None:
    chooser, _client, done, _made = _make(gtk_app, multiple=False, title="Choose Folder",
                                          in_use=["Documents"])
    assert chooser.get_title() == "Choose Folder"
    assert chooser._add_button.get_label() == "Choose"
    chooser.open_folder("Photos", "Photos")
    sub = chooser.current_page
    _wait(lambda: _loaded(sub))
    root = chooser._pages[0]
    root.checks["Photos"].set_active(True)
    sub.checks["Photos/2024"].set_active(True)
    assert chooser.selected == ["Photos/2024"]
    assert not root.checks["Photos"].get_active()
    # A folder in use stays as it is.
    assert root.checks["Documents"].get_active()
    chooser.confirm()
    assert done == [["Photos/2024"]]


# ---------------------------------------------------------------------------
# Failures
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(("error", "message"), [
    (PermissionError("401"), chooser_mod.ERROR_SIGN_IN),
    (FileNotFoundError("404"), chooser_mod.ERROR_GONE),
    (ConnectionRefusedError("refused"), chooser_mod.ERROR_OFFLINE),
    (TimeoutError("slow"), chooser_mod.ERROR_OFFLINE),
    (goa.AccountProblem(goa.REASON_FILES_OFF), goa.REASON_FILES_OFF),
    (ValueError("odd"), chooser_mod.ERROR_OTHER),
])
def test_a_failed_listing_says_why_and_can_be_retried(gtk_app, error, message) -> None:
    chooser, client, _done, _made = _make(gtk_app, errors={"": error})
    page = chooser.current_page
    assert _visible(page) == "error"
    assert page.error_page.get_title() == message
    # Try Again lists the folder anew, with a fresh client.
    page.error_page.get_child().emit("clicked")
    _wait(lambda: _loaded(page))
    assert _visible(page) == "list"
    assert client.listed == ["", ""]


def test_a_client_that_cannot_be_made_is_an_error_on_the_page(gtk_app) -> None:
    def factory():
        raise goa.AccountProblem(goa.REASON_SIGN_IN)

    chooser = chooser_mod.NcFolderChooser(lambda s: s, factory, on_done=lambda p: None)
    _wait(lambda: _loaded(chooser.current_page))
    assert chooser.current_page.error_page.get_title() == goa.REASON_SIGN_IN


def test_a_stale_listing_is_dropped(gtk_app) -> None:
    chooser, *_ = _make(gtk_app)
    page = chooser.current_page
    assert chooser._loaded(page, page.generation - 1, [], None) is False
    assert _visible(page) == "list"


def test_a_listing_after_closing_is_dropped(gtk_app) -> None:
    chooser, client, _done, _made = _make(gtk_app)
    chooser.close()
    chooser._on_closed(chooser)
    page = chooser.current_page
    chooser._loaded(page, page.generation, [], None)
    assert _visible(page) == "list"
    assert client.closed


def test_a_client_that_fails_to_close_is_not_fatal(gtk_app) -> None:
    chooser, client, _done, _made = _make(gtk_app)

    def boom():
        raise OSError("gone")

    client.close = boom
    chooser._on_closed(chooser)
    assert chooser._client is None


@pytest.mark.parametrize(("error", "message"), [
    (ssl.SSLCertVerificationError("bad cert"), chooser_mod.ERROR_UNTRUSTED),
    (ssl.SSLError("handshake"), chooser_mod.ERROR_TLS),
    (OSError("no route"), chooser_mod.ERROR_OFFLINE),
])
def test_tls_and_network_errors_are_told_apart(error, message) -> None:
    assert chooser_mod.describe_error(error) == message


def test_listings_run_off_the_main_thread(gtk_app) -> None:
    threads = []

    class Client(FakeClient):
        def list_folders(self, path=""):
            threads.append(threading.current_thread())
            return super().list_folders(path)

    chooser = chooser_mod.NcFolderChooser(lambda s: s, lambda: Client(TREE),
                                          on_done=lambda p: None)
    _wait(lambda: _loaded(chooser.current_page))
    assert threads and threads[0] is not threading.main_thread()
