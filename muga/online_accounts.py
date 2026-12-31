"""Nextcloud accounts from GNOME Online Accounts (Settings › Online Accounts).

A Nextcloud account set up there can be used by Muga without typing anything:
its server, user name and app password come from the Online Accounts service
on the session bus. Muga keeps only the account's id (plus the server and user
for display); the password is asked for each time a connection is made and is
never written anywhere. Removing the account, signing in again or switching
its "Files" off in Settings is therefore followed on the next connection.

Spoken to through plain Gio D-Bus calls rather than the Goa typelib: that one
is often not installed outside GNOME, and a missing typelib must not be a
reason for the import to fail. Everything here is blocking and meant for a
worker thread; nothing in it may run on the GTK main loop. Where the service
is missing — another desktop, a phone without GNOME, a Flatpak without the
permission — the calls fail quickly and the callers carry on as if there were
no accounts.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from urllib.parse import urlparse

LOGGER = logging.getLogger(__name__)

BUS_NAME = "org.gnome.OnlineAccounts"
MANAGER_PATH = "/org/gnome/OnlineAccounts"
OBJECT_MANAGER_IFACE = "org.freedesktop.DBus.ObjectManager"
ACCOUNT_IFACE = "org.gnome.OnlineAccounts.Account"
FILES_IFACE = "org.gnome.OnlineAccounts.Files"
PASSWORD_IFACE = "org.gnome.OnlineAccounts.PasswordBased"
# GNOME names its Nextcloud provider after ownCloud, which it started out as.
NEXTCLOUD_PROVIDER = "owncloud"
# What the WebDAV address of the Files interface ends in. The server's own
# address is everything before it, a sub-path install included.
_WEBDAV_SUFFIX = "/remote.php/webdav"
# GVFS's WebDAV schemes (what the Files interface uses) and plain HTTP's,
# each to the scheme Muga's client speaks.
_HTTP_SCHEMES = {"davs": "https", "https": "https", "dav": "http", "http": "http"}
# Long enough for the service to be started on demand, short enough that a
# hung bus does not keep a connection attempt waiting.
DEFAULT_TIMEOUT_MS = 3000


def _(text: str) -> str:
    """Marks a string for xgettext; translated where it is shown."""
    return text


# Why an account cannot be used, in the words the user sees (in English; the
# window translates them). Kept here so the gallery, the settings page and
# the folder chooser say the same thing.
REASON_REMOVED = _("Account removed in Settings › Online Accounts")
REASON_FILES_OFF = _("Files switched off in Settings › Online Accounts")
REASON_SIGN_IN = _("Sign in again in Settings › Online Accounts")
REASON_UNTRUSTED = _("The server's certificate is not trusted")
REASON_UNAVAILABLE = _("Online Accounts is not available")


class GoaUnavailable(Exception):
    """The Online Accounts service could not be reached at all."""


class AccountProblem(Exception):
    """A linked account cannot be used for a connection right now.

    *reason* is one of the REASON_* texts above, in English; the caller
    translates it for display.
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class GoaAccount:
    """One Nextcloud account as Online Accounts describes it."""

    id: str
    object_path: str
    # The login name, which is what the WebDAV path is built from.
    identity: str
    # "alice@cloud.example.com": how Settings lists the account.
    presentation_identity: str
    # The server's address, "https://cloud.example.com[/sub/path]". Empty
    # while Files is switched off — the address comes with that interface.
    server_url: str
    files_enabled: bool
    attention_needed: bool
    accept_ssl_errors: bool

    @property
    def problem(self) -> str | None:
        """Why the account cannot be used, or None when it can."""
        if not self.files_enabled:
            return REASON_FILES_OFF
        if self.attention_needed:
            return REASON_SIGN_IN
        if self.accept_ssl_errors:
            # The user told Online Accounts to accept a certificate nobody
            # vouches for. Muga does not: its connections verify the server,
            # always, so this account is listed but cannot be picked.
            return REASON_UNTRUSTED
        if not self.server_url or not self.identity:
            return REASON_FILES_OFF
        return None

    @property
    def usable(self) -> bool:
        return self.problem is None

    @property
    def label(self) -> str:
        return self.presentation_identity or self.identity or self.id


def base_url_from_files_uri(uri: str) -> str:
    """The server's own address for the WebDAV address of a Files interface.

    Online Accounts hands out the address in GVFS's form, for gvfs-goa:
    ``davs://<login>@host[:port][/sub/path]/remote.php/webdav`` (``dav://``
    without TLS), the login URL-encoded. Muga's client wants
    ``https://host[:port][/sub/path]``: the scheme becomes https (http), the
    login goes (Muga signs in with the account's identity itself). Plain
    http(s) addresses are taken the same way; anything else that still
    parses as an address is passed on without its trailing slash.
    """
    text = (uri or "").strip()
    if not text:
        return ""
    parsed = urlparse(text)
    scheme = _HTTP_SCHEMES.get(parsed.scheme.lower())
    host = parsed.netloc.rpartition("@")[2]
    if scheme is None or not host:
        return ""
    path = parsed.path.rstrip("/")
    if path.endswith(_WEBDAV_SUFFIX):
        path = path[: -len(_WEBDAV_SUFFIX)]
    return f"{scheme}://{host}{path.rstrip('/')}"


def accounts_from_managed_objects(objects: dict) -> list[GoaAccount]:
    """Nextcloud accounts out of an unpacked GetManagedObjects reply.

    *objects* maps object paths to ``{interface: {property: value}}``. Every
    Nextcloud account is returned, usable or not, so a caller can say why one
    cannot be picked; anything that is not a Nextcloud account is left out.
    Sorted by how Settings names them, so the list does not reorder itself
    between two looks.
    """
    out: list[GoaAccount] = []
    for path, interfaces in (objects or {}).items():
        if not isinstance(interfaces, dict):
            continue
        account = interfaces.get(ACCOUNT_IFACE)
        if not isinstance(account, dict):
            continue
        if account.get("ProviderType") != NEXTCLOUD_PROVIDER:
            continue
        account_id = str(account.get("Id") or "")
        if not account_id:
            continue
        files = interfaces.get(FILES_IFACE)
        # The Files interface is only there while the switch is on; a stale
        # FilesDisabled=true with the interface still attached counts as off.
        if not isinstance(files, dict) or bool(account.get("FilesDisabled", False)):
            files = None
        server_url = base_url_from_files_uri(str(files.get("Uri") or "")) if files is not None else ""
        out.append(GoaAccount(
            id=account_id,
            object_path=str(path),
            identity=str(account.get("Identity") or ""),
            presentation_identity=str(account.get("PresentationIdentity") or ""),
            server_url=server_url,
            files_enabled=files is not None,
            attention_needed=bool(account.get("AttentionNeeded", False)),
            accept_ssl_errors=files is not None and bool(files.get("AcceptSslErrors", False)),
        ))
    out.sort(key=lambda a: (a.label.lower(), a.id))
    return out


def _session_bus():
    """The session bus connection. Raises GoaUnavailable when there is none."""
    try:
        from gi.repository import Gio
        return Gio.bus_get_sync(Gio.BusType.SESSION, None)
    except Exception as exc:
        raise GoaUnavailable(f"no session bus: {exc}") from exc


def fetch_accounts(connection=None, timeout_ms: int = DEFAULT_TIMEOUT_MS) -> list[GoaAccount]:
    """Every Nextcloud account Online Accounts knows about.

    Raises GoaUnavailable when the service cannot be asked — not installed,
    not permitted, or not answering in time. Blocking: worker threads only.
    """
    from gi.repository import Gio, GLib

    bus = connection if connection is not None else _session_bus()
    try:
        reply = bus.call_sync(
            BUS_NAME, MANAGER_PATH, OBJECT_MANAGER_IFACE, "GetManagedObjects",
            None, GLib.VariantType.new("(a{oa{sa{sv}}})"),
            Gio.DBusCallFlags.NONE, timeout_ms, None,
        )
    except Exception as exc:
        raise GoaUnavailable(str(exc)) from exc
    return accounts_from_managed_objects(reply.unpack()[0])


def discover_accounts(connection=None, timeout_ms: int = DEFAULT_TIMEOUT_MS) -> list[GoaAccount]:
    """fetch_accounts, with a missing service read as "no accounts".

    For the places that only offer accounts: there, a system without Online
    Accounts is the normal case and nothing to report.
    """
    try:
        return fetch_accounts(connection, timeout_ms)
    except GoaUnavailable as exc:
        LOGGER.debug("Online Accounts not available: %s", exc)
        return []


def find_account(account_id: str, connection=None,
                 timeout_ms: int = DEFAULT_TIMEOUT_MS) -> GoaAccount:
    """The account with *account_id*, ready to connect with.

    Raises AccountProblem when it is gone, switched off or otherwise not
    usable, and when the service cannot be reached at all.
    """
    try:
        accounts = fetch_accounts(connection, timeout_ms)
    except GoaUnavailable as exc:
        LOGGER.info("Online Accounts not available: %s", exc)
        raise AccountProblem(REASON_UNAVAILABLE) from exc
    for account in accounts:
        if account.id == account_id:
            problem = account.problem
            if problem is not None:
                raise AccountProblem(problem)
            return account
    raise AccountProblem(REASON_REMOVED)


def _refused_by_goa(error: BaseException) -> bool:
    """True for an error the Online Accounts service answered with itself."""
    from gi.repository import Gio, GLib

    if not isinstance(error, GLib.Error):
        return False
    name = Gio.DBusError.get_remote_error(error) or ""
    return name.startswith("org.gnome.OnlineAccounts.Error.")


def get_password(account: GoaAccount, connection=None,
                 timeout_ms: int = DEFAULT_TIMEOUT_MS) -> str:
    """The account's app password, straight from Online Accounts.

    Handed to the caller and nothing else: not logged, not stored. Raises
    AccountProblem when the service will not give it out — the usual cause is
    a sign-in that has to be renewed in Settings.
    """
    from gi.repository import Gio, GLib

    try:
        bus = connection if connection is not None else _session_bus()
        reply = bus.call_sync(
            BUS_NAME, account.object_path, PASSWORD_IFACE, "GetPassword",
            GLib.Variant("(s)", ("password",)), GLib.VariantType.new("(s)"),
            Gio.DBusCallFlags.NONE, timeout_ms, None,
        )
    except GoaUnavailable as exc:
        raise AccountProblem(REASON_UNAVAILABLE) from exc
    except Exception as exc:
        # The message of a D-Bus error names the method, never the secret.
        LOGGER.info("Online Accounts gave no password for %s: %s", account.id, exc)
        # Refused by the service itself: the sign-in has to be renewed. Any
        # other failure — the service gone, the call timing out — is not
        # something a new sign-in would fix.
        reason = REASON_SIGN_IN if _refused_by_goa(exc) else REASON_UNAVAILABLE
        raise AccountProblem(reason) from exc
    password = reply.unpack()[0]
    if not password:
        raise AccountProblem(REASON_SIGN_IN)
    return password
