"""Pick folders on a Nextcloud server by browsing them.

A dialog that walks the server one level at a time: each folder is a page of
its own (Adw.NavigationView), with a check button per subfolder to pick it and
the row itself to open it. What is picked stays picked while the user moves up
and down the tree, so folders from different levels can be added at once.

Generic over where the credentials come from: the caller passes a factory that
builds a NextcloudClient — from an account in Settings › Online Accounts, or
from a connection set up by hand. The factory and every listing run on a
worker thread; only their results come back to the main loop.
"""
from __future__ import annotations

import logging
import ssl
import threading
from typing import TYPE_CHECKING, Callable, Iterable

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")

from gi.repository import Adw, GLib, Gtk

if TYPE_CHECKING:
    from .nextcloud import NextcloudClient

LOGGER = logging.getLogger(__name__)


def _(text: str) -> str:
    """Marks a string for xgettext; translated where it is shown."""
    return text


ERROR_SIGN_IN = _("The server did not accept the sign-in")
ERROR_UNTRUSTED = _("The server's certificate is not trusted")
ERROR_TLS = _("The secure connection to the server failed")
ERROR_GONE = _("This folder no longer exists on the server")
ERROR_OFFLINE = _("Could not reach the server. Check the connection.")
ERROR_OTHER = _("Could not list the folders on the server")


def describe_error(error: BaseException) -> str:
    """The message (an English msgid) a failed listing shows on its page."""
    from .online_accounts import AccountProblem

    if isinstance(error, AccountProblem):
        return error.reason
    if isinstance(error, PermissionError):
        return ERROR_SIGN_IN
    if isinstance(error, FileNotFoundError):
        return ERROR_GONE
    if isinstance(error, ssl.SSLCertVerificationError):
        return ERROR_UNTRUSTED
    if isinstance(error, ssl.SSLError):
        return ERROR_TLS
    if isinstance(error, (ConnectionError, TimeoutError, OSError)):
        return ERROR_OFFLINE
    return ERROR_OTHER


class _FolderPage:
    """One level of the tree: its navigation page and what it shows."""

    def __init__(self, chooser: "NcFolderChooser", path: str, title: str) -> None:
        self.chooser = chooser
        self.path = path
        self.generation = 0

        self.stack = Gtk.Stack()
        self.stack.set_vexpand(True)

        spinner = Gtk.Spinner(spinning=True, width_request=32, height_request=32)
        spinner.set_halign(Gtk.Align.CENTER)
        spinner.set_valign(Gtk.Align.CENTER)
        self.stack.add_named(spinner, "loading")

        self.error_page = Adw.StatusPage(icon_name="network-error-symbolic")
        retry = Gtk.Button(label=chooser._("Try Again"))
        retry.set_halign(Gtk.Align.CENTER)
        retry.add_css_class("pill")
        retry.connect("clicked", lambda _b: chooser.load(self))
        self.error_page.set_child(retry)
        self.stack.add_named(self.error_page, "error")

        empty = Adw.StatusPage(
            icon_name="folder-symbolic",
            title=chooser._("No Folders"),
            description=chooser._("There are no folders in here."),
        )
        self.stack.add_named(empty, "empty")

        self.listbox = Gtk.ListBox()
        self.listbox.set_selection_mode(Gtk.SelectionMode.NONE)
        self.listbox.add_css_class("boxed-list")
        clamp = Adw.Clamp(maximum_size=600)
        clamp.set_margin_top(12)
        clamp.set_margin_bottom(12)
        clamp.set_margin_start(12)
        clamp.set_margin_end(12)
        clamp.set_child(self.listbox)
        scroller = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER)
        scroller.set_child(clamp)
        self.stack.add_named(scroller, "list")

        toolbar = Adw.ToolbarView()
        toolbar.add_top_bar(Adw.HeaderBar())
        toolbar.set_content(self.stack)
        self.page = Adw.NavigationPage(title=title, child=toolbar)
        # path → check button on this page, so a pick made elsewhere (single
        # mode) can be reflected here.
        self.checks: dict[str, Gtk.CheckButton] = {}

    def show_loading(self) -> None:
        self.stack.set_visible_child_name("loading")

    def show_error(self, message: str) -> None:
        self.error_page.set_title(self.chooser._(message))
        self.stack.set_visible_child_name("error")

    def show_folders(self, folders: list[dict]) -> None:
        child = self.listbox.get_first_child()
        while child is not None:
            nxt = child.get_next_sibling()
            self.listbox.remove(child)
            child = nxt
        self.checks.clear()
        if not folders:
            self.stack.set_visible_child_name("empty")
            return
        for folder in folders:
            self.listbox.append(self._row(folder))
        self.stack.set_visible_child_name("list")

    def _row(self, folder: dict) -> Adw.ActionRow:
        chooser = self.chooser
        path = folder["path"]
        row = Adw.ActionRow(title=folder["name"], activatable=True)
        # Folder names are the user's own text, not markup.
        row.set_use_markup(False)
        check = Gtk.CheckButton()
        check.set_valign(Gtk.Align.CENTER)
        check.set_tooltip_text(chooser._("Select this folder"))
        if path in chooser.in_use:
            # Already in the gallery: shown as picked, and not to be unpicked
            # here — removing a folder is done in the folder list.
            check.set_active(True)
            check.set_sensitive(False)
        else:
            check.set_active(path in chooser.selected)
            check.connect("toggled", chooser._on_check_toggled, path)
        row.add_prefix(check)
        row.add_suffix(Gtk.Image.new_from_icon_name("go-next-symbolic"))
        row.connect("activated", lambda _r: chooser.open_folder(path, folder["name"]))
        self.checks[path] = check
        return row


class NcFolderChooser(Adw.Dialog):
    """The dialog. *on_done* gets the picked paths when the user confirms."""

    def __init__(
        self,
        translate: Callable[[str], str],
        client_factory: Callable[[], NextcloudClient],
        *,
        on_done: Callable[[list[str]], object],
        in_use: Iterable[str] = (),
        multiple: bool = True,
        title: str | None = None,
        root_title: str = "Nextcloud",
    ) -> None:
        super().__init__()
        self._ = translate
        self._client_factory = client_factory
        self._client: NextcloudClient | None = None
        self._client_lock = threading.Lock()
        self._on_done = on_done
        self.in_use = {p.strip("/") for p in in_use if p}
        self.multiple = multiple
        self.selected: list[str] = []
        self._closed = False
        self._pages: list[_FolderPage] = []
        self._updating_checks = False

        self.set_title(title or self._("Choose Folders"))
        # A phone narrower than this gets the dialog as a bottom sheet.
        self.set_content_width(480)
        self.set_content_height(600)

        self._nav = Adw.NavigationView()
        self._nav.connect("popped", self._on_popped)

        self._add_button = Gtk.Button()
        self._add_button.add_css_class("suggested-action")
        self._add_button.add_css_class("pill")
        self._add_button.set_halign(Gtk.Align.CENTER)
        self._add_button.connect("clicked", lambda _b: self.confirm())
        bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
        bar.set_halign(Gtk.Align.CENTER)
        bar.set_margin_top(6)
        bar.set_margin_bottom(12)
        bar.append(self._add_button)

        outer = Adw.ToolbarView()
        outer.set_content(self._nav)
        outer.add_bottom_bar(bar)
        self.set_child(outer)
        self.connect("closed", self._on_closed)

        self._update_add_button()
        root = _FolderPage(self, "", root_title)
        self._pages.append(root)
        self._nav.add(root.page)
        self.load(root)

    # -- navigation -----------------------------------------------------

    def open_folder(self, path: str, name: str) -> None:
        page = _FolderPage(self, path, name)
        self._pages.append(page)
        self._nav.push(page.page)
        self.load(page)

    def _on_popped(self, _nav, popped) -> None:
        self._pages = [p for p in self._pages if p.page is not popped]

    @property
    def current_page(self) -> _FolderPage:
        return self._pages[-1]

    # -- listing --------------------------------------------------------

    def load(self, page: _FolderPage) -> None:
        """(Re)list *page*'s folder on a worker thread."""
        page.generation += 1
        generation = page.generation
        page.show_loading()
        threading.Thread(
            target=self._load_worker, args=(page, generation), daemon=True,
        ).start()

    def _load_worker(self, page: _FolderPage, generation: int) -> None:
        try:
            with self._client_lock:
                if self._client is None:
                    self._client = self._client_factory()
                client = self._client
            folders = client.list_folders(page.path)
        except Exception as exc:
            LOGGER.info("Listing Nextcloud folder %r failed: %s", page.path or "/", exc)
            # A client that failed may hold credentials that no longer work;
            # the next try builds a fresh one.
            self._client = None
            GLib.idle_add(self._loaded, page, generation, None, describe_error(exc))
            return
        GLib.idle_add(self._loaded, page, generation, folders, None)

    def _loaded(self, page: _FolderPage, generation: int,
                folders: list[dict] | None, error: str | None) -> bool:
        if self._closed or generation != page.generation:
            return GLib.SOURCE_REMOVE
        if error is not None:
            page.show_error(error)
        else:
            page.show_folders(folders or [])
        return GLib.SOURCE_REMOVE

    # -- selection ------------------------------------------------------

    def _on_check_toggled(self, check: Gtk.CheckButton, path: str) -> None:
        if self._updating_checks:
            return
        if check.get_active():
            if not self.multiple:
                self.selected = []
                self._sync_checks(except_path=path)
            if path not in self.selected:
                self.selected.append(path)
        elif path in self.selected:
            self.selected.remove(path)
        self._update_add_button()

    def _sync_checks(self, except_path: str) -> None:
        self._updating_checks = True
        try:
            for page in self._pages:
                for path, check in page.checks.items():
                    if path != except_path and path not in self.in_use:
                        check.set_active(False)
        finally:
            self._updating_checks = False

    def _update_add_button(self) -> None:
        count = len(self.selected)
        if not self.multiple:
            label = self._("Choose")
        elif count:
            label = self._("Add (%d)") % count
        else:
            label = self._("Add")
        self._add_button.set_label(label)
        self._add_button.set_sensitive(count > 0)

    def confirm(self) -> None:
        if not self.selected:
            return
        picked = list(self.selected)
        self.close()
        self._on_done(picked)

    def _on_closed(self, _dialog) -> None:
        self._closed = True
        client, self._client = self._client, None
        if client is not None:
            try:
                client.close()
            except Exception:
                LOGGER.debug("client.close failed", exc_info=True)
