"""The built-in folders follow the system's user directories.

~/Bilder on a German desktop, ~/Pictures on an English one, with the
screenshot folder inside — until the user picks a folder in Settings.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import muga.config as config
from muga.config import Settings


@pytest.fixture
def home(tmp_path: Path, monkeypatch) -> Path:
    """A throwaway $HOME with its own config dir, and a German system."""
    home = tmp_path / "home"
    (home / ".config").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.setattr(config, "CONFIG_DIR", home / ".config" / "muga")
    monkeypatch.setenv("LC_ALL", "de_DE.UTF-8")
    return home


def _user_dirs(home: Path, pictures: str, videos: str) -> None:
    (home / ".config" / "user-dirs.dirs").write_text(
        "# written by xdg-user-dirs-update\n"
        'XDG_DESKTOP_DIR="$HOME/Schreibtisch"\n'
        f'XDG_PICTURES_DIR="{pictures}"\n'
        f'XDG_VIDEOS_DIR="{videos}"\n',
        encoding="utf-8",
    )


def _write_settings(**fields) -> None:
    config.CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    (config.CONFIG_DIR / "settings.json").write_text(json.dumps(fields), encoding="utf-8")


def test_xdg_user_dir_reads_home_relative_and_absolute_paths(home: Path) -> None:
    _user_dirs(home, "$HOME/Bilder", "/srv/media/Videos")

    assert config.xdg_user_dir("PICTURES") == home / "Bilder"
    assert config.xdg_user_dir("VIDEOS") == Path("/srv/media/Videos")
    assert config.xdg_user_dir("MUSIC") is None


def test_xdg_user_dir_set_to_home_means_disabled(home: Path) -> None:
    _user_dirs(home, "$HOME/", "$HOME")

    assert config.xdg_user_dir("PICTURES") is None
    assert config.xdg_user_dir("VIDEOS") is None


def test_defaults_follow_a_german_system(home: Path) -> None:
    _user_dirs(home, "$HOME/Bilder", "$HOME/Videos")

    settings = Settings()

    assert settings.photos_dir == str(home / "Bilder")
    assert settings.videos_dir == str(home / "Videos")
    assert settings.screenshots_dir == str(home / "Bilder" / "Bildschirmfotos")


def test_defaults_follow_an_english_system(home: Path, monkeypatch) -> None:
    monkeypatch.setenv("LC_ALL", "en_US.UTF-8")
    _user_dirs(home, "$HOME/Pictures", "$HOME/Videos")

    settings = Settings()

    assert settings.photos_dir == str(home / "Pictures")
    assert settings.screenshots_dir == str(home / "Pictures" / "Screenshots")


def test_an_existing_screenshot_folder_wins_over_the_language(home: Path) -> None:
    # A German system whose screenshot tool already saves to "Screenshots".
    _user_dirs(home, "$HOME/Bilder", "$HOME/Videos")
    (home / "Bilder" / "Screenshots").mkdir(parents=True)

    assert Settings().screenshots_dir == str(home / "Bilder" / "Screenshots")


def test_the_default_screenshot_folder_is_created_inside_pictures(home: Path) -> None:
    _user_dirs(home, "$HOME/Bilder", "$HOME/Videos")
    (home / "Bilder").mkdir()

    Settings().ensure_screenshots_dir()

    assert (home / "Bilder" / "Bildschirmfotos").is_dir()


def test_no_pictures_folder_is_invented_for_the_screenshots(home: Path) -> None:
    _user_dirs(home, "$HOME/Bilder", "$HOME/Videos")

    Settings().ensure_screenshots_dir()

    assert not (home / "Bilder").exists()


def test_a_chosen_screenshot_folder_is_not_created(home: Path) -> None:
    _user_dirs(home, "$HOME/Bilder", "$HOME/Videos")
    (home / "Bilder").mkdir()
    settings = Settings()
    settings.set_dir("screenshots_dir", str(home / "Bilder" / "Shots"))

    settings.ensure_screenshots_dir()

    assert not (home / "Bilder" / "Shots").exists()


def test_old_missing_defaults_move_to_the_system_folders(home: Path) -> None:
    # What the old fixed list stored on a German desktop with no ~/Pictures.
    _user_dirs(home, "$HOME/Bilder", "$HOME/Videos")
    (home / "Bilder").mkdir()
    _write_settings(
        photos_dir=str(home / "Bilder"),
        pictures_dir=str(home / "Pictures"),
        videos_dir=str(home / "Videos"),
        screenshots_dir=str(home / "Pictures" / "Screenshots"),
    )

    settings = Settings.load()

    assert settings.custom_dirs == []
    assert settings.pictures_dir == str(home / "Bilder")
    assert settings.screenshots_dir == str(home / "Bilder" / "Bildschirmfotos")
    # Written back, so the next start skips the migration.
    stored = json.loads((config.CONFIG_DIR / "settings.json").read_text(encoding="utf-8"))
    assert stored["folder_defaults_migrated"] is True
    assert stored["screenshots_dir"] == str(home / "Bilder" / "Bildschirmfotos")


def test_an_old_default_that_holds_pictures_is_kept(home: Path) -> None:
    _user_dirs(home, "$HOME/Bilder", "$HOME/Videos")
    (home / "Photos").mkdir()
    (home / "Photos" / "holiday.jpg").write_bytes(b"")
    _write_settings(photos_dir=str(home / "Photos"))

    settings = Settings.load()

    assert settings.photos_dir == str(home / "Photos")
    assert "photos_dir" in settings.custom_dirs


def test_a_removed_folder_stays_removed(home: Path) -> None:
    _user_dirs(home, "$HOME/Bilder", "$HOME/Videos")
    _write_settings(screenshots_dir="")

    settings = Settings.load()

    assert settings.screenshots_dir == ""
    assert "screenshots_dir" in settings.custom_dirs


def test_folders_follow_a_language_change(home: Path, monkeypatch) -> None:
    # Set up in English, then the system switches to German and
    # xdg-user-dirs renames the folders.
    monkeypatch.setenv("LC_ALL", "en_US.UTF-8")
    _user_dirs(home, "$HOME/Pictures", "$HOME/Videos")
    Settings.load().save()

    monkeypatch.setenv("LC_ALL", "de_DE.UTF-8")
    _user_dirs(home, "$HOME/Bilder", "$HOME/Videos")
    settings = Settings.load()

    assert settings.photos_dir == str(home / "Bilder")
    assert settings.screenshots_dir == str(home / "Bilder" / "Bildschirmfotos")


def test_a_chosen_folder_does_not_follow_the_system(home: Path) -> None:
    _user_dirs(home, "$HOME/Bilder", "$HOME/Videos")
    settings = Settings.load()
    settings.set_dir("photos_dir", "/mnt/fotos")
    settings.save()

    _user_dirs(home, "$HOME/Images", "$HOME/Vidéos")
    reloaded = Settings.load()

    assert reloaded.photos_dir == "/mnt/fotos"
    assert reloaded.videos_dir == str(home / "Vidéos")


# ── Desktop: no Screenshots category by default ───────────────────────────


def test_a_desktop_has_no_screenshot_folder_by_default(home: Path) -> None:
    _user_dirs(home, "$HOME/Bilder", "$HOME/Videos")
    (home / "Bilder").mkdir()

    settings = Settings.load(desktop=True)
    settings.ensure_screenshots_dir()

    assert settings.screenshots_dir == ""
    assert "screenshots" not in [key for key, _label, _path in settings.categories()]
    assert not (home / "Bilder" / "Bildschirmfotos").exists()
    # Photos still follows the system on a desktop.
    assert settings.photos_dir == str(home / "Bilder")


def test_a_desktop_drops_an_old_default_screenshot_folder(home: Path) -> None:
    # GNOME's screenshot tool made the folder, and the old fixed list picked
    # it up. The category goes; the files stay and still show under Photos.
    _user_dirs(home, "$HOME/Bilder", "$HOME/Videos")
    (home / "Bilder" / "Bildschirmfotos").mkdir(parents=True)
    (home / "Bilder" / "Bildschirmfotos" / "shot.png").write_bytes(b"")
    _write_settings(screenshots_dir=str(home / "Bilder" / "Bildschirmfotos"))

    settings = Settings.load(desktop=True)

    assert settings.screenshots_dir == ""
    assert "screenshots_dir" not in settings.custom_dirs
    assert (home / "Bilder" / "Bildschirmfotos" / "shot.png").exists()


def test_a_screenshot_folder_chosen_on_a_desktop_stays(home: Path) -> None:
    _user_dirs(home, "$HOME/Bilder", "$HOME/Videos")
    settings = Settings.load(desktop=True)
    settings.set_dir("screenshots_dir", str(home / "Bilder" / "Bildschirmfotos"))
    settings.save()

    reloaded = Settings.load(desktop=True)

    assert reloaded.screenshots_dir == str(home / "Bilder" / "Bildschirmfotos")
