# Privacy Notice

Muga is a local desktop gallery. It has no accounts, no analytics, no crash
reporting, and no "phone-home" of any kind. This document lists exactly which
data the app touches, where it lives, and how to remove it.

If you spot a behavior that contradicts this note, that is a bug — please file
an issue.

---

## TL;DR

- All your photos, thumbnails, and the search index stay on your machine.
- The app makes network requests **only** to a Nextcloud server **you**
  configured, and **only** while you keep the Nextcloud integration enabled,
  and to the site of a video link **you** open in Muga, while it plays.
- The optional MCP server is the one thing that *accepts* connections. It is
  off by default, listens on this device only unless you widen it, and refuses
  to start without a token you issued. It reads the index; it can only add,
  move or delete files if you switch write access on separately, and then only
  inside your media folders.
- No third-party servers, no telemetry, no advertising IDs, no fingerprinting.

---

## What stays on your machine

Muga follows the XDG base-dir spec
([muga/config.py:10-15](muga/config.py#L10-L15)):

| Path | Contents |
|---|---|
| `~/.config/muga/settings.json` | UI preferences, last-opened folder, Nextcloud URL, username and chosen folders (plaintext); for an account from *Settings › Online Accounts*, that account's id and which accounts Muga has already suggested. Never a password. |
| `~/.config/muga/nc_password` | Nextcloud app-password, `0600`, **only** used when the system keyring is unavailable (see *Credentials* below). |
| `~/.local/share/muga/muga.sqlite3` | Local media index: file paths, sizes, mtimes, capture dates, camera make/model and GPS coordinates read from EXIF, content checksums where a Nextcloud server reports them, full-text search index over filenames and that EXIF. No image content. |
| `~/.cache/muga/thumbnails/` | Generated thumbnail JPEGs of your local photos. |
| `~/.cache/muga/nextcloud/` | Cached thumbnails (and on-demand downloads) of Nextcloud photos. Cleared when you disconnect. |
| `~/.cache/muga/debug.log`, `trace.log` | Diagnostic logs (off by default; opt-in via settings). |
| `~/.config/muga/mcp_tokens.json` | MCP access tokens, `0600`. Only present once you create one in *Settings → MCP*. |

Muga only reads from the folders you point it at. It does not scan your whole
home directory, and it does not descend into hidden directories — `.cache`,
`.local`, a Flatpak build tree next to a checkout — so the icons and assets
those hold never turn up as pictures. A hidden folder you pick as a media
location yourself is still scanned; only descending into one is refused.

---

## What goes over the network

Muga sends requests to two kinds of servers, both of your choosing: the
Nextcloud instance you configure yourself, and the site of a video link you
open in Muga.

### Nextcloud

- WebDAV requests for folder listings, thumbnails, and on-demand file
  downloads ([muga/nextcloud.py](muga/nextcloud.py)), and once per connection
  the question which user id your login belongs to (a login with an e-mail
  address keeps its files under that id).
- No request is sent until you complete the connect flow in
  *Settings → Nextcloud* — or choose folders of a Nextcloud account from
  *Settings › Online Accounts* — and so enable the integration.
- The Nextcloud integration is gated: once you disable it (or pick "Einmalig"
  in the in-viewer prompt), background fetches stop and the session is not
  re-established without explicit consent
  ([muga/app.py:1450-1471](muga/app.py#L1450-L1471),
  [muga/viewer.py:466-492](muga/viewer.py#L466-L492)).
- WebDAV XML responses are parsed with `defusedxml` to neutralize XML-bomb /
  external-entity attacks from a hostile or MitM'd server
  ([pyproject.toml:12-14](pyproject.toml#L12-L14)).
- If you enter an `http://` URL, the app warns you that credentials and
  photos would travel unencrypted and requires a second confirmation before
  connecting ([muga/settings_window.py:410-426](muga/settings_window.py#L410-L426)).

### Video links

When a link is handed to Muga (from a browser, a chat, `muga <link>`), Muga
plays the video behind it ([muga/web_video.py](muga/web_video.py)):

- A link straight to a video file is fetched from that server.
- Any other link goes to `yt-dlp`, if installed, which asks the site for the
  video's streams; Muga then reads the first 64 KiB of each stream to find its
  index, and plays the streams from the site's servers.
- The site sees what any player would show it: your IP address, the
  requests for the video, and the user agent yt-dlp names for it. No account,
  cookie or token of yours is sent; Muga does not log in anywhere.
- Nothing is requested before you open a link, nothing after you close the
  video, and the link is not stored.
- **Download** saves the video into your Videos folder through yt-dlp, from
  the same site; that download goes on until it is done, also after you
  close the video. The file is named after the video's title and its id on
  the site.

There is no auto-update check, no usage ping, no error reporting.

---

## What comes in over the network

Muga accepts exactly one kind of inbound connection, and only when you switch
it on: the **MCP server** in *Settings → MCP*
([muga/mcp_server.py](muga/mcp_server.py)).

- **Off by default.** No socket is opened until you enable it.
- **Loopback by default.** *Reachable from* decides how far it listens: this
  device only (`127.0.0.1`), your local network, a public address, or every
  interface. Anything beyond the first is a deliberate choice you make in the
  combo — turning the server on does not make it reachable from the network.
  A saved scope whose interface has gone away falls back to loopback, never
  to something wider.
- **No token, no server.** It will not start until you have created an access
  token — a client authenticates with one, and a socket that refuses every
  request is only a way to be wrong later.
- **Read-only unless you say otherwise.** By default every tool it exposes is
  a database SELECT: category listings, search, folder listings, per-file
  metadata, totals. No tool reads file *contents* in any configuration — an
  MCP client gets paths and metadata, never your photos.
- **Write access is a separate switch**, off by default and independent of
  everything else: turning the server on, or widening how far it listens, does
  not grant it. Switching it on asks for confirmation first. While it is off
  the write tools are not even listed to a client, and a client that names one
  anyway is refused.
- **What write access allows**, once you grant it: adding a file, moving or
  renaming one, and deleting one to the desktop trash. It is confined to the
  media folders you configured — paths are fully resolved first, so traversal
  (`../..`) and symlinks pointing out of the library are refused, and a
  symlink is refused even when its target is inside. Deletions go to the trash,
  never an outright erase; on a filesystem with no trash the deletion fails
  rather than falling back to one.
- **What a client can see:** file paths, names, folders, sizes, modification
  times, capture dates, and the EXIF the scanner extracted — camera make and
  model, and GPS coordinates when the photo carries them. This is the same data
  the local index holds and the gallery's own search uses. Note that since
  capture dates and GPS are now read during the scan rather than only when you
  open a photo, they are in the index for your whole library, not just the
  pictures you have looked at. Nextcloud items only appear if the gallery
  itself is showing them.
- **Tokens are revocable.** Deleting one in *Settings → MCP* takes effect on
  the next request, with no restart
  ([muga/mcp_tokens.py](muga/mcp_tokens.py)).
- **Plain HTTP, no TLS.** On loopback that is moot. On any wider scope, anyone
  able to watch that network sees the metadata and the bearer token in transit
  — keep it to networks you trust, and do not expose the port to the internet
  or forward it through a router.

---

## Credentials

Muga never asks for your main Nextcloud password — only for an **app
password** you generate in *Nextcloud → Settings → Security → App passwords*.
You can paste it or scan its QR code with your camera.

Storage ([muga/config.py:172-248](muga/config.py#L172-L248)):

1. **Preferred**: system keyring via libsecret (GNOME Keyring, KWallet, …)
   under the schema `de.furilabs.muga.nextcloud`.
2. **Fallback** when no keyring is available: `~/.config/muga/nc_password`,
   written atomically with file mode `0600` inside a `0700` directory.

The Nextcloud server URL and username are stored in `settings.json` in
plaintext (they are not secret on their own, but if your home directory is
shared, anyone with read access can see them).

### Accounts from Settings › Online Accounts

When a Nextcloud account is set up in *Settings › Online Accounts* (GNOME
Online Accounts) with *Files* switched on, Muga asks once whether to use it
([muga/online_accounts.py](muga/online_accounts.py)). To find such accounts
it asks the Online Accounts service on the session bus for the list of
accounts and reads their server address, username and whether *Files* is on.
Nothing is sent anywhere by that; it stays on your device.

Once you link an account, Muga keeps only its id — plus the server URL and
username, as for a manual connection — and asks Online Accounts for the
password each time it connects. The password is held in memory for that
connection only: it is not written to `settings.json`, the keyring, the
index or the logs. Muga never copies it; removing the account or switching
*Files* off in *Settings › Online Accounts* cuts Muga off at once. Accounts
whose server certificate Online Accounts was told to accept anyway are listed
but cannot be chosen: Muga always checks the certificate.

---

## EXIF metadata

Your photos may contain EXIF metadata: camera model, capture time, and
**GPS coordinates**. Muga reads this metadata to sort and display photos,
and shows it in the *Image Info* panel
([muga/app.py:2138-2160](muga/app.py#L2138-L2160)).

**Muga does not currently strip EXIF data when you export, copy, or share a
photo.** If you upload a photo to a service that preserves metadata, your
location and device may be exposed. Strip EXIF with an external tool
(`exiftool`, GIMP "Export As" with metadata disabled, etc.) before sharing
sensitive shots.

---

## Deletion

Deleting a photo in Muga moves it to your **system trash** via
`Gio.File.trash()`
([muga/viewer.py:1189](muga/viewer.py#L1189),
[muga/app.py:1716](muga/app.py#L1716),
[muga/app.py:1837](muga/app.py#L1837)) — it is recoverable until you empty
the trash. Muga does not overwrite or shred files. For secure deletion of
sensitive material, use a dedicated tool or full-disk encryption.

---

## Third parties

Muga depends on these libraries at runtime (see [pyproject.toml](pyproject.toml)):

- Pillow — image decoding/encoding
- pycairo, PyGObject — GTK 4 / libadwaita bindings
- defusedxml — hardened XML parser for WebDAV responses
- yt-dlp (optional, a separate program) — finds the streams behind a video link
  you open; it talks only to that link's site

None of them call home. None of them are loaded with Muga-specific
telemetry hooks.

---

## How to wipe everything

```bash
rm -rf ~/.config/muga ~/.cache/muga ~/.local/share/muga
secret-tool clear server "<your-nextcloud-url>" user "<your-username>"  # if keyring was used
```

The `uninstall.sh` script removes the launcher and desktop entry but
intentionally leaves your data alone. Run the commands above to delete it.

---

## Scope and limits of this notice

Muga is software you run on your own machine. It is not an online service,
so there is no "data controller" in the GDPR sense and no server-side data
to request or erase. This notice documents the local behavior of the app
itself; data your operating system, your Nextcloud server, or other apps
keep about your files is out of scope.
