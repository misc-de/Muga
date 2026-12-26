"""The user id behind a Nextcloud login.

Online Accounts and the login QR code carry the *login name* — what the user
typed at the Nextcloud login, an e-mail address or an LDAP name — but the
files live under the user *id*: /remote.php/dav/files/<id>/. The client asks
the server once (current-user-principal) and builds every path from the
answer, while Basic auth keeps sending the login name. For a login that is
the id, nothing changes: same paths, same index rows, same cache files.
"""

from __future__ import annotations

import threading
import time

import pytest

nc = pytest.importorskip("muga.nextcloud")

from tests.conftest import requires_display  # noqa: E402
from tests.nc_fake_server import FakeNextcloud, _Response  # noqa: E402

LOGIN = "alice@example.com"


def _client(server: FakeNextcloud, url="https://cloud.example.com"):
    return nc.NextcloudClient(url, server.login, server.password)


# ---------------------------------------------------------------------------
# Asking the server
# ---------------------------------------------------------------------------

def test_an_e_mail_login_is_filed_under_its_user_id() -> None:
    server = FakeNextcloud(login=LOGIN, user_id="alice")
    client = _client(server)
    assert client.resolved_user_id is None
    with server.attach(client):
        assert client.user_id == "alice"
        assert client.dav_root == "/remote.php/dav/files/alice"
    assert client.resolved_user_id == "alice"
    assert client.username == LOGIN, "Basic auth keeps the login name"
    (method, path, headers), = server.requests
    assert (method, path, headers["Depth"]) == ("PROPFIND", "/remote.php/dav/", "0")
    assert b"current-user-principal" in nc._PRINCIPAL_BODY.encode()


def test_the_user_id_is_asked_once_per_client() -> None:
    server = FakeNextcloud(login=LOGIN)
    client = _client(server)
    with server.attach(client):
        client.list_folders("")
        client.list_folders("Photos")
        client.dav_root
    assert server.count("PROPFIND", "/remote.php/dav/") == 1


def test_threads_share_one_answer() -> None:
    """The client is used from the scan thread and several preview workers."""
    server = FakeNextcloud(login=LOGIN)
    real = server.handle

    def slow(method, path, headers):
        if path == "/remote.php/dav/":
            time.sleep(0.05)
        return real(method, path, headers)

    server.handle = slow
    client = _client(server)
    seen = []
    with server.attach(client):
        threads = [threading.Thread(target=lambda: seen.append(client.user_id))
                   for _ in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(5)
    assert seen == ["alice"] * 6
    assert server.count("PROPFIND", "/remote.php/dav/") == 1


def test_a_sub_path_install_and_an_encoded_id() -> None:
    server = FakeNextcloud(login="Alice Smith", user_id="Alice Smith", base_path="/nextcloud")
    client = _client(server, "https://cloud.example.com/nextcloud")
    with server.attach(client):
        assert client.user_id == "Alice Smith"
        assert client.list_folders("") == [{"name": "Photos", "path": "Photos"}]
    assert server.requests[0][1] == "/nextcloud/remote.php/dav/"


def test_an_absolute_principal_href_is_read_too() -> None:
    body = (b'<?xml version="1.0"?><d:multistatus xmlns:d="DAV:"><d:response><d:propstat>'
            b"<d:prop><d:current-user-principal><d:href>"
            b"https://cloud.example.com/remote.php/dav/principals/users/alice/"
            b"</d:href></d:current-user-principal></d:prop></d:propstat></d:response>"
            b"</d:multistatus>")
    server = FakeNextcloud(login=LOGIN, principal=body)
    client = _client(server)
    with server.attach(client):
        assert client.user_id == "alice"


# ---------------------------------------------------------------------------
# When the server does not say
# ---------------------------------------------------------------------------

_UNAUTHENTICATED = (b'<?xml version="1.0"?><d:multistatus xmlns:d="DAV:"><d:response>'
                    b"<d:propstat><d:prop><d:current-user-principal><d:unauthenticated/>"
                    b"</d:current-user-principal></d:prop></d:propstat></d:response>"
                    b"</d:multistatus>")


def _principal_href(href: str) -> bytes:
    return ('<?xml version="1.0"?><d:multistatus xmlns:d="DAV:"><d:response><d:propstat>'
            f"<d:prop><d:current-user-principal><d:href>{href}</d:href>"
            "</d:current-user-principal></d:prop></d:propstat></d:response>"
            "</d:multistatus>").encode()


@pytest.mark.parametrize("principal", [
    404, 405, 500,
    b"<not xml",
    _UNAUTHENTICATED,
    _principal_href("/remote.php/dav/principals/groups/admin/"),
    _principal_href("/remote.php/dav/principals/users/"),
    _principal_href("/remote.php/dav/principals/users/alice/calendar/"),
])
def test_the_login_name_is_the_fallback(principal) -> None:
    server = FakeNextcloud(login="alice", user_id="alice", principal=principal)
    client = _client(server)
    with server.attach(client):
        assert client.user_id == "alice"
        # And it is kept: an old server is not asked at every request.
        client.list_folders("")
    assert server.count("PROPFIND", "/remote.php/dav/") == 1


def test_a_refused_password_is_raised_not_guessed() -> None:
    server = FakeNextcloud(login=LOGIN)
    client = nc.NextcloudClient("https://cloud.example.com", LOGIN, "wrong")
    with server.attach(client):
        with pytest.raises(PermissionError):
            client.user_id
        with pytest.raises(PermissionError):
            client.list_folders("")
    assert client.resolved_user_id is None


def test_an_unreachable_server_is_asked_again_later() -> None:
    server = FakeNextcloud(login=LOGIN)
    client = _client(server)
    real = server.handle
    calls = []

    def flaky(method, path, headers):
        calls.append(path)
        if len(calls) == 1:
            raise ConnectionRefusedError("refused")
        return real(method, path, headers)

    server.handle = flaky
    with server.attach(client):
        with pytest.raises(ConnectionRefusedError):
            client.dav_root
        assert client.resolved_user_id is None
        assert client.user_id == "alice"


# ---------------------------------------------------------------------------
# Everything built from it
# ---------------------------------------------------------------------------

def test_listing_a_login_with_an_e_mail_address() -> None:
    server = FakeNextcloud(login=LOGIN, tree={"": ["Photos", "Shared"],
                                              "Photos": ["Photos/2024"]})
    client = _client(server)
    with server.attach(client):
        assert [f["path"] for f in client.list_folders("")] == ["Photos", "Shared"]
        assert client.list_folders("Photos") == [{"name": "2024", "path": "Photos/2024"}]
    listed = [p for m, p, _h in server.requests if m == "PROPFIND"][1:]
    assert listed == ["/remote.php/dav/files/alice/", "/remote.php/dav/files/alice/Photos/"]


def test_list_files_walks_the_user_id_s_folder() -> None:
    server = FakeNextcloud(login=LOGIN)
    client = _client(server)
    with server.attach(client):
        client.list_files("Photos")
    assert server.requests[-1][1] == "/remote.php/dav/files/alice/Photos"
    assert server.requests[-1][2]["Depth"] == "infinity"


def test_a_preview_needs_no_extra_question(tmp_path, monkeypatch) -> None:
    """The path comes from the server's own listing, so it already names the
    user id; the preview is fetched without asking who is signed in."""
    monkeypatch.setattr(nc, "_NC_THUMB", tmp_path)
    server = FakeNextcloud(login=LOGIN)
    client = _client(server)
    with server.attach(client):
        thumb = client.ensure_thumbnail("/remote.php/dav/files/alice/Photos/a.jpg")
    assert thumb and open(thumb, "rb").read() == b"preview:Photos/a.jpg"
    (method, path, _h), = server.requests
    assert path == "/index.php/apps/files/api/v1/thumbnail/256/256/Photos/a.jpg"


def test_a_download_of_a_listed_file(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(nc, "_NC_CACHE", tmp_path)
    server = FakeNextcloud(login=LOGIN)
    client = _client(server)
    with server.attach(client):
        local = client.download_file("/remote.php/dav/files/alice/Photos/a.jpg")
    assert local and open(local, "rb").read() == b"jpeg-bytes"


def test_a_new_folder_is_made_under_the_user_id() -> None:
    server = FakeNextcloud(login=LOGIN, tree={"": []})
    client = _client(server)
    with server.attach(client):
        assert client.mkcol(f"{client.dav_root}/Beach") is True
    assert server.requests[-1][:2] == ("MKCOL", "/remote.php/dav/files/alice/Beach")


@requires_display
def test_the_folder_chooser_lists_an_e_mail_login(gtk_app) -> None:
    from gi.repository import GLib

    from muga.nc_folder_chooser import NcFolderChooser

    server = FakeNextcloud(login=LOGIN)
    client = _client(server)
    with server.attach(client):
        chooser = NcFolderChooser(lambda s: s, lambda: client, on_done=lambda p: None)
        context = GLib.MainContext.default()
        deadline = time.monotonic() + 5
        page = chooser.current_page
        while page.stack.get_visible_child_name() == "loading":
            assert time.monotonic() < deadline, "the listing never came back"
            context.iteration(False)
            time.sleep(0.005)
    assert page.stack.get_visible_child_name() == "list"
    assert list(page.checks) == ["Photos"]


# ---------------------------------------------------------------------------
# A login that is the user id: nothing changes
# ---------------------------------------------------------------------------

def test_a_login_that_is_its_user_id_keeps_every_path(tmp_path, monkeypatch) -> None:
    """Every existing setup: the request paths, the index rows built from the
    listing, and the cache file names are exactly what they were."""
    from muga.database import Database
    from muga.scanner import MediaScanner
    from muga.thumbnails import Thumbnailer

    old_dav_root = "/remote.php/dav/files/alice"   # what the client always built
    server = FakeNextcloud(login="alice", user_id="alice")
    server.files["Photos/2024/b.jpg"] = b"b"
    client = _client(server)

    listing = ('<?xml version="1.0"?><d:multistatus xmlns:d="DAV:"><d:response>'
               f"<d:href>{old_dav_root}/Photos/2024/b.jpg</d:href><d:propstat><d:prop>"
               "<d:getcontentlength>1</d:getcontentlength><d:resourcetype/>"
               "</d:prop></d:propstat></d:response></d:multistatus>").encode()
    real = server.handle

    def handle(method, path, headers):
        if method == "PROPFIND" and headers.get("Depth") == "infinity":
            server.requests.append((method, path, headers))
            return _Response(207, listing)
        return real(method, path, headers)

    server.handle = handle
    db = Database(tmp_path / "index.sqlite3")
    scanner = MediaScanner(db, Thumbnailer())
    with server.attach(client):
        assert client.dav_root == old_dav_root
        scanner.scan_nc_structure(client, "Photos")
    assert server.requests[-1][1] == f"{old_dav_root}/Photos"
    (item,) = db.list_media("nextcloud", media_filter="both")
    assert item.path == nc.nc_path(f"{old_dav_root}/Photos/2024/b.jpg")
    assert item.folder == "2024"
    dav = nc.dav_path_from_nc(item.path)
    assert nc.thumb_file_for(dav).name == "remote.php_dav_files_alice_Photos_2024_b.jpg.jpg"
    assert nc.cache_file_for(dav).name == "remote.php_dav_files_alice_Photos_2024_b.jpg"
    assert client._files_relative(dav) == "Photos/2024/b.jpg"


def test_a_path_outside_the_files_tree_is_passed_on() -> None:
    client = nc.NextcloudClient("https://cloud.example.com", "alice", "pw")
    assert client._files_relative("/elsewhere/a.jpg") == "elsewhere/a.jpg"
    assert client._files_relative("/remote.php/dav/files/alice") == ""
