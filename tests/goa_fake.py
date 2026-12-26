"""A stand-in for GNOME Online Accounts on a private D-Bus daemon.

The tests never touch the session bus: that is where the real service and the
developer's real accounts live. Instead a dbus-daemon of their own is started
on an abstract socket (no file anywhere, and no path-length limit to trip
over), and FakeGoa exports the three pieces Muga reads — the ObjectManager
with the accounts, and PasswordBased.GetPassword on each account — from a
thread with its own main context, so the calls under test can block on it.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import threading
import uuid
from pathlib import Path
from urllib.parse import quote

from gi.repository import Gio, GLib

from muga import online_accounts as goa

_BUS_CONFIG = """<!DOCTYPE busconfig PUBLIC
 "-//freedesktop//DTD D-Bus Bus Configuration 1.0//EN"
 "http://www.freedesktop.org/standards/dbus/1.0/busconfig.dtd">
<busconfig>
  <type>session</type>
  <listen>unix:abstract={name}</listen>
  <auth>EXTERNAL</auth>
  <policy context="default">
    <allow send_destination="*" eavesdrop="true"/>
    <allow eavesdrop="true"/>
    <allow own="*"/>
  </policy>
</busconfig>
"""

_INTROSPECTION = """<node>
  <interface name="org.freedesktop.DBus.ObjectManager">
    <method name="GetManagedObjects">
      <arg type="a{oa{sa{sv}}}" name="objects" direction="out"/>
    </method>
  </interface>
  <interface name="org.gnome.OnlineAccounts.PasswordBased">
    <method name="GetPassword">
      <arg type="s" name="id" direction="in"/>
      <arg type="s" name="password" direction="out"/>
    </method>
  </interface>
</node>
"""

_FLAGS = (Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT
          | Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION)


def dbus_daemon_available() -> bool:
    return shutil.which("dbus-daemon") is not None


class PrivateBus:
    """A dbus-daemon of the test's own. ``address`` is where it listens."""

    def __init__(self, directory: Path) -> None:
        name = f"muga-goa-test-{os.getpid()}-{uuid.uuid4().hex}"
        config = directory / "bus.conf"
        config.write_text(_BUS_CONFIG.format(name=name), encoding="utf-8")
        self._proc = subprocess.Popen(
            ["dbus-daemon", f"--config-file={config}", "--print-address", "--nofork"],
            stdout=subprocess.PIPE, text=True,
        )
        self.address = self._proc.stdout.readline().strip()
        if not self.address:  # pragma: no cover - daemon refused to start
            self.stop()
            raise RuntimeError("dbus-daemon did not start")

    def connect(self) -> Gio.DBusConnection:
        return Gio.DBusConnection.new_for_address_sync(self.address, _FLAGS, None, None)

    def stop(self) -> None:
        self._proc.terminate()
        try:
            self._proc.wait(timeout=5)
        except subprocess.TimeoutExpired:  # pragma: no cover
            self._proc.kill()
        if self._proc.stdout:
            self._proc.stdout.close()


def account_object(account_id: str, *, identity: str = "alice",
                   presentation: str = "alice@cloud.example.com",
                   uri: str | None = "",
                   provider: str = "owncloud", files_disabled: bool = False,
                   attention: bool = False, accept_ssl_errors: bool = False) -> dict:
    """The interfaces of one account object, as GetManagedObjects lists them.

    *uri* None leaves the Files interface out, as the service does while the
    account's Files switch is off. Left empty it is the address the real
    service builds: GVFS's scheme with the URL-encoded login in it.
    """
    if uri == "":
        uri = f"davs://{quote(identity, safe='')}@cloud.example.com/remote.php/webdav"
    account = {
        "Id": GLib.Variant("s", account_id),
        "ProviderType": GLib.Variant("s", provider),
        "ProviderName": GLib.Variant("s", "Nextcloud"),
        "Identity": GLib.Variant("s", identity),
        "PresentationIdentity": GLib.Variant("s", presentation),
        "FilesDisabled": GLib.Variant("b", files_disabled),
        "AttentionNeeded": GLib.Variant("b", attention),
    }
    interfaces = {goa.ACCOUNT_IFACE: account, goa.PASSWORD_IFACE: {}}
    if uri is not None:
        interfaces[goa.FILES_IFACE] = {
            "Uri": GLib.Variant("s", uri),
            "AcceptSslErrors": GLib.Variant("b", accept_ssl_errors),
        }
    return interfaces


class FakeGoa:
    """org.gnome.OnlineAccounts on *bus*, serving *objects*.

    ``passwords`` maps an object path to the password GetPassword returns; a
    path that is missing answers with the NotAuthorized error the real
    service gives for an account that needs a new sign-in. ``calls`` records
    (method, object path) for every call received.
    """

    def __init__(self, bus: PrivateBus, objects: dict | None = None,
                 passwords: dict | None = None) -> None:
        self.bus = bus
        self.objects = dict(objects or {})
        self.passwords = dict(passwords or {})
        self.calls: list[tuple[str, str]] = []
        self._ready = threading.Event()
        self._error: BaseException | None = None
        self._loop: GLib.MainLoop | None = None
        self._context: GLib.MainContext | None = None
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        self._ready.wait(10)
        if self._error is not None:  # pragma: no cover - setup failure
            raise self._error

    def _run(self) -> None:
        context = GLib.MainContext.new()
        context.push_thread_default()
        self._context = context
        try:
            self._loop = GLib.MainLoop.new(context, False)
            connection = self.bus.connect()
            node = Gio.DBusNodeInfo.new_for_xml(_INTROSPECTION)
            manager_iface = node.lookup_interface(goa.OBJECT_MANAGER_IFACE)
            password_iface = node.lookup_interface(goa.PASSWORD_IFACE)
            ids = [connection.register_object(
                goa.MANAGER_PATH, manager_iface, self._on_call, None, None)]
            for path in self.objects:
                ids.append(connection.register_object(
                    path, password_iface, self._on_call, None, None))
            connection.call_sync(
                "org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus",
                "RequestName", GLib.Variant("(su)", (goa.BUS_NAME, 4)),
                GLib.VariantType.new("(u)"), Gio.DBusCallFlags.NONE, 5000, None,
            )
        except BaseException as exc:  # pragma: no cover - setup failure
            self._error = exc
            self._ready.set()
            context.pop_thread_default()
            return
        self._ready.set()
        self._loop.run()
        for registration in ids:
            connection.unregister_object(registration)
        connection.close_sync(None)
        context.pop_thread_default()

    def _on_call(self, _connection, _sender, path, _iface, method, params, invocation):
        self.calls.append((method, path))
        if method == "GetManagedObjects":
            invocation.return_value(GLib.Variant("(a{oa{sa{sv}}})", (self.objects,)))
            return
        # GetPassword
        if params.unpack()[0] != "password":
            invocation.return_dbus_error(
                "org.gnome.OnlineAccounts.Error.Failed", "unknown id")
            return
        password = self.passwords.get(path)
        if password is None:
            invocation.return_dbus_error(
                "org.gnome.OnlineAccounts.Error.NotAuthorized", "sign in again")
            return
        invocation.return_value(GLib.Variant("(s)", (password,)))

    def stop(self) -> None:
        if self._loop is not None and self._context is not None:
            loop = self._loop
            source = GLib.idle_source_new()
            source.set_callback(lambda *_a: (loop.quit(), False)[1])
            source.attach(self._context)
        self._thread.join(10)
