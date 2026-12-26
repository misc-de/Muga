"""Direct WebDAV client for Nextcloud — no GVFS/FUSE required."""
from __future__ import annotations

import base64
import email.utils
import http.client
import logging
import os
import ssl
import time
from pathlib import Path
from typing import Callable
from urllib.parse import quote, unquote, urlparse

# PROPFIND responses come from a network peer, so we prefer defusedxml's
# hardened parser (no DTD, no entity expansion → safe against billion-laughs
# DoS via a malicious or MitM'd server response). Stdlib ElementTree is the
# fallback for users on bare clones without the optional package; we log
# once on first parse so the operator notices.
try:
    from defusedxml.ElementTree import fromstring as _xml_fromstring
    from defusedxml.ElementTree import ParseError as _xml_ParseError
    _XML_HARDENED = True
except ImportError:
    from xml.etree.ElementTree import fromstring as _xml_fromstring  # type: ignore[assignment]
    from xml.etree.ElementTree import ParseError as _xml_ParseError  # type: ignore[assignment]
    _XML_HARDENED = False

from . import VERSION
from .config import CACHE_DIR, THUMB_DIR
from .models import NC_PATH_PREFIX, dav_path_from_nc, is_nc_path, nc_path  # noqa: F401

USER_AGENT = f"Muga/{VERSION}"
LOGGER = logging.getLogger(__name__)
if not _XML_HARDENED:
    LOGGER.warning(
        "defusedxml not installed — falling back to xml.etree for PROPFIND. "
        "Install 'defusedxml' to harden against XML DoS / entity attacks.",
    )

# Local directories for cached full-res files and thumbnails
_NC_CACHE = CACHE_DIR / "nextcloud"
_NC_THUMB = THUMB_DIR / "nextcloud"
_CHUNK_SIZE = 1024 * 1024
_MAX_THUMB_BYTES = 10 * 1024 * 1024
# Ceiling on a PROPFIND body. Depth:infinity means the server decides how much
# it sends, and the whole document is read into memory and then parsed into a
# DOM — measured at ~70 MB peak for 60k files, and it scales linearly. 64 MB
# is roughly a quarter-million entries: far past any real photo library, but
# bounded, so a hostile or broken server cannot walk the process into the OOM
# killer on a phone.
_MAX_PROPFIND_BYTES = 64 * 1024 * 1024

# Round-trip slack for the cache-freshness mtime comparison, mirroring
# thumbnails._MTIME_EPS and scanner._MTIME_EPS.
_MTIME_EPS = 1e-6

# Prefix stored in DB to identify nextcloud paths

# Who the server says the signed-in user is. The login name is whatever the
# user typed at the Nextcloud login — an e-mail address, or an LDAP login —
# and Online Accounts and the login QR code hand out exactly that, but the
# WebDAV files live under the user *id*: /remote.php/dav/files/<id>/.
_PRINCIPAL_BODY = (
    '<?xml version="1.0" encoding="UTF-8"?>'
    '<d:propfind xmlns:d="DAV:"><d:prop><d:current-user-principal/></d:prop></d:propfind>'
)
_PRINCIPAL_MARKER = "/remote.php/dav/principals/users/"
_DAV_FILES = "/remote.php/dav/files/"


class NextcloudHTTPError(OSError):
    """A WebDAV request the server answered with a status it should not
    have. An OSError, as it always was; *status* tells it apart from a
    transport failure."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


class NextcloudConnectionError(ConnectionError):
    """The Nextcloud server is unreachable (timeout, refused, DNS, TLS, …).

    Distinct from an HTTP-level miss (a single 404/403 preview): a miss means
    "this one file has no thumbnail", whereas this means "the server is down".
    Callers use that distinction to stop hammering a dead server instead of
    silently retrying every thumbnail forever. Subclasses ConnectionError so
    the app's generic Nextcloud-error handler maps it to a connection message.
    """


class NextcloudResponseTooLarge(OSError):
    """The server's PROPFIND body exceeded _MAX_PROPFIND_BYTES."""


# Nextcloud reports content hashes as
# <oc:checksums><oc:checksum>SHA1:abc… MD5:def…</oc:checksum></oc:checksums>,
# but only for files whose uploader sent one — the desktop client does, a
# browser upload usually does not. So this is an optional bonus, never
# something to depend on.
_OC_NS = "http://owncloud.org/ns"
# Strongest first. Any of them identifies a file far better than its name does;
# picking a fixed order keeps the stored value stable when a server offers
# several, so a re-scan does not rewrite every row.
_CHECKSUM_PREFERENCE = ("sha256", "sha1", "md5", "adler32")


def _parse_checksum(prop) -> str | None:
    """The best content hash a PROPFIND entry offers, as "algo:value".

    Returns None when the server sends no checksum, an empty element, or
    something unparseable — all of which are normal and simply mean the caller
    falls back to comparing names and sizes.
    """
    node = prop.find(f"{{{_OC_NS}}}checksums")
    if node is None:
        return None
    # The values sit in a nested <oc:checksum>, but some servers put them
    # straight into <oc:checksums>; accept either.
    raw = " ".join(
        text for text in (node.itertext() if node is not None else ()) if text
    ).strip()
    if not raw:
        return None
    found: dict[str, str] = {}
    for token in raw.split():
        algo, sep, value = token.partition(":")
        if sep and value:
            found[algo.strip().lower()] = value.strip().lower()
    for algo in _CHECKSUM_PREFERENCE:
        if found.get(algo):
            return f"{algo}:{found[algo]}"
    # An algorithm we do not rank is still a usable identity as long as both
    # copies report the same one.
    for algo, value in sorted(found.items()):
        return f"{algo}:{value}"
    return None


def thumb_file_for(dav_path: str) -> Path:
    """Where the preview of the server file at *dav_path* is cached."""
    return _NC_THUMB / f"{dav_path.lstrip('/').replace('/', '_')}.jpg"


def cache_file_for(dav_path: str) -> Path:
    """Where a downloaded copy of the server file at *dav_path* is cached."""
    return _NC_CACHE / dav_path.lstrip("/").replace("/", "_")


def client_for_settings(settings, connection=None) -> "NextcloudClient":
    """A client for the connection *settings* describe. Worker threads only.

    A connection linked to an account in Settings › Online Accounts asks the
    Online Accounts service for the server, the user and the password right
    now — nothing of it is kept — and can ask again for a fresh password if
    the server turns the first one down. A manual connection reads its app
    password from the keyring as it always did.

    Raises online_accounts.AccountProblem when the linked account cannot be
    used (removed, Files switched off, sign-in needed) or when no password is
    there to connect with.
    """
    from . import online_accounts

    account_id = getattr(settings, "nextcloud_goa_account_id", "")
    if account_id:
        return client_for_goa_account(account_id, connection)
    password = settings.load_app_password()
    if not password:
        raise online_accounts.AccountProblem(NO_PASSWORD_REASON)
    return NextcloudClient(settings.nextcloud_url, settings.nextcloud_user, password)


def client_for_goa_account(account_id: str, connection=None) -> "NextcloudClient":
    """A client for the Online Accounts account *account_id*. Worker threads
    only; raises online_accounts.AccountProblem when it cannot be used."""
    from . import online_accounts

    account = online_accounts.find_account(account_id, connection)
    password = online_accounts.get_password(account, connection)

    def refresh() -> str:
        return online_accounts.get_password(
            online_accounts.find_account(account_id, connection), connection,
        )

    return NextcloudClient(
        account.server_url, account.identity, password, password_refresher=refresh,
    )


# The text the gallery has always shown for a keyring that gave nothing back.
NO_PASSWORD_REASON = "No Nextcloud password could be read"


class NextcloudClient:
    def __init__(
        self, server_url: str, username: str, app_password: str,
        password_refresher: Callable[[], str] | None = None,
    ) -> None:
        import threading as _threading
        url = server_url.strip()
        if not url.startswith("http"):
            url = "https://" + url
        parsed = urlparse(url)
        self.host: str = parsed.netloc or parsed.path.split("/")[0]
        self.use_ssl: bool = parsed.scheme != "http"
        # The login name: what Basic auth sends. Not necessarily the user id
        # the files are filed under — see user_id.
        self.username = username
        self._password = app_password
        self._auth = self._basic_auth(username, app_password)
        # A server installed under a sub-path (https://host/nextcloud) serves
        # WebDAV and the preview API below that path, not at the host's root.
        self.base_path: str = parsed.path.rstrip("/") if parsed.netloc else ""
        # Asked of the server on first use, then kept for the client's life.
        self._user_id: str | None = None
        self._user_id_lock = _threading.Lock()
        # Asked once for a fresh password when the server answers 401 — for an
        # account from Online Accounts, which may have been signed in again
        # since this client was made. Once only, so a password that really is
        # wrong cannot turn into a stream of retries.
        self._password_refresher = password_refresher
        self._password_refreshed = False
        self._refresh_lock = _threading.Lock()
        # One shared SSL context for the client's lifetime. create_default_context
        # loads the system CA bundle from disk each call, so rebuilding it per
        # request (downloads/uploads each opened a fresh _conn) was wasted I/O;
        # an SSLContext is safe to reuse across connections and threads.
        self._ssl_ctx = ssl.create_default_context() if self.use_ssl else None
        # Per-thread persistent HTTP connection for thumbnail fetches.
        # HTTPS handshakes are the dominant cost in tight loops, so we keep
        # the connection alive across many requests on the same thread.
        self._tls_local = _threading.local()

    # ------------------------------------------------------------------
    # Who is signed in
    # ------------------------------------------------------------------

    @property
    def user_id(self) -> str:
        """The user id the files are filed under, asked of the server once.

        For most accounts it is the login name. It is not for a login with an
        e-mail address or an LDAP name, which is what Online Accounts and a
        login QR code carry. Falls back to the login name when the server
        does not say (an old server, an odd reply). A failure to reach the
        server is raised — PermissionError for a refused password, OSError
        otherwise — and asked again next time. Blocking: worker threads only.
        """
        user_id = self._user_id
        if user_id is not None:
            return user_id
        with self._user_id_lock:
            if self._user_id is None:
                self._user_id = self._resolve_user_id()
            return self._user_id

    @property
    def resolved_user_id(self) -> str | None:
        """user_id if it is already known, else None. Never asks the server."""
        return self._user_id

    @property
    def dav_root(self) -> str:
        return f"{self.base_path}/remote.php/dav/files/{self.user_id}"

    def _resolve_user_id(self) -> str:
        try:
            data = self._propfind(
                f"{self.base_path}/remote.php/dav/", "0", _PRINCIPAL_BODY, "principal",
            )
        except (FileNotFoundError, NextcloudHTTPError) as exc:
            LOGGER.info("Nextcloud did not name the user id (%s); using the login name", exc)
            return self.username
        user_id = self._parse_principal(data)
        if not user_id:
            LOGGER.info("Nextcloud named no usable user id; using the login name")
            return self.username
        if user_id != self.username:
            LOGGER.info("Nextcloud files the login under a different user id")
        return user_id

    def _parse_principal(self, data: bytes) -> str | None:
        ns = {"D": "DAV:"}
        try:
            root = _xml_fromstring(data)
        except Exception:
            LOGGER.warning("Rejected a malformed principal reply from %s", self.host,
                           exc_info=True)
            return None
        href = root.findtext(".//D:current-user-principal/D:href", "", ns).strip()
        path = urlparse(href).path if "://" in href else href
        at = path.find(_PRINCIPAL_MARKER)
        if at < 0:
            return None
        rest = path[at + len(_PRINCIPAL_MARKER):].strip("/")
        if not rest or "/" in rest:
            return None
        return unquote(rest) or None

    # ------------------------------------------------------------------
    # Low-level HTTP
    # ------------------------------------------------------------------

    def _conn(self, timeout: float = 12.0) -> http.client.HTTPConnection:
        # 12 s default: enough for a slow but live server, short enough that
        # a stalled connection fails fast and the user isn't staring at a
        # spinner for the previous 30 s default. The scan-thread caller
        # treats the timeout exception as "sync failed, try again" without
        # blocking the UI further.
        if self.use_ssl:
            return http.client.HTTPSConnection(self.host, context=self._ssl_ctx, timeout=timeout)
        return http.client.HTTPConnection(self.host, timeout=timeout)

    def _persistent_conn(self, timeout: float = 10.0) -> http.client.HTTPConnection:
        """Return a per-thread connection, opening one lazily."""
        conn = getattr(self._tls_local, "conn", None)
        if conn is None:
            conn = self._conn(timeout=timeout)
            self._tls_local.conn = conn
        return conn

    def _drop_persistent_conn(self) -> None:
        conn = getattr(self._tls_local, "conn", None)
        if conn is not None:
            try:
                conn.close()
            except Exception:
                LOGGER.debug("conn.close failed", exc_info=True)
            self._tls_local.conn = None

    def close(self) -> None:
        self._drop_persistent_conn()

    @staticmethod
    def _basic_auth(username: str, password: str) -> str:
        return base64.b64encode(f"{username}:{password}".encode()).decode()

    def _refresh_auth(self) -> bool:
        """Fetch a fresh password after a 401. True when there is a new one
        to retry with; False when there is no refresher, it was already used,
        or it came back with the same password (or none)."""
        if self._password_refresher is None:
            return False
        with self._refresh_lock:
            if self._password_refreshed:
                return False
            self._password_refreshed = True
            try:
                fresh = self._password_refresher()
            except Exception as exc:
                LOGGER.info("Could not fetch a fresh Nextcloud password: %s", exc)
                return False
            if not fresh or fresh == self._password:
                return False
            self._password = fresh
            self._auth = self._basic_auth(self.username, fresh)
            LOGGER.info("Nextcloud rejected the password; retrying with a fresh one")
            return True

    def _headers(self, extra: dict | None = None) -> dict:
        h = {"Authorization": f"Basic {self._auth}", "User-Agent": USER_AGENT}
        if extra:
            h.update(extra)
        return h

    @staticmethod
    def _read_bounded(resp: http.client.HTTPResponse, max_bytes: int, what: str) -> bytes:
        """Read a response body, refusing to buffer more than *max_bytes*.

        A plain ``resp.read()`` lets the peer decide how much memory we spend.
        The declared Content-Length is checked first so an oversized reply is
        rejected before a single chunk is buffered; the streaming check below
        covers chunked responses that declare no length at all.
        """
        length = resp.getheader("Content-Length")
        if length is not None:
            try:
                if int(length) > max_bytes:
                    raise NextcloudResponseTooLarge(
                        f"{what} response is {length} bytes (limit {max_bytes})"
                    )
            except ValueError:
                # Non-numeric Content-Length: fall through to the streaming
                # read, which enforces the cap on the bytes themselves.
                LOGGER.debug("Nextcloud sent a non-numeric Content-Length: %r", length)
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = resp.read(_CHUNK_SIZE)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise NextcloudResponseTooLarge(
                    f"{what} response exceeds {max_bytes} bytes"
                )
            chunks.append(chunk)
        return b"".join(chunks)

    def _temp_path_for(self, dest: Path) -> Path:
        return dest.with_name(f"{dest.name}.{os.getpid()}.{time.monotonic_ns()}.tmp")

    def _write_response_atomic(
        self,
        resp: http.client.HTTPResponse,
        dest: Path,
        *,
        max_bytes: int | None = None,
    ) -> bool:
        """Stream an HTTP response to a sibling temp file and atomically publish it."""
        length = resp.getheader("Content-Length")
        if max_bytes is not None and length is not None:
            try:
                if int(length) > max_bytes:
                    LOGGER.warning("Refusing oversized Nextcloud response for %s (%s bytes)", dest, length)
                    return False
            except ValueError:
                # Non-numeric Content-Length: fall through to the streaming
                # read, which enforces the cap on the bytes themselves.
                LOGGER.debug("Nextcloud sent a non-numeric Content-Length: %r", length)

        tmp = self._temp_path_for(dest)
        written = 0
        try:
            with open(tmp, "wb") as fh:
                while True:
                    chunk = resp.read(_CHUNK_SIZE)
                    if not chunk:
                        break
                    written += len(chunk)
                    if max_bytes is not None and written > max_bytes:
                        LOGGER.warning("Refusing oversized Nextcloud response for %s", dest)
                        return False
                    fh.write(chunk)
                fh.flush()
                try:
                    os.fsync(fh.fileno())
                except OSError:
                    LOGGER.debug("os.fsync failed", exc_info=True)
            os.replace(tmp, dest)
            return True
        except Exception:
            LOGGER.debug("Could not write Nextcloud cache file %s", dest, exc_info=True)
            return False
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    LOGGER.debug("tmp.unlink failed", exc_info=True)

    # ------------------------------------------------------------------
    # WebDAV PROPFIND
    # ------------------------------------------------------------------

    def list_files(self, remote_folder: str) -> list[dict]:
        """
        Return list of dicts for all files under *remote_folder*.
        Keys: dav_path, size, mtime, name
        """
        folder_path = f"{self.dav_root}/{remote_folder.strip('/')}"
        body = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<D:propfind xmlns:D="DAV:" xmlns:oc="http://owncloud.org/ns">'
            "<D:prop><D:displayname/><D:getcontentlength/>"
            "<D:getlastmodified/><D:resourcetype/><oc:checksums/></D:prop>"
            "</D:propfind>"
        )
        started = time.monotonic()
        LOGGER.info("Nextcloud PROPFIND started for %r", remote_folder)
        data = self._propfind(folder_path, "infinity", body, remote_folder)
        results = self._parse_propfind(data, folder_path)
        LOGGER.info(
            "Nextcloud PROPFIND finished for %r: %s file(s) in %.2fs",
            remote_folder,
            len(results),
            time.monotonic() - started,
        )
        return results

    def _propfind(self, folder_path: str, depth: str, body: str, label: str) -> bytes:
        """Send one PROPFIND and return its multistatus body.

        401 → PermissionError (after one retry with a fresh password, where
        the client has a way to get one), 404 → FileNotFoundError, any other
        status → OSError. Transport failures propagate as raised.
        """
        for attempt in (0, 1):
            conn = self._conn()
            try:
                conn.request(
                    "PROPFIND",
                    quote(folder_path, safe="/:@!$&'()*+,;="),
                    body,
                    self._headers({"Depth": depth, "Content-Type": "application/xml"}),
                )
                resp = conn.getresponse()
                if resp.status == 401:
                    if attempt == 0 and self._refresh_auth():
                        continue
                    raise PermissionError("Authentication failed (HTTP 401) – check app password")
                if resp.status == 404:
                    raise FileNotFoundError(f"Folder not found: {label!r} (HTTP 404)")
                if resp.status not in (207,):
                    raise NextcloudHTTPError(
                        resp.status, f"Unexpected HTTP status {resp.status} from {self.host}",
                    )
                return self._read_bounded(resp, _MAX_PROPFIND_BYTES, "PROPFIND")
            finally:
                conn.close()
        raise PermissionError("Authentication failed (HTTP 401) – check app password")  # pragma: no cover

    def list_folders(self, remote_folder: str = "") -> list[dict]:
        """The folders directly inside *remote_folder* (the user's root for "").

        One PROPFIND with Depth: 1 — the folder chooser walks the tree one
        level at a time instead of asking for the whole account at once.
        Returns ``[{"name": "Holidays", "path": "Photos/Holidays"}, …]``, with
        *path* relative to the user's files and without slashes at either end,
        hidden (dot-) folders left out, sorted by name without regard to case.
        """
        rel = remote_folder.strip("/")
        root = self.dav_root
        folder_path = f"{root}/{rel}/" if rel else f"{root}/"
        body = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<D:propfind xmlns:D="DAV:"><D:prop><D:resourcetype/></D:prop></D:propfind>'
        )
        data = self._propfind(folder_path, "1", body, rel or "/")
        return self._parse_propfind_folders(data, rel)

    def _parse_propfind_folders(self, data: bytes, parent: str) -> list[dict]:
        ns = {"D": "DAV:"}
        try:
            root = _xml_fromstring(data)
        except Exception:
            # Same reasoning as _parse_propfind: a document defusedxml refuses
            # or cannot parse lists nothing rather than aborting the caller.
            LOGGER.warning(
                "Rejected a malformed or hostile folder listing from %s",
                self.host, exc_info=True,
            )
            return []
        prefix = self.dav_root.rstrip("/") + "/"
        parent = parent.strip("/")
        seen: set[str] = set()
        out: list[dict] = []
        for response in root.findall("D:response", ns):
            href = response.findtext("D:href", "", ns)
            # Some servers answer with absolute URLs; only the path counts.
            href_path = unquote(urlparse(href).path) if "://" in href else unquote(href)
            prop = response.find(".//D:prop", ns)
            if prop is None or prop.find("D:resourcetype/D:collection", ns) is None:
                continue
            if not href_path.startswith(prefix):
                continue
            rel = href_path[len(prefix):].strip("/")
            if rel == parent or not rel:
                continue
            # Only direct children: a server that ignores Depth: 1 must not
            # flatten the whole tree into one level.
            head, _sep, name = rel.rpartition("/")
            if head != parent or not name or name.startswith("."):
                continue
            if rel in seen:
                continue
            seen.add(rel)
            out.append({"name": name, "path": rel})
        out.sort(key=lambda entry: (entry["name"].lower(), entry["name"]))
        return out

    def _parse_propfind(self, data: bytes, base_path: str) -> list[dict]:
        ns = {"D": "DAV:"}
        try:
            root = _xml_fromstring(data)
        except _xml_ParseError:
            return []
        except Exception:
            # defusedxml rejects a hostile document by raising its own
            # exceptions (EntitiesForbidden, DTDForbidden, …), none of which
            # are ParseError — so catching only ParseError let those escape
            # into the scan thread and abort the whole sync with a generic
            # "could not connect". An unparsable listing means no files, the
            # same as any other malformed response.
            LOGGER.warning(
                "Rejected a malformed or hostile PROPFIND response from %s",
                self.host, exc_info=True,
            )
            return []
        results: list[dict] = []
        for response in root.findall("D:response", ns):
            href = unquote(response.findtext("D:href", "", ns))
            prop = response.find(".//D:prop", ns)
            if prop is None:
                continue
            is_dir = prop.find("D:resourcetype/D:collection", ns) is not None
            if is_dir:
                continue
            # Skip the root itself
            if href.rstrip("/") == base_path.rstrip("/"):
                continue
            size_text = prop.findtext("D:getcontentlength", "0", ns)
            mtime_text = prop.findtext("D:getlastmodified", "", ns)
            try:
                size = int(size_text)
            except ValueError:
                size = 0
            try:
                mtime = email.utils.parsedate_to_datetime(mtime_text).timestamp()
            except (TypeError, ValueError, AttributeError):
                # Unparseable date: fall back to epoch (stable) rather than
                # time.time() — otherwise the entry jumps to "today" in the
                # date-sorted view on every rescan.
                mtime = 0.0
            name = href.rstrip("/").rsplit("/", 1)[-1]
            results.append({
                "dav_path": href, "size": size, "mtime": mtime, "name": name,
                "checksum": _parse_checksum(prop),
            })
        return results

    # ------------------------------------------------------------------
    # Cache freshness
    # ------------------------------------------------------------------
    # Both local caches below (_NC_THUMB and _NC_CACHE) key on the DAV path
    # alone, so a file replaced on the server keeps its cache filename and a
    # bare `dest.exists()` would serve the pre-change copy forever — nothing on
    # the Nextcloud side ever rescans a local file to notice otherwise.
    #
    # A downloaded copy is therefore stamped with the *server's* modification
    # time rather than the download time. Comparing two values that both come
    # from the server sidesteps clock skew: a server running minutes ahead of
    # the phone would otherwise make every cache entry look stale on every
    # sweep and re-download the whole library.

    @staticmethod
    def _stamp_remote_mtime(dest: Path, remote_mtime: float | None) -> None:
        """Set *dest*'s mtime to the server's, leaving its atime alone (atime is
        what the disk-cache evictor sorts on). Best-effort."""
        if not remote_mtime or remote_mtime <= 0:
            return
        try:
            os.utime(dest, (dest.stat().st_atime, remote_mtime))
        except OSError:
            LOGGER.debug("could not stamp cache mtime for %s", dest, exc_info=True)

    @staticmethod
    def _cache_is_current(dest: Path, remote_mtime: float | None) -> bool:
        """True when the cached copy at *dest* still matches the server's file.

        *remote_mtime* of None or 0 means "the server did not tell us" — an
        unparseable getlastmodified, or a caller that has no mtime at hand. The
        cached copy is kept in that case, which is what this client did before
        stamping existed.
        """
        if not dest.exists():
            return False
        if not remote_mtime or remote_mtime <= 0:
            return True
        try:
            cached_mtime = dest.stat().st_mtime
        except OSError:
            return False
        # >= rather than ==: entries cached before stamping existed carry their
        # download time, which is later than the server's mtime, so upgrading
        # does not re-download an entire library at once.
        return cached_mtime >= remote_mtime - _MTIME_EPS

    # ------------------------------------------------------------------
    # Thumbnail via Nextcloud preview API
    # ------------------------------------------------------------------

    def _files_relative(self, dav_path: str) -> str:
        """*dav_path* relative to the user's files, as the preview API wants
        it: everything after /remote.php/dav/files/<user id>/.

        Read off the path itself, which came from the server's own listing,
        rather than from dav_root — so a preview needs no extra round trip to
        learn the user id.
        """
        prefix = self.base_path + _DAV_FILES
        if dav_path.startswith(prefix):
            _user, _sep, rest = dav_path[len(prefix):].partition("/")
            return rest
        return dav_path.lstrip("/")

    def ensure_thumbnail(
        self, dav_path: str, size: int = 256, remote_mtime: float | None = None,
    ) -> str | None:
        """
        Download a thumbnail via the Nextcloud preview API.
        Returns local path on success, None on failure.

        Uses a per-thread keep-alive connection: on a busy worker thread the
        TCP/TLS handshake happens once and then every subsequent thumb just
        reuses the open socket — typically 10-30× faster than reconnecting.
        """
        dest = thumb_file_for(dav_path)
        # Not `dest.exists()` — see _cache_is_current: a file replaced on the
        # server keeps its cache filename.
        if self._cache_is_current(dest, remote_mtime):
            return str(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)

        file_path = self._files_relative(dav_path)
        thumb_url = (
            f"{self.base_path}/index.php/apps/files/api/v1/thumbnail/{size}/{size}/"
            + quote(file_path, safe="/")
        )

        # Try once with the persistent connection; on any failure, drop it,
        # reopen, retry. Stops after one retry so a hard server error doesn't
        # spin forever on the worker.
        last_exc: Exception | None = None
        for attempt in (0, 1):
            try:
                conn = self._persistent_conn()
                conn.request("GET", thumb_url, headers=self._headers())
                resp = conn.getresponse()
                if resp.status == 200:
                    if self._write_response_atomic(resp, dest, max_bytes=_MAX_THUMB_BYTES):
                        self._stamp_remote_mtime(dest, remote_mtime)
                        return str(dest)
                    self._drop_persistent_conn()
                    return None
                # Drain so the connection can be reused. A non-200 here is an
                # HTTP-level miss for *this* file (e.g. no preview available),
                # not a dead server — return None without tripping the breaker.
                resp.read()
                if resp.status == 401 and attempt == 0 and self._refresh_auth():
                    continue
                LOGGER.debug("Nextcloud thumbnail HTTP %s for %s", resp.status, dav_path)
                return None
            except Exception as exc:
                last_exc = exc
                LOGGER.debug(
                    "NC thumb attempt %d failed for %s: %s", attempt, dav_path, exc,
                )
                self._drop_persistent_conn()
        # Both attempts hit a transport error → the server is unreachable, not
        # just this one preview missing. Raise so the worker stops fetching
        # against a dead server instead of blocking ~20 s on every queued tile.
        raise NextcloudConnectionError(
            f"Nextcloud thumbnail fetch failed for {dav_path}: {last_exc}"
        ) from last_exc

    # ------------------------------------------------------------------
    # Download full file for viewing/editing
    # ------------------------------------------------------------------

    def download_file(self, dav_path: str, remote_mtime: float | None = None) -> str | None:
        """
        Download a file to local cache.
        Returns local path on success, None on failure.

        Pass *remote_mtime* (the server's getlastmodified, as the PROPFIND
        listing reports it) to have a copy that the server has since replaced
        re-downloaded instead of served from cache.
        """
        dest = cache_file_for(dav_path)
        if self._cache_is_current(dest, remote_mtime):
            return str(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        conn = self._conn()
        try:
            conn.request(
                "GET",
                quote(dav_path, safe="/:@!$&'()*+,;="),
                headers=self._headers(),
            )
            resp = conn.getresponse()
            if resp.status == 200:
                if self._write_response_atomic(resp, dest):
                    self._stamp_remote_mtime(dest, remote_mtime)
                    return str(dest)
                return None
            LOGGER.debug("Nextcloud file HTTP %s for %s", resp.status, dav_path)
        except Exception:
            LOGGER.debug("Nextcloud file download failed for %s", dav_path, exc_info=True)
        finally:
            conn.close()
        return None

    def upload_file(self, local_path: Path | str, dav_path: str) -> bool:
        """
        Upload a local file to Nextcloud.
        Returns True on success, False on failure.
        """
        local_path = Path(local_path)
        if not local_path.exists():
            LOGGER.error("Local file does not exist: %s", local_path)
            return False
        
        conn = self._conn()
        try:
            stat = local_path.stat()
            conn.putrequest("PUT", quote(dav_path, safe="/:@!$&'()*+,;="))
            for key, value in self._headers({
                "Content-Type": "application/octet-stream",
                "Content-Length": str(stat.st_size),
            }).items():
                conn.putheader(key, value)
            conn.endheaders()
            with open(local_path, "rb") as fh:
                while True:
                    chunk = fh.read(_CHUNK_SIZE)
                    if not chunk:
                        break
                    conn.send(chunk)
            resp = conn.getresponse()
            resp.read()  # consume response body
            
            if resp.status in (201, 204):  # Created or No Content
                LOGGER.info("Successfully uploaded %s to %s", local_path, dav_path)
                return True

            LOGGER.warning("Nextcloud upload HTTP %s for %s", resp.status, dav_path)
            return False
        except Exception as exc:
            LOGGER.error("Nextcloud upload failed for %s: %s", dav_path, exc)
            return False
        finally:
            conn.close()

    def mkcol(self, dav_path: str) -> bool:
        """Create a remote collection (folder) at *dav_path* via WebDAV MKCOL."""
        conn = self._conn()
        try:
            conn.request(
                "MKCOL",
                quote(dav_path, safe="/:@!$&'()*+,;="),
                headers=self._headers(),
            )
            resp = conn.getresponse()
            resp.read()
            if resp.status in (201, 204):
                return True
            LOGGER.warning("Nextcloud MKCOL HTTP %s for %s", resp.status, dav_path)
            return False
        except Exception as exc:
            LOGGER.error("Nextcloud MKCOL failed for %s: %s", dav_path, exc)
            return False
        finally:
            conn.close()
