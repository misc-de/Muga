"""Nextcloud accounts from GNOME Online Accounts.

Two halves: the pure parts (which accounts are offered, the server address
taken from the Files URI, the reasons an account cannot be used) on plain
dicts, and the D-Bus calls against a fake service on a private bus. Nothing
here goes near the session bus — conftest makes sure of that for the whole
suite, and the original _session_bus is only exercised with Gio stubbed out.
"""

from __future__ import annotations

import logging
from unittest.mock import MagicMock, patch

import pytest

from muga import online_accounts as goa
# Captured before conftest swaps it for one that refuses: the real one is
# tested below with Gio stubbed, never against the actual session bus.
from muga.online_accounts import _session_bus as _real_session_bus
from tests import goa_fake


# ---------------------------------------------------------------------------
# Pure parts
# ---------------------------------------------------------------------------

def _account(**kw) -> dict:
    """An unpacked account object, as GetManagedObjects' reply unpacks."""
    account = {
        "Id": kw.pop("id", "account_1"),
        "ProviderType": kw.pop("provider", "owncloud"),
        "Identity": kw.pop("identity", "alice"),
        "PresentationIdentity": kw.pop("presentation", "alice@cloud.example.com"),
        "FilesDisabled": kw.pop("files_disabled", False),
        "AttentionNeeded": kw.pop("attention", False),
    }
    interfaces = {goa.ACCOUNT_IFACE: account}
    # The form the real service hands out (GVFS's scheme, the login in it)
    uri = kw.pop("uri", "davs://alice@cloud.example.com/remote.php/webdav")
    if uri is not None:
        interfaces[goa.FILES_IFACE] = {
            "Uri": uri, "AcceptSslErrors": kw.pop("accept_ssl", False),
        }
    assert not kw, kw
    return interfaces


@pytest.mark.parametrize(("uri", "expected"), [
    ("https://cloud.example.com/remote.php/webdav", "https://cloud.example.com"),
    ("https://cloud.example.com/remote.php/webdav/", "https://cloud.example.com"),
    ("https://cloud.example.com/nextcloud/remote.php/webdav",
     "https://cloud.example.com/nextcloud"),
    ("https://192.0.2.10:8443/remote.php/webdav", "https://192.0.2.10:8443"),
    ("http://cloud.example.com/remote.php/webdav", "http://cloud.example.com"),
    # Something else that is still an address is passed on as it is.
    ("https://cloud.example.com/dav/", "https://cloud.example.com/dav"),
    ("", ""),
    ("   ", ""),
    # What Online Accounts really hands out: GVFS's scheme, the login in it.
    ("davs://alice@cloud.example.com/remote.php/webdav", "https://cloud.example.com"),
    ("davs://alice%40example.com@cloud.example.com/nextcloud/remote.php/webdav",
     "https://cloud.example.com/nextcloud"),
    ("davs://alice@192.0.2.10:8443/remote.php/webdav", "https://192.0.2.10:8443"),
    ("dav://alice@192.0.2.10/remote.php/webdav", "http://192.0.2.10"),
    ("DAVS://alice@cloud.example.com/remote.php/webdav", "https://cloud.example.com"),
    ("davs://cloud.example.com/remote.php/webdav", "https://cloud.example.com"),
    ("davs://alice@/remote.php/webdav", ""),
    ("ftp://cloud.example.com/remote.php/webdav", ""),
    ("https:///remote.php/webdav", ""),
    (None, ""),
])
def test_the_server_address_comes_from_the_files_uri(uri, expected) -> None:
    assert goa.base_url_from_files_uri(uri) == expected


def test_only_nextcloud_accounts_are_listed() -> None:
    objects = {
        "/org/gnome/OnlineAccounts/Accounts/account_1": _account(),
        "/org/gnome/OnlineAccounts/Accounts/account_2": _account(id="account_2", provider="google"),
        "/org/gnome/OnlineAccounts/Manager": {"org.gnome.OnlineAccounts.Manager": {}},
        "/org/gnome/OnlineAccounts/Accounts/broken": "not a dict",
        "/org/gnome/OnlineAccounts/Accounts/no_iface": {goa.ACCOUNT_IFACE: "nope"},
        "/org/gnome/OnlineAccounts/Accounts/no_id": _account(id=""),
    }
    accounts = goa.accounts_from_managed_objects(objects)
    assert [a.id for a in accounts] == ["account_1"]
    account = accounts[0]
    assert account.object_path == "/org/gnome/OnlineAccounts/Accounts/account_1"
    assert account.identity == "alice"
    assert account.server_url == "https://cloud.example.com"
    assert account.label == "alice@cloud.example.com"
    assert account.usable and account.problem is None


def test_an_empty_or_missing_reply_lists_nothing() -> None:
    assert goa.accounts_from_managed_objects({}) == []
    assert goa.accounts_from_managed_objects(None) == []


def test_accounts_are_sorted_as_settings_names_them() -> None:
    objects = {
        "/a": _account(id="a", presentation="zoe@cloud.example.com"),
        "/b": _account(id="b", presentation="Bob@cloud.example.com"),
        "/c": _account(id="c", presentation="alice@cloud.example.com"),
    }
    assert [a.id for a in goa.accounts_from_managed_objects(objects)] == ["c", "b", "a"]


@pytest.mark.parametrize(("kw", "reason"), [
    # The Files interface goes away while the switch is off …
    ({"uri": None}, goa.REASON_FILES_OFF),
    # … and a stale FilesDisabled with the interface still there counts too.
    ({"files_disabled": True}, goa.REASON_FILES_OFF),
    ({"attention": True}, goa.REASON_SIGN_IN),
    ({"accept_ssl": True}, goa.REASON_UNTRUSTED),
    ({"uri": "not a url"}, goa.REASON_FILES_OFF),
    ({"identity": ""}, goa.REASON_FILES_OFF),
])
def test_accounts_that_cannot_be_used_say_why(kw, reason) -> None:
    accounts = goa.accounts_from_managed_objects({"/a": _account(**kw)})
    assert len(accounts) == 1, "an unusable account is still listed"
    assert accounts[0].problem == reason
    assert not accounts[0].usable


def test_files_off_wins_over_the_other_reasons() -> None:
    """With Files off there is nothing to sign in to or to trust."""
    accounts = goa.accounts_from_managed_objects(
        {"/a": _account(files_disabled=True, attention=True, accept_ssl=True)})
    assert accounts[0].problem == goa.REASON_FILES_OFF
    assert accounts[0].accept_ssl_errors is False


def test_the_label_falls_back_to_identity_and_id() -> None:
    accounts = goa.accounts_from_managed_objects({
        "/a": _account(id="a", presentation=""),
        "/b": _account(id="b", presentation="", identity=""),
    })
    assert {a.id: a.label for a in accounts} == {"a": "alice", "b": "b"}


def test_an_account_problem_carries_its_reason() -> None:
    problem = goa.AccountProblem(goa.REASON_REMOVED)
    assert problem.reason == goa.REASON_REMOVED
    assert str(problem) == goa.REASON_REMOVED


def test_the_session_bus_is_reported_missing_as_unavailable() -> None:
    from gi.repository import Gio

    with patch.object(Gio, "bus_get_sync", side_effect=RuntimeError("no bus")):
        with pytest.raises(goa.GoaUnavailable):
            _real_session_bus()
    sentinel = object()
    with patch.object(Gio, "bus_get_sync", return_value=sentinel):
        assert _real_session_bus() is sentinel


def test_conftest_keeps_the_session_bus_out_of_reach() -> None:
    """The guard every other test relies on."""
    with pytest.raises(goa.GoaUnavailable):
        goa._session_bus()
    assert goa.discover_accounts() == []


# ---------------------------------------------------------------------------
# Against a fake service on a private bus
# ---------------------------------------------------------------------------

pytestmark_bus = pytest.mark.skipif(
    not goa_fake.dbus_daemon_available(), reason="dbus-daemon is not installed",
)

ACCOUNT_PATH = "/org/gnome/OnlineAccounts/Accounts/account_1"
OTHER_PATH = "/org/gnome/OnlineAccounts/Accounts/account_2"


@pytest.fixture(scope="module")
def private_bus(tmp_path_factory):
    if not goa_fake.dbus_daemon_available():
        pytest.skip("dbus-daemon is not installed")
    bus = goa_fake.PrivateBus(tmp_path_factory.mktemp("goa-bus"))
    yield bus
    bus.stop()


@pytest.fixture
def client(private_bus):
    connection = private_bus.connect()
    yield connection
    connection.close_sync(None)


@pytest.fixture
def fake_goa(private_bus):
    started = []

    def _start(objects=None, passwords=None):
        service = goa_fake.FakeGoa(private_bus, objects, passwords)
        started.append(service)
        return service

    yield _start
    for service in started:
        service.stop()


@pytestmark_bus
def test_accounts_are_discovered_over_dbus(fake_goa, client) -> None:
    fake_goa({
        ACCOUNT_PATH: goa_fake.account_object("account_1"),
        OTHER_PATH: goa_fake.account_object(
            "account_2", presentation="bob@cloud.example.com", identity="bob",
            uri="https://cloud.example.com/nextcloud/remote.php/webdav"),
        "/org/gnome/OnlineAccounts/Accounts/account_3":
            goa_fake.account_object("account_3", provider="google"),
    })
    accounts = goa.discover_accounts(client)
    assert [(a.id, a.identity, a.server_url) for a in accounts] == [
        ("account_1", "alice", "https://cloud.example.com"),
        ("account_2", "bob", "https://cloud.example.com/nextcloud"),
    ]


@pytestmark_bus
def test_a_missing_service_is_no_accounts(client, caplog) -> None:
    with caplog.at_level(logging.DEBUG, logger="muga.online_accounts"):
        assert goa.discover_accounts(client, timeout_ms=2000) == []
    # Quietly: on a desktop without Online Accounts this is the normal case.
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    with pytest.raises(goa.GoaUnavailable):
        goa.fetch_accounts(client, timeout_ms=2000)


@pytestmark_bus
def test_find_account_returns_a_usable_account(fake_goa, client) -> None:
    fake_goa({ACCOUNT_PATH: goa_fake.account_object("account_1")})
    account = goa.find_account("account_1", client)
    assert account.object_path == ACCOUNT_PATH


@pytestmark_bus
def test_find_account_says_why_it_cannot(fake_goa, client) -> None:
    fake_goa({
        ACCOUNT_PATH: goa_fake.account_object("account_1", uri=None),
        OTHER_PATH: goa_fake.account_object("account_2", attention=True),
    })
    with pytest.raises(goa.AccountProblem) as off:
        goa.find_account("account_1", client)
    assert off.value.reason == goa.REASON_FILES_OFF
    with pytest.raises(goa.AccountProblem) as sign_in:
        goa.find_account("account_2", client)
    assert sign_in.value.reason == goa.REASON_SIGN_IN
    with pytest.raises(goa.AccountProblem) as gone:
        goa.find_account("account_9", client)
    assert gone.value.reason == goa.REASON_REMOVED


@pytestmark_bus
def test_find_account_without_the_service(client) -> None:
    with pytest.raises(goa.AccountProblem) as missing:
        goa.find_account("account_1", client, timeout_ms=2000)
    assert missing.value.reason == goa.REASON_UNAVAILABLE


@pytestmark_bus
def test_the_password_is_fetched_and_never_logged(fake_goa, client, caplog) -> None:
    service = fake_goa({ACCOUNT_PATH: goa_fake.account_object("account_1")},
                       {ACCOUNT_PATH: "s3cret-app-password"})
    with caplog.at_level(logging.DEBUG):
        account = goa.find_account("account_1", client)
        assert goa.get_password(account, client) == "s3cret-app-password"
    assert ("GetPassword", ACCOUNT_PATH) in service.calls
    assert "s3cret-app-password" not in caplog.text


@pytestmark_bus
def test_a_refused_password_asks_for_a_new_sign_in(fake_goa, client, caplog) -> None:
    fake_goa({ACCOUNT_PATH: goa_fake.account_object("account_1"),
              OTHER_PATH: goa_fake.account_object("account_2")},
             {OTHER_PATH: ""})
    accounts = {a.id: a for a in goa.discover_accounts(client)}
    with pytest.raises(goa.AccountProblem) as refused:
        goa.get_password(accounts["account_1"], client)
    assert refused.value.reason == goa.REASON_SIGN_IN
    with pytest.raises(goa.AccountProblem) as empty:
        goa.get_password(accounts["account_2"], client)
    assert empty.value.reason == goa.REASON_SIGN_IN


@pytestmark_bus
def test_get_password_without_the_service(client) -> None:
    """Gone between the listing and the password: a new sign-in would not
    help, so it is not what the user is told to do."""
    account = goa.accounts_from_managed_objects({ACCOUNT_PATH: _account()})[0]
    with pytest.raises(goa.AccountProblem) as missing:
        goa.get_password(account, client, timeout_ms=2000)
    assert missing.value.reason == goa.REASON_UNAVAILABLE


def test_only_the_service_s_own_refusal_means_sign_in_again() -> None:
    from gi.repository import GLib

    assert goa._refused_by_goa(RuntimeError("boom")) is False
    assert goa._refused_by_goa(GLib.Error("plain")) is False


def test_get_password_without_a_session_bus() -> None:
    account = goa.accounts_from_managed_objects({ACCOUNT_PATH: _account()})[0]
    with pytest.raises(goa.AccountProblem) as missing:
        goa.get_password(account)
    assert missing.value.reason == goa.REASON_UNAVAILABLE


@pytestmark_bus
def test_a_nextcloud_client_is_built_from_the_account(fake_goa, client) -> None:
    from muga import nextcloud

    from tests.nc_fake_server import FakeNextcloud

    # Online Accounts' Identity is the login name, here an e-mail address;
    # the server files it under the user id "alice".
    fake_goa({ACCOUNT_PATH: goa_fake.account_object(
        "account_1", identity="alice@example.com",
        uri="https://cloud.example.com/nextcloud/remote.php/webdav")},
        {ACCOUNT_PATH: "app-password"})
    server = FakeNextcloud(login="alice@example.com", user_id="alice", base_path="/nextcloud")
    nc_client = nextcloud.client_for_goa_account("account_1", client)
    try:
        assert nc_client.host == "cloud.example.com"
        assert nc_client.username == "alice@example.com"
        with server.attach(nc_client):
            assert nc_client.dav_root == "/nextcloud/remote.php/dav/files/alice"
            assert nc_client.list_folders("") == [{"name": "Photos", "path": "Photos"}]
        assert nc_client._password == "app-password"
        # The refresher asks the service again, the same way.
        assert nc_client._password_refresher() == "app-password"
    finally:
        nc_client.close()


@pytestmark_bus
def test_client_for_settings_follows_the_linked_account(fake_goa, client) -> None:
    from muga import nextcloud
    from muga.config import Settings

    fake_goa({ACCOUNT_PATH: goa_fake.account_object("account_1")},
             {ACCOUNT_PATH: "app-password"})
    settings = Settings(nextcloud_goa_account_id="account_1",
                        nextcloud_url="https://stale.example.com", nextcloud_user="old")
    settings.load_app_password = MagicMock(side_effect=AssertionError("keyring asked"))
    nc_client = nextcloud.client_for_settings(settings, client)
    try:
        # The account's current address and user, not what settings cached.
        assert nc_client.host == "cloud.example.com"
        assert nc_client.username == "alice"
    finally:
        nc_client.close()


def test_client_for_settings_reads_the_keyring_for_a_manual_connection() -> None:
    from muga import nextcloud
    from muga.config import Settings

    settings = Settings(nextcloud_url="https://cloud.example.com", nextcloud_user="alice")
    with patch.object(Settings, "load_app_password", return_value="pw"):
        nc_client = nextcloud.client_for_settings(settings)
    assert nc_client.username == "alice" and nc_client._password == "pw"
    assert nc_client._password_refresher is None
    with patch.object(Settings, "load_app_password", return_value=""):
        with pytest.raises(goa.AccountProblem) as missing:
            nextcloud.client_for_settings(settings)
    assert missing.value.reason == nextcloud.NO_PASSWORD_REASON
