"""A Nextcloud stand-in for the client's HTTP connections.

Answers by method and path, the way a server does: who is signed in
(PROPFIND Depth: 0 on /remote.php/dav/), folder listings under
/remote.php/dav/files/<user id>/, previews and file downloads. It checks
Basic auth against the *login* name, so a test sees both halves of a login
that is not the user id — the login on the wire, the id in the paths.

``attach(client)`` points a NextcloudClient's connections at it.
"""

from __future__ import annotations

import base64
import io
import threading
from unittest.mock import patch
from urllib.parse import quote, unquote


class _Response:
    def __init__(self, status: int, body: bytes = b"") -> None:
        self.status = status
        self._stream = io.BytesIO(body)

    def getheader(self, name, default=None):
        if name.lower() == "content-length":
            return str(len(self._stream.getvalue()))
        return default

    def read(self, size=None):
        return self._stream.read(size) if size else self._stream.read()


class _Conn:
    def __init__(self, server: "FakeNextcloud") -> None:
        self.server = server
        self._pending: _Response | None = None

    def request(self, method, path, body=None, headers=None):
        self._pending = self.server.handle(method, path, dict(headers or {}))

    def getresponse(self):
        response, self._pending = self._pending, None
        return response

    def close(self):
        pass


def _multistatus(responses: list[str]) -> bytes:
    return ('<?xml version="1.0"?><d:multistatus xmlns:d="DAV:">'
            + "".join(responses) + "</d:multistatus>").encode()


class FakeNextcloud:
    """*login*/*password* is what Basic auth must carry; *user_id* is what
    the files are filed under. *principal* overrides the whole Depth: 0
    reply (bytes), or the status of it (int)."""

    def __init__(self, *, login="alice@example.com", password="app-password",
                 user_id="alice", base_path="", tree=None, principal=None) -> None:
        self.login = login
        self.password = password
        self.user_id = user_id
        self.base_path = base_path
        self.tree = tree if tree is not None else {"": ["Photos"], "Photos": ["Photos/2024"]}
        self.files = {"Photos/a.jpg": b"jpeg-bytes"}
        self.principal = principal
        self.requests: list[tuple[str, str, dict]] = []
        self._lock = threading.Lock()

    # -- wiring ---------------------------------------------------------

    def attach(self, client):
        """Patch *client* so every connection it opens talks to this server."""
        return patch.multiple(client, _conn=lambda timeout=12.0: _Conn(self),
                              _persistent_conn=lambda timeout=10.0: _Conn(self))

    def count(self, method: str, path: str) -> int:
        return sum(1 for m, p, _h in self.requests if m == method and p == path)

    # -- answers --------------------------------------------------------

    def handle(self, method: str, path: str, headers: dict) -> _Response:
        with self._lock:
            self.requests.append((method, path, headers))
        expected = base64.b64encode(f"{self.login}:{self.password}".encode()).decode()
        if headers.get("Authorization") != f"Basic {expected}":
            return _Response(401)
        # Routed on the decoded path, as a server resolves it; hrefs in the
        # replies are encoded, as a server writes them.
        decoded = unquote(path)
        if method == "PROPFIND" and decoded == f"{self.base_path}/remote.php/dav/" \
                and headers.get("Depth") == "0":
            return self._principal()
        files_root = f"{self.base_path}/remote.php/dav/files/{self.user_id}/"
        href_root = quote(files_root)
        if method == "PROPFIND" and decoded.startswith(files_root):
            rel = decoded[len(files_root):].strip("/")
            if rel not in self.tree:
                return _Response(404)
            own = href_root + quote(rel + "/" if rel else "")
            entries = [f"<d:response><d:href>{own}</d:href><d:propstat><d:prop>"
                       "<d:resourcetype><d:collection/></d:resourcetype></d:prop>"
                       "</d:propstat></d:response>"]
            for child in self.tree[rel]:
                entries.append(
                    f"<d:response><d:href>{href_root}{quote(child)}/</d:href><d:propstat>"
                    "<d:prop><d:resourcetype><d:collection/></d:resourcetype></d:prop>"
                    "</d:propstat></d:response>")
            return _Response(207, _multistatus(entries))
        thumbs = f"{self.base_path}/index.php/apps/files/api/v1/thumbnail/"
        if method == "GET" and decoded.startswith(thumbs):
            rel = decoded[len(thumbs):].split("/", 2)[-1]
            return _Response(200, b"preview:" + rel.encode()) if rel in self.files \
                else _Response(404)
        if method == "GET" and decoded.startswith(files_root):
            body = self.files.get(decoded[len(files_root):])
            return _Response(200, body) if body is not None else _Response(404)
        if method == "MKCOL" and decoded.startswith(files_root):
            return _Response(201)
        return _Response(404)

    def _principal(self) -> _Response:
        if isinstance(self.principal, int):
            return _Response(self.principal)
        if isinstance(self.principal, bytes):
            return _Response(207, self.principal)
        href = f"{self.base_path}/remote.php/dav/principals/users/{quote(self.user_id)}/"
        return _Response(207, _multistatus([
            f"<d:response><d:href>{self.base_path}/remote.php/dav/</d:href><d:propstat>"
            f"<d:prop><d:current-user-principal><d:href>{href}</d:href>"
            "</d:current-user-principal></d:prop></d:propstat></d:response>"
        ]))
