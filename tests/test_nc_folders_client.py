"""The WebDAV client parts the folder chooser and linked accounts need.

Listing one level of folders (Depth: 1), a server under a sub-path, and the
single retry with a fresh password after a 401 — offline, through a fake
connection as in test_nextcloud_client.
"""

from __future__ import annotations

import io
from unittest.mock import MagicMock, patch

import pytest

nc = pytest.importorskip("muga.nextcloud")

ROOT = "/remote.php/dav/files/alice"


class _Response:
    def __init__(self, status=207, body=b"", headers=None) -> None:
        self.status = status
        self._stream = io.BytesIO(body)
        self._headers = headers or {}

    def getheader(self, name, default=None):
        return self._headers.get(name, default)

    def read(self, size=None):
        return self._stream.read(size) if size else self._stream.read()


def _conn(*responses):
    """A fake HTTP connection answering with *responses* in turn."""
    conn = MagicMock()
    conn.getresponse.side_effect = list(responses)
    return conn


def _multistatus(*entries) -> bytes:
    parts = []
    for href, collection in entries:
        rtype = "<d:collection/>" if collection else ""
        parts.append(
            f"<d:response><d:href>{href}</d:href><d:propstat><d:prop>"
            f"<d:resourcetype>{rtype}</d:resourcetype></d:prop></d:propstat></d:response>"
        )
    return ('<?xml version="1.0"?><d:multistatus xmlns:d="DAV:">'
            + "".join(parts) + "</d:multistatus>").encode()


def _client(url="https://cloud.example.com", pw="app-password", refresher=None):
    client = nc.NextcloudClient(url, "alice", pw, password_refresher=refresher)
    # As if the server had already named the user id (tests/test_nc_user_id.py
    # covers asking it): every request below is then the one under test.
    client._user_id = "alice"
    return client


# ---------------------------------------------------------------------------
# Folder listing
# ---------------------------------------------------------------------------

def test_list_folders_asks_for_one_level_only() -> None:
    client = _client()
    conn = _conn(_Response(207, _multistatus((f"{ROOT}/", True))))
    with patch.object(client, "_conn", return_value=conn):
        assert client.list_folders("") == []
    method, path, _body, headers = conn.request.call_args.args
    assert method == "PROPFIND"
    assert path == f"{ROOT}/"
    assert headers["Depth"] == "1"
    conn.close.assert_called_once()


def test_list_folders_returns_direct_subfolders_sorted() -> None:
    client = _client()
    body = _multistatus(
        (f"{ROOT}/Photos/", True),
        (f"{ROOT}/Photos/zoo/", True),
        (f"{ROOT}/Photos/Holidays/", True),
        (f"{ROOT}/Photos/amsterdam/", True),
        (f"{ROOT}/Photos/.thumbs/", True),               # hidden
        (f"{ROOT}/Photos/notes.txt", False),             # a file
        (f"{ROOT}/Photos/Holidays/2024/", True),         # not a direct child
        (f"{ROOT}/Photos/zoo/", True),                   # listed twice
        ("/remote.php/dav/files/bob/Photos/x/", True),   # someone else's
    )
    with patch.object(client, "_conn", return_value=_conn(_Response(207, body))):
        folders = client.list_folders("/Photos/")
    assert folders == [
        {"name": "amsterdam", "path": "Photos/amsterdam"},
        {"name": "Holidays", "path": "Photos/Holidays"},
        {"name": "zoo", "path": "Photos/zoo"},
    ]


def test_list_folders_decodes_names_and_absolute_hrefs() -> None:
    client = _client()
    body = _multistatus(
        (f"{ROOT}/Fotos%20%C3%BCber%20alles/", True),
        (f"https://cloud.example.com{ROOT}/Caf%C3%A9/", True),
        (f"{ROOT}/100%25/", True),
    )
    with patch.object(client, "_conn", return_value=_conn(_Response(207, body))):
        folders = client.list_folders()
    assert [f["name"] for f in folders] == ["100%", "Café", "Fotos über alles"]
    assert folders[2]["path"] == "Fotos über alles"


def test_list_folders_quotes_the_requested_path() -> None:
    client = _client()
    conn = _conn(_Response(207, _multistatus()))
    with patch.object(client, "_conn", return_value=conn):
        client.list_folders("Fotos über alles")
    assert conn.request.call_args.args[1] == f"{ROOT}/Fotos%20%C3%BCber%20alles/"


def test_list_folders_skips_responses_without_props() -> None:
    client = _client()
    body = (b'<?xml version="1.0"?><d:multistatus xmlns:d="DAV:">'
            b"<d:response><d:href>/remote.php/dav/files/alice/A/</d:href></d:response>"
            b"</d:multistatus>")
    with patch.object(client, "_conn", return_value=_conn(_Response(207, body))):
        assert client.list_folders() == []


def test_list_folders_lists_nothing_for_malformed_xml() -> None:
    client = _client()
    with patch.object(client, "_conn", return_value=_conn(_Response(207, b"<not xml"))):
        assert client.list_folders() == []


@pytest.mark.parametrize(("status", "error"), [
    (401, PermissionError), (404, FileNotFoundError), (500, OSError),
])
def test_list_folders_reports_http_errors(status, error) -> None:
    client = _client()
    conn = _conn(_Response(status))
    with patch.object(client, "_conn", return_value=conn):
        with pytest.raises(error):
            client.list_folders("Photos")
    conn.close.assert_called_once()


# ---------------------------------------------------------------------------
# Servers under a sub-path
# ---------------------------------------------------------------------------

def test_a_sub_path_install_moves_webdav_and_previews(tmp_path) -> None:
    client = _client("https://cloud.example.com/nextcloud/")
    assert client.base_path == "/nextcloud"
    assert client.dav_root == "/nextcloud/remote.php/dav/files/alice"
    conn = MagicMock()
    conn.getresponse.return_value = _Response(404)
    with patch.object(client, "_persistent_conn", return_value=conn), \
            patch.object(nc, "_NC_THUMB", tmp_path):
        client.ensure_thumbnail("/nextcloud/remote.php/dav/files/alice/Photos/a.jpg")
    url = conn.request.call_args.args[1]
    assert url.startswith("/nextcloud/index.php/apps/files/api/v1/thumbnail/")
    assert url.endswith("/Photos/a.jpg")


def test_a_plain_host_has_no_base_path() -> None:
    assert _client("cloud.example.com").base_path == ""
    assert _client("https://cloud.example.com").dav_root == ROOT


def test_cache_file_names_stay_flat() -> None:
    assert nc.thumb_file_for(f"{ROOT}/A/b.jpg").name == "remote.php_dav_files_alice_A_b.jpg.jpg"
    assert nc.cache_file_for(f"{ROOT}/A/b.jpg").name == "remote.php_dav_files_alice_A_b.jpg"


# ---------------------------------------------------------------------------
# One retry with a fresh password
# ---------------------------------------------------------------------------

def test_a_401_is_retried_once_with_a_fresh_password() -> None:
    refresher = MagicMock(return_value="new-password")
    client = _client(refresher=refresher)
    old_auth = client._auth
    first, second = _conn(_Response(401)), _conn(_Response(207, _multistatus((f"{ROOT}/A/", True))))
    with patch.object(client, "_conn", side_effect=[first, second]):
        assert client.list_folders() == [{"name": "A", "path": "A"}]
    refresher.assert_called_once()
    assert client._auth != old_auth
    assert second.request.call_args.args[3]["Authorization"] == f"Basic {client._auth}"
    first.close.assert_called_once()


def test_the_fresh_password_is_asked_for_only_once() -> None:
    """A password that really is wrong must not become a stream of retries."""
    refresher = MagicMock(side_effect=["new-password", "newer-password"])
    client = _client(refresher=refresher)
    with patch.object(client, "_conn", side_effect=[_conn(_Response(401)), _conn(_Response(401))]):
        with pytest.raises(PermissionError):
            client.list_folders()
    with patch.object(client, "_conn", return_value=_conn(_Response(401))):
        with pytest.raises(PermissionError):
            client.list_folders()
    refresher.assert_called_once()


@pytest.mark.parametrize("fresh", ["app-password", "", None])
def test_the_same_or_no_password_is_not_retried(fresh) -> None:
    client = _client(refresher=MagicMock(return_value=fresh))
    conn = _conn(_Response(401))
    with patch.object(client, "_conn", return_value=conn) as make:
        with pytest.raises(PermissionError):
            client.list_folders()
    assert make.call_count == 1


def test_a_failing_refresher_is_a_plain_401() -> None:
    client = _client(refresher=MagicMock(side_effect=RuntimeError("gone")))
    with patch.object(client, "_conn", return_value=_conn(_Response(401))):
        with pytest.raises(PermissionError):
            client.list_folders()


def test_a_manual_connection_has_nothing_to_refresh() -> None:
    client = _client()
    assert client._refresh_auth() is False


def test_a_thumbnail_401_is_retried_with_a_fresh_password(tmp_path) -> None:
    refresher = MagicMock(return_value="new-password")
    client = _client(refresher=refresher)
    conn = MagicMock()
    conn.getresponse.side_effect = [_Response(401), _Response(404)]
    with patch.object(client, "_persistent_conn", return_value=conn), \
            patch.object(nc, "_NC_THUMB", tmp_path):
        assert client.ensure_thumbnail(f"{ROOT}/A/b.jpg") is None
    assert conn.request.call_count == 2
    refresher.assert_called_once()
