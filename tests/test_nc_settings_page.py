"""The settings page's side of Online Accounts and several Nextcloud folders.

Built for real on the gallery window, as test_settings_window does: what the
"From Online Accounts" group lists, the linked layout (no password field, an
Unlink button), the setup dialog's account entries, and the folder rows.
Settings are never written: save is patched for every test here.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from tests.conftest import requires_display

sw = pytest.importorskip("muga.settings_window")

from muga import online_accounts as goa  # noqa: E402
from muga.config import Settings  # noqa: E402

SettingsPage = sw.SettingsPage
pytestmark = requires_display


def _account(account_id="account_1", *, identity="alice", files=True, attention=False):
    return goa.GoaAccount(
        id=account_id, object_path=f"/org/gnome/OnlineAccounts/Accounts/{account_id}",
        identity=identity, presentation_identity=f"{identity}@cloud.example.com",
        server_url="https://cloud.example.com" if files else "",
        files_enabled=files, attention_needed=attention, accept_ssl_errors=False,
    )


@pytest.fixture(autouse=True)
def _no_writes():
    with patch.object(Settings, "save", return_value=True), \
            patch.object(Settings, "save_app_password",
                         side_effect=AssertionError("a password was stored")), \
            patch.object(Settings, "load_app_password", return_value=""), \
            patch.object(Settings, "clear_app_password"):
        yield


@pytest.fixture
def page(gallery_window):
    made = []

    def _make(*, linked=False, folders=(), accounts=(), initial="nextcloud"):
        s = gallery_window.settings
        s.nextcloud_folders = []
        s.nextcloud_folders_migrated = True
        s.nextcloud_goa_suggested = []
        if linked or folders:
            s.nextcloud_url = "https://cloud.example.com"
            s.nextcloud_user = "alice"
            s.nextcloud_enabled = True
        else:
            s.nextcloud_url = ""
            s.nextcloud_user = ""
            s.nextcloud_enabled = False
        s.nextcloud_goa_account_id = "account_1" if linked else ""
        s.add_nc_folders(list(folders))
        gallery_window._goa_accounts = list(accounts)
        with patch.object(gallery_window, "refresh_goa_accounts"):
            dialog = SettingsPage(gallery_window, initial)
        gallery_window._nav_view.push(dialog)
        made.append(dialog)
        return dialog

    yield _make
    for dialog in made:
        dialog.teardown()


def _group_rows(page) -> list:
    return list(page._nc_goa_rows)


# ---------------------------------------------------------------------------
# From Online Accounts
# ---------------------------------------------------------------------------

def test_the_group_is_hidden_without_accounts(page) -> None:
    dialog = page()
    assert not dialog._nc_goa_group.get_visible()


def test_accounts_are_listed_with_why_one_cannot_be_used(page) -> None:
    dialog = page()
    dialog._nc_goa_accounts_arrived([_account(), _account("account_2", identity="bob",
                                                          attention=True)])
    usable, blocked = _group_rows(dialog)
    assert dialog._nc_goa_group.get_visible()
    assert usable.get_title() == "alice@cloud.example.com"
    assert usable.get_subtitle() == "https://cloud.example.com"
    assert usable.get_activatable() and usable.get_sensitive()
    assert blocked.get_subtitle() == goa.REASON_SIGN_IN
    assert not blocked.get_sensitive()


def test_picking_an_account_opens_its_folders(page, gallery_window) -> None:
    dialog = page(accounts=[_account()])
    with patch.object(gallery_window, "choose_goa_folders") as choose:
        _group_rows(dialog)[0].emit("activated")
    choose.assert_called_once_with(_account(), dialog)


def test_accounts_arriving_after_teardown_are_ignored(page) -> None:
    dialog = page()
    dialog.teardown()
    dialog._nc_goa_accounts_arrived([_account()])
    assert _group_rows(dialog) == []


def test_the_page_asks_for_accounts_when_built(gallery_window) -> None:
    with patch.object(gallery_window, "refresh_goa_accounts") as refresh:
        dialog = SettingsPage(gallery_window, "nextcloud")
    try:
        refresh.assert_called_once_with(on_done=dialog._nc_goa_accounts_arrived)
    finally:
        dialog.teardown()


# ---------------------------------------------------------------------------
# A linked account
# ---------------------------------------------------------------------------

def test_a_linked_account_shows_no_credentials(page) -> None:
    dialog = page(linked=True, folders=["Photos", "Photos/Holidays"], accounts=[_account()])
    assert dialog._nc_linked_row.get_visible()
    assert dialog._nc_linked_row.get_subtitle() == "alice@cloud.example.com"
    for row in (dialog._nc_url_row, dialog._nc_user_row, dialog._nc_pass_row):
        assert not row.get_visible()
    assert dialog._nc_creds_group.get_title() == "Connection"
    # The paths: every folder is labelled "Nextcloud" until renamed.
    assert dialog._nc_folders_row.get_subtitle() == "/Photos, /Photos/Holidays"
    # The linked account itself is not offered again.
    assert _group_rows(dialog) == []


def test_the_linked_label_without_the_account_at_hand(page) -> None:
    dialog = page(linked=True, folders=["Photos"])
    assert dialog._nc_linked_label() == "alice@cloud.example.com"
    dialog.parent_window.settings.nextcloud_user = ""
    assert dialog._nc_linked_label() == "cloud.example.com"


def test_a_manual_connection_shows_its_credentials(page) -> None:
    dialog = page(folders=["Photos"])
    assert not dialog._nc_linked_row.get_visible()
    assert dialog._nc_url_row.get_visible()
    assert dialog._nc_creds_group.get_title() == "Credentials"


def test_no_folders_yet_says_so(page) -> None:
    dialog = page(linked=True)
    assert dialog._nc_folders_row.get_subtitle() == "No folders chosen yet"


def test_unlinking_asks_and_then_lets_go(page, gallery_window) -> None:
    dialog = page(linked=True, folders=["Photos"])
    with patch.object(sw.Adw.AlertDialog, "present") as present:
        dialog._nc_confirm_unlink(None)
    present.assert_called_once()
    with patch.object(gallery_window, "unlink_nc_account") as unlink:
        dialog._nc_unlink_response(None, "cancel")
        unlink.assert_not_called()
        dialog._nc_unlink_response(None, "unlink")
    unlink.assert_called_once()


def test_connect_on_a_linked_account_asks_online_accounts(page, gallery_window) -> None:
    dialog = page(linked=True, folders=["Photos"])
    client = MagicMock(username="alice@example.com", resolved_user_id="alice")
    scheduled = []
    with patch("muga.nextcloud.client_for_settings", return_value=client), \
            patch.object(sw.threading, "Thread",
                         lambda target, daemon: MagicMock(start=target)), \
            patch.object(sw.GLib, "idle_add", lambda fn, *a: scheduled.append((fn, a))):
        dialog._nc_connect(None)
    client.list_folders.assert_called_once_with("")
    client.close.assert_called_once()
    assert scheduled == [
        (gallery_window.remember_nc_user_id,
         ("https://cloud.example.com", "alice@example.com", "alice")),
        (dialog._nc_connect_done, (True, "")),
    ]


def test_connect_on_a_linked_account_reports_its_problem(page) -> None:
    dialog = page(linked=True, folders=["Photos"])
    done = []
    with patch("muga.nextcloud.client_for_settings",
               side_effect=goa.AccountProblem(goa.REASON_FILES_OFF)), \
            patch.object(sw.threading, "Thread",
                         lambda target, daemon: MagicMock(start=target)), \
            patch.object(sw.GLib, "idle_add", lambda fn, *a: done.append(a)):
        dialog._nc_connect(None)
    assert done == [(False, goa.REASON_FILES_OFF)]
    with patch("muga.nextcloud.client_for_settings", side_effect=OSError("down")), \
            patch.object(sw.threading, "Thread",
                         lambda target, daemon: MagicMock(start=target)), \
            patch.object(sw.GLib, "idle_add", lambda fn, *a: done.append(a)):
        dialog._nc_connect(None)
    assert done[-1] == (False, "down")


def test_a_first_connection_without_folders_opens_the_chooser(page, gallery_window) -> None:
    dialog = page(linked=True)
    with patch.object(dialog, "_nc_choose_folders") as choose, \
            patch.object(gallery_window, "apply_settings"):
        dialog._nc_connect_done(True, "")
    choose.assert_called_once()


def test_adopting_a_change_made_by_the_gallery(page, gallery_window) -> None:
    dialog = page()
    assert dialog.settings is not gallery_window.settings
    new = Settings(**gallery_window.settings.__dict__)
    new.nextcloud_folders = []
    new.nextcloud_goa_account_id = "account_1"
    new.nextcloud_url = "https://cloud.example.com"
    new.nextcloud_user = "alice"
    new.nextcloud_enabled = True
    new.add_nc_folders(["Photos"])
    gallery_window.settings = new
    dialog.adopt_nc_settings()
    assert dialog.settings.nextcloud_goa_account_id == "account_1"
    assert dialog.settings.nc_category_keys() == ["nextcloud"]
    assert dialog._nc_linked_row.get_visible()
    assert dialog._nc_url_row.get_text() == "https://cloud.example.com"
    dialog.teardown()
    dialog.adopt_nc_settings()  # a closed page ignores it


# ---------------------------------------------------------------------------
# The setup dialog
# ---------------------------------------------------------------------------

def test_the_setup_dialog_offers_usable_accounts_first(page, gallery_window) -> None:
    dialog = page(accounts=[_account(), _account("account_2", files=False)])
    responses = []
    add_response = sw.Adw.AlertDialog.add_response

    def record(self, rid, label):
        responses.append((rid, label))
        add_response(self, rid, label)

    with patch.object(sw.Adw.AlertDialog, "add_response", record), \
            patch.object(sw.Adw.AlertDialog, "present"):
        dialog._nc_show_setup_dialog(None)
    assert responses[0] == ("goa:0", "Use alice@cloud.example.com")
    assert [r for r, _l in responses if r.startswith("goa:")] == ["goa:0"]
    with patch.object(gallery_window, "choose_goa_folders") as choose:
        dialog._nc_setup_dialog_response(None, "goa:0")
        dialog._nc_setup_dialog_response(None, "goa:5")
        dialog._nc_setup_dialog_response(None, "goa:x")
    choose.assert_called_once_with(_account(), dialog)


def test_the_setup_dialog_without_accounts_suggests_the_qr_code(page) -> None:
    dialog = page()
    with patch.object(sw.Adw.AlertDialog, "set_default_response") as default, \
            patch.object(sw.Adw.AlertDialog, "present"):
        dialog._nc_show_setup_dialog(None)
    default.assert_called_once_with("qr")
    assert dialog._nc_setup_accounts == []


# ---------------------------------------------------------------------------
# Folders
# ---------------------------------------------------------------------------

def test_choose_folders_marks_those_in_use(page, gallery_window) -> None:
    from muga import nc_folder_chooser

    dialog = page(folders=["Photos"])
    presented = []
    with patch.object(nc_folder_chooser.NcFolderChooser, "present",
                      lambda self, parent: presented.append((self, parent))), \
            patch.object(nc_folder_chooser.NcFolderChooser, "load", MagicMock()), \
            patch("muga.nextcloud.client_for_settings", return_value="client") as make, \
            patch.object(gallery_window, "add_nc_folders") as add:
        dialog._nc_choose_folders()
        (chooser, parent), = presented
        assert chooser._client_factory() == "client"
        chooser._on_done(["Shared"])
    make.assert_called_once_with(gallery_window.settings)
    assert parent is dialog and chooser.in_use == {"Photos"}
    add.assert_called_once_with(["Shared"])


def test_the_add_folder_button_follows_the_connection(page) -> None:
    dialog = page(folders=["Photos"], initial="folders")
    assert dialog._nc_add_folder_btn.get_visible()
    dialog.settings.nextcloud_enabled = False
    dialog._sync_nc_add_folder_btn()
    assert not dialog._nc_add_folder_btn.get_visible()


def test_every_folder_is_a_row_of_the_folder_list(page) -> None:
    dialog = page(folders=["Photos", "Photos/Holidays"], initial="folders")
    keys = dialog._available_media_keys()
    assert "nextcloud" in keys and "nextcloud:1" in keys
    spec = dialog._row_spec("nextcloud:1")
    assert spec["title"] == "Nextcloud"
    assert spec["path"] == "Nextcloud: /Photos/Holidays"
    assert spec["kind"] == "nextcloud" and spec["removable"]
    assert dialog._row_spec("nextcloud:9") is None
    dialog.settings.nextcloud_enabled = False
    assert dialog._row_spec("nextcloud") is None


def test_removing_a_folder_row_goes_through_the_window(page, gallery_window) -> None:
    dialog = page(folders=["Photos", "Photos/Holidays"], initial="folders")
    with patch.object(gallery_window, "remove_nc_folder") as remove:
        dialog._remove_media_done("cancel", "nextcloud:1")
        dialog._remove_media_done("remove", "nextcloud:1")
    remove.assert_called_once_with("nextcloud:1")


def test_editing_a_folder(page, gallery_window) -> None:
    dialog = page(folders=["Photos", "Shared"], initial="folders")
    with patch.object(sw.Adw.AlertDialog, "present"):
        assert dialog._edit_nc_folder(None, "nextcloud:7") is None
        edit = dialog._edit_nc_folder(None, "nextcloud:1")
    assert edit is not None
    name_row, path_row = sw.Adw.EntryRow(), sw.Adw.EntryRow()
    with patch.object(gallery_window, "update_nc_folder") as update:
        name_row.set_text("  Family pictures ")
        path_row.set_text("/Shared/Family/")
        dialog._edit_nc_folder_done(None, "cancel", "nextcloud:1", name_row, path_row)
        update.assert_not_called()
        dialog._edit_nc_folder_done(None, "save", "nextcloud:1", name_row, path_row)
        update.assert_called_with("nextcloud:1", path="Shared/Family", name="Family pictures")
        # A name left as it was is not touched.
        name_row.set_text("Nextcloud")
        dialog._edit_nc_folder_done(None, "save", "nextcloud:1", name_row, path_row)
        assert update.call_args.kwargs["name"] is None
        # No name at all is the label every folder starts with.
        name_row.set_text("  ")
        dialog._edit_nc_folder_done(None, "save", "nextcloud:1", name_row, path_row)
        assert update.call_args.kwargs["name"] == "Nextcloud"
        # A path another tab already shows is refused; the old one stays.
        path_row.set_text("Photos")
        name_row.set_text("X")
        dialog._edit_nc_folder_done(None, "save", "nextcloud:1", name_row, path_row)
        update.assert_called_with("nextcloud:1", path="Shared", name="X")
        # An empty path keeps the old one too.
        path_row.set_text("")
        dialog._edit_nc_folder_done(None, "save", "nextcloud:1", name_row, path_row)
        update.assert_called_with("nextcloud:1", path="Shared", name="X")
        dialog._edit_nc_folder_done(None, "save", "nextcloud:7", name_row, path_row)
        assert update.call_count == 5


def test_browsing_fills_in_the_path(page, gallery_window) -> None:
    from muga import nc_folder_chooser

    dialog = page(folders=["Photos", "Shared"], initial="folders")
    path_row = sw.Adw.EntryRow()
    presented = []
    with patch.object(nc_folder_chooser.NcFolderChooser, "present",
                      lambda self, parent: presented.append(self)), \
            patch.object(nc_folder_chooser.NcFolderChooser, "load", MagicMock()), \
            patch("muga.nextcloud.client_for_settings", return_value="client"):
        dialog._nc_browse_for_path(None, "nextcloud:1", path_row)
        (chooser,) = presented
        assert chooser._client_factory() == "client"
    assert chooser.multiple is False and chooser.in_use == {"Photos"}
    chooser._on_done(["Shared/Family"])
    assert path_row.get_text() == "Shared/Family"


def test_the_diagnostics_name_the_linked_account_and_folders(page, gallery_window) -> None:
    dialog = page(linked=True, folders=["Photos", "Shared"])
    gallery_window._nc_account_problem = goa.REASON_REMOVED
    text = dialog._diagnostics_text()
    assert "Through Online Accounts: True" in text
    assert "Folders: 2" in text
    assert f"Account problem: {goa.REASON_REMOVED}" in text


def test_a_second_answer_replaces_the_listed_accounts(page) -> None:
    dialog = page()
    dialog._nc_goa_accounts_arrived([_account(), _account("account_2", identity="bob")])
    dialog._nc_goa_accounts_arrived([_account("account_2", identity="bob")])
    assert [r.get_title() for r in _group_rows(dialog)] == ["bob@cloud.example.com"]


def test_the_qr_choice_unlocks_the_manual_fields(page) -> None:
    dialog = page()
    with patch.object(dialog, "_nc_scan_qr") as scan:
        dialog._nc_setup_dialog_response(None, "qr")
    scan.assert_called_once_with(None)
    assert dialog._nc_creds_group.get_visible()


def test_a_manual_connection_is_tested_with_one_folder_listing(page) -> None:
    from muga import nextcloud

    dialog = page()
    done = []
    with patch.object(nextcloud.NextcloudClient, "list_folders", return_value=[]) as listing, \
            patch.object(nextcloud.NextcloudClient, "resolved_user_id", "alice"), \
            patch.object(sw.threading, "Thread",
                         lambda target, daemon: MagicMock(start=target)), \
            patch.object(sw.GLib, "idle_add", lambda fn, *a: done.append(a)), \
            patch.object(Settings, "save_app_password", return_value=True):
        dialog._nc_proceed_connect("https://cloud.example.com", "alice@example.com",
                                   "app-password")
    listing.assert_called_once_with("")
    # The connection test also says who the login signs in as.
    assert done == [("https://cloud.example.com", "alice@example.com", "alice"), (True, "")]
