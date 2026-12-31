"""The gallery's side of Nextcloud accounts from Settings › Online Accounts.

Which account is offered (in a Yes/No question, and only once), what linking
one does to the settings — an id, never a password — what replacing,
unlinking and removing a folder clear, and how an account that stops working
shows up. Headless with a SimpleNamespace ``self`` where the logic is the
point; a real window where the question itself is.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from tests.conftest import requires_display, wait_for_dialog

app_mod = pytest.importorskip("muga.app")

from muga import online_accounts as goa  # noqa: E402
from muga.config import Settings  # noqa: E402

GalleryWindow = app_mod.GalleryWindow


def _account(account_id="account_1", *, identity="alice", server="https://cloud.example.com",
             files=True, attention=False, untrusted=False):
    return goa.GoaAccount(
        id=account_id,
        object_path=f"/org/gnome/OnlineAccounts/Accounts/{account_id}",
        identity=identity,
        presentation_identity=f"{identity}@{server.split('://', 1)[-1]}",
        server_url=server if files else "",
        files_enabled=files,
        attention_needed=attention,
        accept_ssl_errors=untrusted,
    )


@pytest.fixture(autouse=True)
def keyring():
    """No settings.json and no keyring: what would be written is recorded."""
    with patch.object(Settings, "save", autospec=True, return_value=True) as save, \
            patch.object(Settings, "clear_app_password", autospec=True) as clear, \
            patch.object(Settings, "save_app_password", autospec=True,
                         side_effect=AssertionError("a password was stored")):
        yield SimpleNamespace(save=save, clear=clear)


def _settings(**kw) -> Settings:
    base = dict(nextcloud_folders_migrated=True)
    base.update(kw)
    return Settings(**base)


def _win(settings=None, **extra) -> SimpleNamespace:
    win = SimpleNamespace(
        _=lambda s: s,
        _closing=False,
        settings=settings or _settings(),
        category="photos",
        current_folder=None,
        _goa_accounts=[],
        _goa_question=None,
        _something_else_is_open=lambda: False,
        _nc_account_problem="",
        _nc_unreachable=False,
        _settings_page=None,
        _should_merge_nc=lambda: False,
        _cancel_nc_thumb_queue=MagicMock(),
        _set_nc_broken=MagicMock(),
        apply_settings=MagicMock(),
        scanner=SimpleNamespace(missing_root={}),
        database=MagicMock(**{"clear_category.return_value": []}),
        _nc_user_ids={},
        _nc_identity=GalleryWindow._nc_identity,
        is_nc_active=lambda: True,
    )
    for name in ("_sync_nc_state_banner", "_goa_suggestion", "_uses_goa_account",
                 "_ask_about_goa_account", "_on_goa_question_response",
                 "_on_goa_question_closed", "_record_goa_suggested", "_settings_copy",
                 "_apply_nc_change", "_apply_goa_link", "forget_nc_category",
                 "_first_existing_category_of", "_goa_accounts_found",
                 "_set_nc_account_problem", "remember_nc_user_id",
                 "_resolve_goa_user_ids"):
        if name not in extra:
            setattr(win, name, getattr(GalleryWindow, name).__get__(win))
    for key, value in extra.items():
        setattr(win, key, value)
    return win


def _applied(win) -> Settings:
    win.apply_settings.assert_called_once()
    return win.apply_settings.call_args.args[0]


# ---------------------------------------------------------------------------
# What is offered
# ---------------------------------------------------------------------------

def test_the_first_usable_new_account_is_offered() -> None:
    win = _win(_settings(nextcloud_goa_suggested=["account_2"]))
    accounts = [
        _account("account_0", files=False),
        _account("account_1", attention=True),
        _account("account_2"),                       # offered before
        _account("account_3", untrusted=True),
        _account("account_4", identity="bob"),
    ]
    assert win._goa_suggestion(accounts).id == "account_4"


def test_nothing_is_offered_when_nothing_is_usable() -> None:
    win = _win()
    assert win._goa_suggestion([_account(files=False)]) is None
    assert win._goa_suggestion([]) is None


def test_the_linked_account_is_not_offered_again() -> None:
    win = _win(_settings(nextcloud_goa_account_id="account_1",
                         nextcloud_url="https://cloud.example.com", nextcloud_user="alice"))
    assert win._goa_suggestion([_account()]) is None
    assert win._goa_suggestion([_account(), _account("account_2", identity="bob")]).id == "account_2"


@pytest.mark.parametrize(("url", "user", "own_id", "their_id", "uses"), [
    ("https://cloud.example.com", "alice", "alice", "alice", True),
    ("cloud.example.com", "alice", "alice", "alice", True),
    ("HTTPS://Cloud.Example.com/", "alice", "alice", "alice", True),
    # One user: logged in by hand with the id, in Online Accounts by e-mail.
    ("https://cloud.example.com", "alice@example.com", "alice", "alice", True),
    # Two logins that sign in as two users.
    ("https://cloud.example.com", "alice.smith", "alice2", "alice", False),
    # Two logins: until both ids are known, they are different connections.
    ("https://cloud.example.com", "alice@example.com", None, "alice", False),
    ("https://cloud.example.com", "alice@example.com", "alice", None, False),
    # The same login on the same server needs no ids to be the same user.
    ("https://cloud.example.com", "alice", None, None, True),
    # The same login on another install (another server, or a sub-path).
    ("https://other.example.com", "alice", "alice", "alice", False),
    ("https://cloud.example.com/nextcloud", "alice", "alice", "alice", False),
    ("", "", "alice", "alice", False),
])
def test_a_manual_connection_is_the_account_only_with_the_same_user_id(
        url, user, own_id, their_id, uses) -> None:
    win = _win(_settings(nextcloud_url=url, nextcloud_user=user))
    account = _account()
    win.remember_nc_user_id(url, user, own_id)
    win.remember_nc_user_id(account.server_url, account.identity, their_id)
    assert win._uses_goa_account(account) is uses


@pytest.fixture
def question():
    """The Yes/No question, as a recorder: the dialog it would show."""
    dialogs: list[MagicMock] = []

    def make(**kw):
        dialog = MagicMock(**kw)
        dialogs.append(dialog)
        return dialog

    with patch.object(app_mod.Adw, "AlertDialog", side_effect=make):
        yield dialogs


def test_found_accounts_ask_once_with_yes_and_no(keyring, question) -> None:
    win = _win()
    done = MagicMock()
    assert win._goa_accounts_found([_account()], done, ask=True) is False
    (dialog,) = question
    assert dialog.heading == "Use Nextcloud from Online Accounts?"
    assert dialog.body == (
        "Muga can use your Nextcloud alice@cloud.example.com from Settings › "
        "Online Accounts. Choose its folders now?")
    assert [c.args for c in dialog.add_response.call_args_list] == [
        ("no", "No"), ("yes", "Yes"),
    ]
    dialog.set_response_appearance.assert_called_once_with(
        "yes", app_mod.Adw.ResponseAppearance.SUGGESTED)
    dialog.set_default_response.assert_called_once_with("yes")
    dialog.set_close_response.assert_called_once_with("no")
    dialog.present.assert_called_once_with(win)
    assert win._goa_question is dialog
    done.assert_called_once_with([_account()])
    # Recorded as soon as it is asked: answered No, it does not come back.
    assert win.settings.nextcloud_goa_suggested == ["account_1"]
    keyring.save.assert_called_once()


def _answer(win, response: str) -> None:
    """Answer the question on screen the way Adw.AlertDialog does: the
    response, then closed."""
    dialog = win._goa_question
    handler, account = dialog.connect.call_args_list[0].args[1:]
    assert dialog.connect.call_args_list[0].args[0] == "response"
    handler(dialog, response, account)
    signal, closed = dialog.connect.call_args_list[1].args
    assert signal == "closed"
    closed(dialog)


def test_yes_opens_the_chooser_for_the_account(question) -> None:
    choose = MagicMock()
    win = _win(choose_goa_folders=choose)
    win._goa_accounts_found([_account()], ask=True)
    _answer(win, "yes")
    choose.assert_called_once_with(_account())
    assert win._goa_question is None


def test_no_does_nothing_but_remember_the_question(keyring, question) -> None:
    choose = MagicMock()
    win = _win(choose_goa_folders=choose)
    win._goa_accounts_found([_account()], ask=True)
    _answer(win, "no")
    choose.assert_not_called()
    win.apply_settings.assert_not_called()
    assert win._goa_question is None
    assert win.settings.nextcloud_goa_suggested == ["account_1"]
    keyring.save.assert_called_once()


def test_yes_after_the_window_closed_does_nothing(question) -> None:
    choose = MagicMock()
    win = _win(choose_goa_folders=choose)
    win._goa_accounts_found([_account()], ask=True)
    win._closing = True
    _answer(win, "yes")
    choose.assert_not_called()


def test_a_closed_question_of_another_window_is_not_this_one(question) -> None:
    win = _win()
    win._goa_accounts_found([_account()], ask=True)
    GalleryWindow._on_goa_question_closed(win, MagicMock())
    assert win._goa_question is question[0]


def test_only_the_lookup_at_start_asks(question) -> None:
    """The settings page looks the accounts up as well; that only lists them."""
    win = _win()
    win._goa_accounts_found([_account()], MagicMock())
    assert question == []
    assert win.settings.nextcloud_goa_suggested == []


def test_an_account_is_not_asked_about_twice(keyring, question) -> None:
    settings = _settings()
    _win(settings)._goa_accounts_found([_account()], ask=True)
    restarted = _win(settings)
    restarted._goa_accounts_found([_account()], ask=True)
    assert len(question) == 1
    assert restarted._goa_question is None
    keyring.save.assert_called_once()


def test_one_question_at_a_time_the_rest_waits_for_the_next_start(question) -> None:
    settings = _settings()
    accounts = [_account(), _account("account_2", identity="bob")]
    win = _win(settings)
    win._goa_accounts_found(accounts, ask=True)
    # A second lookup while the first question is up asks nothing more.
    win._goa_accounts_found(accounts, ask=True)
    assert len(question) == 1
    assert settings.nextcloud_goa_suggested == ["account_1"]
    _win(settings)._goa_accounts_found(accounts, ask=True)
    assert len(question) == 2
    assert "bob@cloud.example.com" in question[1].body
    assert settings.nextcloud_goa_suggested == ["account_1", "account_2"]


def test_nothing_is_asked_over_the_settings_or_another_dialog(question) -> None:
    settings = _settings()
    busy = _win(settings, _something_else_is_open=lambda: True)
    busy._goa_accounts_found([_account()], ask=True)
    # Skipped, not recorded: the next start asks.
    assert question == []
    assert settings.nextcloud_goa_suggested == []
    _win(settings)._goa_accounts_found([_account()], ask=True)
    assert len(question) == 1


def test_nothing_is_asked_without_a_new_usable_account(question) -> None:
    win = _win(_settings(nextcloud_goa_account_id="account_1",
                         nextcloud_url="https://cloud.example.com", nextcloud_user="alice"))
    win._goa_accounts_found([_account(), _account("account_2", files=False)], ask=True)
    assert question == []


def test_recording_an_offer_reaches_an_open_settings_page(keyring) -> None:
    page = SimpleNamespace(settings=_settings())
    win = _win(_settings_page=page, _nc_state_banner=None)
    win._record_goa_suggested(_account())
    assert page.settings.nextcloud_goa_suggested == ["account_1"]
    win._record_goa_suggested(_account())
    keyring.save.assert_called_once()


def test_found_accounts_after_closing_are_dropped(question) -> None:
    win = _win(_closing=True)
    done = MagicMock()
    win._goa_accounts_found([_account()], done, ask=True)
    assert question == []
    assert win._goa_accounts == []
    done.assert_not_called()


def test_the_lookup_runs_off_the_main_thread_once_mapped() -> None:
    win = _win(disconnect=MagicMock(), refresh_goa_accounts=MagicMock())
    win._first_map_handler = 7
    GalleryWindow._on_first_map(win)
    win.disconnect.assert_called_once_with(7)
    win.refresh_goa_accounts.assert_called_once_with(ask=True)
    GalleryWindow._on_first_map(win)
    win.disconnect.assert_called_once()


def test_refresh_goa_accounts_hands_the_list_back_to_the_main_loop() -> None:
    win = _win(_goa_accounts_found=MagicMock())
    done = MagicMock()

    class _Inline:
        def __init__(self, target, daemon):
            self._target = target

        def start(self):
            self._target()

    with patch.object(app_mod.threading, "Thread", _Inline), \
            patch.object(goa, "discover_accounts", return_value=[_account()]), \
            patch.object(app_mod.GLib, "idle_add", lambda fn, *a: fn(*a)):
        GalleryWindow.refresh_goa_accounts(win, on_done=done)
        GalleryWindow.refresh_goa_accounts(win, ask=True)
    # Nothing to compare against: no connection made by hand.
    assert [c.args for c in win._goa_accounts_found.call_args_list] == [
        ([_account()], done, {}, False), ([_account()], None, {}, True),
    ]


# ---------------------------------------------------------------------------
# Linking an account
# ---------------------------------------------------------------------------

def test_linking_stores_the_account_id_and_the_folders_but_no_password(keyring) -> None:
    win = _win()
    GalleryWindow.link_goa_account(win, _account(), ["Photos", "Photos/Holidays"])
    new = _applied(win)
    assert new.nextcloud_goa_account_id == "account_1"
    assert new.nextcloud_url == "https://cloud.example.com"
    assert new.nextcloud_user == "alice"
    assert new.nextcloud_enabled and new.nextcloud_session_active
    # Each labelled "Nextcloud", not after its folder.
    assert [(e["key"], e["path"], e["name"]) for e in new.nextcloud_folders] == [
        ("nextcloud", "Photos", "Nextcloud"), ("nextcloud:1", "Photos/Holidays", "Nextcloud"),
    ]
    assert new.nextcloud_goa_suggested == ["account_1"]
    assert "password" not in repr(new.__dict__).lower()
    # Nothing was there to clear, and nothing goes into the keyring.
    keyring.clear.assert_not_called()


def test_linking_the_account_already_used_by_hand_adds_to_its_folders(keyring) -> None:
    settings = _settings(nextcloud_url="https://cloud.example.com", nextcloud_user="alice",
                         nextcloud_enabled=True)
    settings.add_nc_folders(["Photos"])
    win = _win(settings)
    # Both sign in as the same user id: the same connection.
    win.remember_nc_user_id("https://cloud.example.com", "alice", "alice")
    win.remember_nc_user_id(_account().server_url, _account().identity, "alice")
    GalleryWindow.link_goa_account(win, _account(), ["Shared"])
    new = _applied(win)
    assert [e["path"] for e in new.nextcloud_folders] == ["Photos", "Shared"]
    # The keyring copy of the manual connection is not needed any more.
    keyring.clear.assert_called_once_with(settings)
    win.database.clear_category.assert_not_called()


def test_linking_another_account_asks_first(monkeypatch, keyring) -> None:
    settings = _settings(nextcloud_url="https://other.example.com", nextcloud_user="bob",
                         nextcloud_enabled=True)
    settings.add_nc_folders(["Old"])
    win = _win(settings)
    dialogs = []

    class _Dialog:
        def __init__(self, heading, body):
            self.heading, self.body = heading, body
            self.handlers = []
            dialogs.append(self)

        def add_response(self, *_a): pass
        def set_default_response(self, *_a): pass
        def set_close_response(self, *_a): pass
        def set_response_appearance(self, *_a): pass
        def connect(self, _sig, fn): self.handlers.append(fn)
        def present(self, _parent): pass

    monkeypatch.setattr(app_mod.Adw, "AlertDialog", _Dialog)
    GalleryWindow.link_goa_account(win, _account(), ["Photos"], parent="settings")
    win.apply_settings.assert_not_called()
    (dialog,) = dialogs
    assert "https://other.example.com" in dialog.body and "bob" in dialog.body
    assert "alice@cloud.example.com" in dialog.body

    dialog.handlers[0](dialog, "cancel")
    win.apply_settings.assert_not_called()

    dialog.handlers[0](dialog, "replace")
    new = _applied(win)
    assert [e["path"] for e in new.nextcloud_folders] == ["Photos"]
    assert new.nextcloud_user == "alice"
    win.database.clear_category.assert_called_once_with("nextcloud")
    keyring.clear.assert_called_once_with(settings)


def test_the_settings_copy_does_not_share_lists() -> None:
    settings = _settings(nextcloud_url="https://cloud.example.com", nextcloud_user="alice")
    settings.add_nc_folders(["A"])
    win = _win(settings)
    new = win._settings_copy()
    new.add_nc_folders(["B"])
    new.nextcloud_goa_suggested.append("x")
    new.sort_modes["nextcloud"] = "name"
    assert [e["path"] for e in settings.nextcloud_folders] == ["A"]
    assert settings.nextcloud_goa_suggested == []
    assert "nextcloud" not in settings.sort_modes


def test_a_change_is_passed_on_to_an_open_settings_page() -> None:
    page = MagicMock()
    win = _win(_settings_page=page, _nc_state_banner=None)
    win._apply_nc_change(win._settings_copy())
    page.adopt_nc_settings.assert_called_once()


# ---------------------------------------------------------------------------
# Folders and unlinking
# ---------------------------------------------------------------------------

def _linked_win(*paths, **extra):
    settings = _settings(nextcloud_goa_account_id="account_1",
                         nextcloud_url="https://cloud.example.com",
                         nextcloud_user="alice", nextcloud_enabled=True)
    settings.add_nc_folders(list(paths))
    return _win(settings, **extra)


def test_adding_folders_applies_only_a_real_change() -> None:
    win = _linked_win("A")
    assert GalleryWindow.add_nc_folders(win, ["A"]) == []
    win.apply_settings.assert_not_called()
    assert GalleryWindow.add_nc_folders(win, ["B"]) == ["nextcloud:1"]
    assert [(e["path"], e["name"]) for e in _applied(win).nextcloud_folders] == [
        ("A", "Nextcloud"), ("B", "Nextcloud"),
    ]


def test_renaming_a_folder_keeps_its_rows() -> None:
    win = _linked_win("A")
    GalleryWindow.update_nc_folder(win, "nextcloud", name="Mine")
    assert _applied(win).nc_folder("nextcloud")["name"] == "Mine"
    win.database.clear_category.assert_not_called()


def test_moving_a_folder_starts_it_over() -> None:
    win = _linked_win("A")
    GalleryWindow.update_nc_folder(win, "nextcloud", path="B")
    assert _applied(win).nc_folder("nextcloud")["path"] == "B"
    win.database.clear_category.assert_called_once_with("nextcloud")


def test_removing_a_folder_clears_only_its_rows() -> None:
    win = _linked_win("A", "B", category="nextcloud:1")
    GalleryWindow.remove_nc_folder(win, "nextcloud:1")
    new = _applied(win)
    assert new.nc_category_keys() == ["nextcloud"]
    win.database.clear_category.assert_called_once_with("nextcloud:1")
    # Away from the tab that went.
    assert win.category != "nextcloud:1" and win.current_folder is None


def test_removing_an_unknown_folder_does_nothing() -> None:
    win = _linked_win("A")
    GalleryWindow.remove_nc_folder(win, "nextcloud:7")
    win.apply_settings.assert_not_called()


def test_removing_a_folder_from_another_tab_stays_there() -> None:
    win = _linked_win("A", "B", category="videos")
    GalleryWindow.remove_nc_folder(win, "nextcloud:1")
    assert win.category == "videos"


def test_unlinking_drops_the_connection_and_its_folders(keyring) -> None:
    win = _linked_win("A", "B", category="nextcloud", _nc_session_active=True)
    GalleryWindow.unlink_nc_account(win)
    new = _applied(win)
    assert new.nextcloud_goa_account_id == ""
    assert new.nextcloud_url == "" and new.nextcloud_user == ""
    assert not new.nextcloud_enabled
    assert new.nextcloud_folders == []
    assert [c.args[0] for c in win.database.clear_category.call_args_list] == [
        "nextcloud", "nextcloud:1",
    ]
    assert not win.category.startswith("nextcloud")
    # Settings › Online Accounts is not Muga's to change.
    keyring.clear.assert_not_called()


def test_unlinking_from_a_local_tab_stays_there() -> None:
    win = _linked_win("A", category="videos", _nc_session_active=True)
    GalleryWindow.unlink_nc_account(win)
    assert win.category == "videos"


def test_the_first_category_falls_back_to_the_overview() -> None:
    win = _win()
    empty = SimpleNamespace(categories=lambda: [])
    assert win._first_existing_category_of(empty) == "pictures"


def test_forgetting_a_folder_drops_its_downloads(tmp_path) -> None:
    from muga import nextcloud

    win = _win()
    win.scanner.missing_root["nextcloud:1"] = "B"
    only_here = "nextcloud://remote.php/dav/files/alice/B/x.jpg"
    win.database.clear_category.return_value = [only_here]
    with patch.object(nextcloud, "_NC_CACHE", tmp_path):
        cached = nextcloud.cache_file_for("/remote.php/dav/files/alice/B/x.jpg")
        cached.write_bytes(b"x")
        keep = tmp_path / "remote.php_dav_files_alice_A_y.jpg"
        keep.write_bytes(b"y")
        GalleryWindow.forget_nc_category(win, "nextcloud:1")
    assert not cached.exists() and keep.exists()
    assert "nextcloud:1" not in win.scanner.missing_root


def test_forgetting_survives_a_cache_file_that_cannot_go(tmp_path) -> None:
    from muga import nextcloud

    win = _win()
    win.database.clear_category.return_value = ["nextcloud://remote.php/dav/files/alice/x.jpg"]
    with patch.object(nextcloud, "_NC_CACHE", tmp_path), \
            patch("pathlib.Path.unlink", side_effect=OSError("busy")) as unlink:
        GalleryWindow.forget_nc_category(win, "nextcloud")
    unlink.assert_called_once()


# ---------------------------------------------------------------------------
# An account that stops working
# ---------------------------------------------------------------------------

def test_an_account_problem_trips_the_breaker_and_says_why() -> None:
    win = _win()
    scheduled = []
    with patch.object(app_mod.GLib, "idle_add", lambda fn, *a: scheduled.append((fn, a))):
        GalleryWindow._on_nc_account_problem(win, goa.AccountProblem(goa.REASON_REMOVED))
    assert win._nc_unreachable is True
    win._cancel_nc_thumb_queue.assert_called_once()
    assert scheduled == [(win._set_nc_account_problem, (goa.REASON_REMOVED,))]


def test_the_problem_banner_shows_on_nextcloud_tabs_only() -> None:
    state = MagicMock()
    win = _win(_nc_state_banner=state, category="nextcloud:1")
    win._set_nc_account_problem(goa.REASON_FILES_OFF)
    assert win._nc_account_problem == goa.REASON_FILES_OFF
    win._set_nc_broken.assert_called_once_with(True, goa.REASON_FILES_OFF)
    state.set_title.assert_called_with(goa.REASON_FILES_OFF)
    state.set_revealed.assert_called_with(True)

    win.category = "videos"
    win._sync_nc_state_banner()
    state.set_revealed.assert_called_with(False)

    # The Overview shows it when it folds Nextcloud in.
    win.category = "pictures"
    win._should_merge_nc = lambda: True
    win._sync_nc_state_banner()
    state.set_revealed.assert_called_with(True)


def test_the_problem_banner_goes_once_a_sync_works() -> None:
    state = MagicMock()
    win = _win(_nc_state_banner=state, category="nextcloud")
    win._nc_account_problem = goa.REASON_SIGN_IN
    assert GalleryWindow._clear_nc_account_problem(win) is False
    assert win._nc_account_problem == ""
    state.set_revealed.assert_called_with(False)


def test_problem_updates_after_closing_are_ignored() -> None:
    win = _win(_closing=True)
    assert win._set_nc_account_problem(goa.REASON_REMOVED) is False
    assert GalleryWindow._clear_nc_account_problem(win) is False
    assert win._nc_account_problem == ""


def test_an_untranslated_problem_is_still_reported() -> None:
    win = _win()
    with patch.object(app_mod.GLib, "idle_add", MagicMock()):
        GalleryWindow._on_nc_account_problem(win, RuntimeError("odd"))
    assert win._nc_unreachable is True


# ---------------------------------------------------------------------------
# The scan, with several folders
# ---------------------------------------------------------------------------

def _scan_win(settings, **extra):
    defaults = dict(
        _=lambda s: s,
        _closing=False,
        category="photos",
        settings=settings,
        scanner=MagicMock(**{"scan.return_value": False,
                             "scan_nc_structure.return_value": True}),
        is_nc_active=lambda: True,
        _should_merge_nc=lambda: False,
        refresh=MagicMock(),
        _set_nc_syncing=MagicMock(),
        _set_nc_broken=MagicMock(),
        _reenable_refresh_button=MagicMock(),
        _on_nc_sync_failed=MagicMock(),
        _on_nc_account_problem=MagicMock(),
        _clear_nc_account_problem=MagicMock(),
        _nc_account_problem="",
        _nc_unreachable=False,
        evict_cache_async=MagicMock(),
        remember_nc_user_id=MagicMock(),
    )
    defaults.update(extra)
    return SimpleNamespace(**defaults)


def _run_scan(win, scope=None):
    scheduled = []
    with patch.object(app_mod.GLib, "idle_add",
                      side_effect=lambda fn, *a, **kw: scheduled.append((fn, a))):
        GalleryWindow._scan_thread(win, None, scope)
    return scheduled


def _three_folders(**kw) -> Settings:
    settings = _settings(nextcloud_url="https://cloud.example.com", nextcloud_user="alice",
                         nextcloud_enabled=True, **kw)
    settings.add_nc_folders(["A", "B", "C"])
    return settings


def test_a_full_scan_walks_every_folder() -> None:
    win = _scan_win(_three_folders())
    client = MagicMock()
    with patch("muga.nextcloud.client_for_settings", return_value=client):
        _run_scan(win)
    assert [c.args for c in win.scanner.scan_nc_structure.call_args_list] == [
        (client, "A", "nextcloud"), (client, "B", "nextcloud:1"), (client, "C", "nextcloud:2"),
    ]


def test_refreshing_a_nextcloud_tab_walks_only_that_folder() -> None:
    win = _scan_win(_three_folders(), category="nextcloud:1")
    client = MagicMock()
    with patch("muga.nextcloud.client_for_settings", return_value=client):
        _run_scan(win, "current")
    assert [c.args for c in win.scanner.scan_nc_structure.call_args_list] == [
        (client, "B", "nextcloud:1"),
    ]


def test_a_failed_folder_stops_the_others_on_the_same_server() -> None:
    win = _scan_win(_three_folders())
    win.scanner.scan_nc_structure.side_effect = ConnectionError("refused")
    with patch("muga.nextcloud.client_for_settings", return_value=MagicMock()):
        _run_scan(win)
    assert win.scanner.scan_nc_structure.call_count == 1
    win._on_nc_sync_failed.assert_called_once()


def test_an_unusable_linked_account_is_reported_not_scanned() -> None:
    win = _scan_win(_three_folders(nextcloud_goa_account_id="account_1"))
    problem = goa.AccountProblem(goa.REASON_REMOVED)
    with patch("muga.nextcloud.client_for_settings", side_effect=problem):
        _run_scan(win)
    win._on_nc_account_problem.assert_called_once_with(problem)
    win.scanner.scan_nc_structure.assert_not_called()


def test_a_working_sync_clears_an_account_problem() -> None:
    win = _scan_win(_three_folders(), _nc_account_problem=goa.REASON_SIGN_IN)
    with patch("muga.nextcloud.client_for_settings", return_value=MagicMock()):
        scheduled = _run_scan(win)
    assert (win._clear_nc_account_problem, ()) in scheduled


def test_a_missing_keyring_password_keeps_its_old_message() -> None:
    from muga import nextcloud

    win = _scan_win(_three_folders())
    with patch("muga.nextcloud.client_for_settings",
               side_effect=goa.AccountProblem(nextcloud.NO_PASSWORD_REASON)):
        scheduled = _run_scan(win)
    assert (win._set_nc_broken, (True, "No Nextcloud password could be read")) in scheduled
    win._on_nc_account_problem.assert_not_called()


# ---------------------------------------------------------------------------
# On a real window
# ---------------------------------------------------------------------------

@requires_display
def test_the_question_on_a_real_window(gallery_window) -> None:
    win = gallery_window
    with patch.object(Settings, "save", return_value=True), \
            patch.object(GalleryWindow, "choose_goa_folders") as choose:
        win.settings.nextcloud_goa_suggested = []
        win.settings.nextcloud_goa_account_id = ""
        win.settings.nextcloud_url = ""
        win.present()
        win._goa_accounts_found([_account()], ask=True)
        dialog = win._goa_question
        assert isinstance(dialog, app_mod.Adw.AlertDialog)
        assert dialog.get_heading() == "Use Nextcloud from Online Accounts?"
        assert "alice@cloud.example.com" in dialog.get_body()
        assert dialog.get_default_response() == "yes"
        assert dialog.get_close_response() == "no"
        assert dialog.get_response_appearance("yes") == app_mod.Adw.ResponseAppearance.SUGGESTED
        assert dialog.get_response_label("no") == "No"
        dialog.emit("response", "yes")
        choose.assert_called_once_with(_account())
        wait_for_dialog(dialog)
        dialog.force_close()
        assert win._goa_question is None


@requires_display
def test_what_counts_as_something_else_open(gallery_window) -> None:
    win = gallery_window
    assert win._something_else_is_open() is False
    win._settings_page = MagicMock()
    assert win._something_else_is_open() is True
    win._settings_page = None
    other = app_mod.Gtk.Window(transient_for=win)
    try:
        other.set_visible(True)
        assert win._something_else_is_open() is True
    finally:
        other.destroy()
    assert win._something_else_is_open() is False
    with patch.object(GalleryWindow, "get_visible_dialog", return_value=MagicMock()):
        assert win._something_else_is_open() is True


@requires_display
def test_choosing_folders_opens_the_chooser_for_the_account(gallery_window) -> None:
    from muga import nc_folder_chooser

    client = MagicMock(resolved_user_id="alice")
    presented = []
    with patch.object(nc_folder_chooser.NcFolderChooser, "present",
                      lambda self, parent: presented.append(self)), \
            patch.object(nc_folder_chooser.NcFolderChooser, "load", MagicMock()), \
            patch("muga.nextcloud.client_for_goa_account", return_value=client) as make:
        gallery_window.choose_goa_folders(_account())
        (chooser,) = presented
        assert chooser._client_factory() is client
    make.assert_called_once_with("account_1")
    assert chooser.current_page.page.get_title() == "alice@cloud.example.com"
    with patch.object(GalleryWindow, "link_goa_account") as link:
        chooser._on_done(["Photos"])
    link.assert_called_once_with(_account(), ["Photos"], None)
    # Listing told the client the account's user id; linking compares by it.
    key = GalleryWindow._nc_identity(_account().server_url, _account().identity)
    assert gallery_window._nc_user_ids[key] == "alice"


# ---------------------------------------------------------------------------
# Learning the user ids a comparison needs
# ---------------------------------------------------------------------------

def _id_client(user_id=None, error=None):
    client = MagicMock()
    if error is not None:
        type(client).user_id = property(lambda _self: (_ for _ in ()).throw(error))
    else:
        client.user_id = user_id
    return client


def _manual_win(**extra):
    settings = _settings(nextcloud_url="https://cloud.example.com",
                         nextcloud_user="alice@example.com", nextcloud_enabled=True)
    return _win(settings, **extra)


def test_both_user_ids_are_learned_for_an_account_on_the_same_server() -> None:
    win = _manual_win()
    own, theirs = _id_client("alice"), _id_client("alice")
    other_server = _account("account_9", server="https://other.example.com")
    with patch("muga.nextcloud.client_for_settings", return_value=own), \
            patch("muga.nextcloud.client_for_goa_account", return_value=theirs) as goa_client:
        found = win._resolve_goa_user_ids(
            [_account(), _account("account_2", files=False), other_server])
    goa_client.assert_called_once_with("account_1")
    assert found == {
        GalleryWindow._nc_identity("https://cloud.example.com", "alice@example.com"): "alice",
        GalleryWindow._nc_identity("https://cloud.example.com", "alice"): "alice",
    }
    own.close.assert_called_once()
    theirs.close.assert_called_once()
    # And with both known, they are one connection.
    win._goa_accounts_found([_account()], None, found)
    assert win._uses_goa_account(_account())


def test_known_user_ids_are_not_asked_again() -> None:
    win = _manual_win()
    win.remember_nc_user_id("https://cloud.example.com", "alice@example.com", "alice")
    win.remember_nc_user_id("https://cloud.example.com", "alice", "alice")
    with patch("muga.nextcloud.client_for_settings") as own, \
            patch("muga.nextcloud.client_for_goa_account") as theirs:
        assert win._resolve_goa_user_ids([_account()]) == {}
    own.assert_not_called()
    theirs.assert_not_called()


def test_a_user_id_that_cannot_be_learned_is_left_out() -> None:
    win = _manual_win()
    failing = _id_client(error=ConnectionRefusedError("down"))
    with patch("muga.nextcloud.client_for_settings", return_value=failing), \
            patch("muga.nextcloud.client_for_goa_account",
                  side_effect=goa.AccountProblem(goa.REASON_SIGN_IN)):
        assert win._resolve_goa_user_ids([_account()]) == {}
    failing.close.assert_called_once()


@pytest.mark.parametrize("case", ["linked", "no_manual", "inactive", "gate_breaks",
                                  "other_server", "same_login"])
def test_nothing_is_asked_without_a_reason(case) -> None:
    win = _manual_win()
    accounts = [_account()]
    if case == "linked":
        win.settings.nextcloud_goa_account_id = "account_1"
    elif case == "no_manual":
        win.settings.nextcloud_url = ""
    elif case == "inactive":
        win.is_nc_active = lambda: False
    elif case == "gate_breaks":
        win.is_nc_active = MagicMock(side_effect=RuntimeError("odd"))
    elif case == "same_login":
        accounts = [_account(identity="alice@example.com")]
    else:
        accounts = [_account(server="https://other.example.com")]
    with patch("muga.nextcloud.client_for_settings") as own, \
            patch("muga.nextcloud.client_for_goa_account") as theirs:
        assert win._resolve_goa_user_ids(accounts) == {}
    own.assert_not_called()
    theirs.assert_not_called()


def test_an_empty_user_id_is_not_remembered() -> None:
    win = _win()
    assert win.remember_nc_user_id("https://cloud.example.com", "alice", None) is False
    assert win._nc_user_ids == {}


def test_a_sync_remembers_who_the_connection_signs_in_as() -> None:
    win = _scan_win(_three_folders())
    client = MagicMock(resolved_user_id="alice")
    with patch("muga.nextcloud.client_for_settings", return_value=client):
        scheduled = _run_scan(win)
    assert (win.remember_nc_user_id,
            ("https://cloud.example.com", "alice", "alice")) in scheduled
