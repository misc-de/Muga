# Runtime baseline

Muga runs on two quite different stacks, and the older one sets the floor.

| Component   | Minimum | Why that number                                                        |
|-------------|---------|------------------------------------------------------------------------|
| Python      | 3.11    | `pyproject.toml` `requires-python`; Debian bookworm ships 3.11          |
| GTK         | 4.8     | Debian bookworm — the base of Droidian and FuriOS                       |
| libadwaita  | 1.2     | Same                                                                    |
| Pillow      | 13.0    | First release clear of the autumn 2026 decoder advisories (see `pyproject.toml`) |
| GStreamer   | 1.22    | Camera only; `gst-droid` on Halium devices                              |

Desktops are far ahead of this (GTK 4.24 / libadwaita 1.10 at the time of
writing), so a deprecation warning on a desktop usually points at an API whose
replacement does not exist on a phone yet.

## Deprecated APIs already replaced

These all had replacements available at or below the baseline, so they were
swapped outright:

| Was                              | Now                                  | Available since |
|----------------------------------|--------------------------------------|-----------------|
| `Gtk.CssProvider.load_from_data` | `gtk_util.load_css` (runtime switch) | GTK 4.12, falls back below |
| `Gtk.Picture.new_for_pixbuf`     | `Gtk.Picture.new_for_paintable`      | GTK 4.0         |
| `Gdk.Texture.new_for_pixbuf`     | `gtk_util.texture_from_pixbuf`       | GTK 4.0         |
| `Image.getdata` (tests)          | `Image.get_flattened_data`           | Pillow 12.3     |

**`Adw.PreferencesWindow`** was replaced by `SettingsPage`, an
`Adw.NavigationPage` the gallery pushes onto its `Adw.NavigationView`, so
Settings slides in with a back arrow and the swipe back. `Adw.NavigationView`
needs libadwaita 1.4 — above the 1.2 in the table at the top. That is not
where the floor moved, though: the gallery already used `Adw.ToolbarView`
(1.4) and `Adw.AlertDialog` (1.5) throughout, so the 1.2 row is out of date
rather than this change.

`GLib.unix_signal_add_full` and the `asyncio` event-loop-policy warnings come
from PyGObject itself (`gi/events.py`), not from Muga.

## Checking against the baseline

There is no bookworm runner in CI — the GitHub workflow uses ubuntu-24.04
(GTK 4.14 / libadwaita 1.5). When touching UI code, grep for the API in the
GTK docs and check the "Available since" line against the table above rather
than trusting that it works because it works on your desktop.
