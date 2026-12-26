"""Several Nextcloud folders in the settings, and an older install's one.

The first folder keeps the category key "nextcloud" it always had, so the
index rows, sort choices and navigation place of an upgraded install stay
where they are; later folders are "nextcloud:<n>". A linked Online Accounts
account is stored by its id only — never with a password.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from muga import config
from muga.config import Settings, nc_folder_label, nc_folder_path


@pytest.fixture
def config_dir(tmp_path: Path, monkeypatch) -> Path:
    monkeypatch.setattr(config, "CONFIG_DIR", tmp_path / "config")
    config.CONFIG_DIR.mkdir(parents=True)
    return config.CONFIG_DIR


def _write(config_dir: Path, data: dict) -> None:
    (config_dir / "settings.json").write_text(json.dumps(data), encoding="utf-8")


def _read(config_dir: Path) -> dict:
    return json.loads((config_dir / "settings.json").read_text(encoding="utf-8"))


def _connected(**kw) -> Settings:
    base = dict(nextcloud_url="https://cloud.example.com", nextcloud_user="alice",
                nextcloud_enabled=True, nextcloud_folders_migrated=True)
    base.update(kw)
    return Settings(**base)


# ---------------------------------------------------------------------------
# Paths and labels
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(("raw", "clean"), [
    ("Photos", "Photos"),
    ("/Photos/", "Photos"),
    ("  /Photos//2024/./ ", "Photos/2024"),
    ("", ""),
    ("/", ""),
    ("Photos/../secret", ""),
    (None, ""),
    (42, ""),
])
def test_folder_paths_are_stored_relative_and_clean(raw, clean) -> None:
    assert nc_folder_path(raw) == clean


@pytest.mark.parametrize(("entry", "label"), [
    ({"path": "Photos/Holidays", "name": ""}, "Holidays"),
    ({"path": "Photos", "name": "  Family  "}, "Family"),
    ({"path": "", "name": ""}, "Nextcloud"),
    ({}, "Nextcloud"),
])
def test_folder_labels(entry, label) -> None:
    assert nc_folder_label(entry) == label


# ---------------------------------------------------------------------------
# Migration of the single folder
# ---------------------------------------------------------------------------

def test_an_older_install_keeps_its_folder_under_the_old_key(config_dir) -> None:
    _write(config_dir, {
        "nextcloud_url": "https://cloud.example.com", "nextcloud_user": "alice",
        "nextcloud_enabled": True, "nextcloud_photos_path": "/Camera Uploads/",
        "media_folder_order": ["photos", "nextcloud", "videos"],
        "sort_modes": {"nextcloud": "date_desc"},
    })
    loaded = Settings.load()
    assert loaded.nextcloud_folders == [
        {"key": "nextcloud", "path": "Camera Uploads", "name": "Nextcloud"},
    ]
    assert loaded.nextcloud_folders_migrated is True
    # Same category, same label, same place, same sort choice.
    assert ("nextcloud", "Nextcloud", "Camera Uploads") in loaded.categories()
    assert loaded.media_folder_order == ["photos", "nextcloud", "videos"]
    assert loaded.get_sort_mode("nextcloud") == "date_desc"
    # Written back once, so the next start does not migrate again.
    assert _read(config_dir)["nextcloud_folders_migrated"] is True


def test_an_older_install_without_a_path_gets_photos(config_dir) -> None:
    _write(config_dir, {"nextcloud_url": "https://cloud.example.com",
                        "nextcloud_user": "alice", "nextcloud_photos_path": ""})
    assert Settings.load().nextcloud_folders[0]["path"] == "Photos"


def test_an_install_without_nextcloud_migrates_to_nothing(config_dir) -> None:
    _write(config_dir, {"theme": "dark"})
    loaded = Settings.load()
    assert loaded.nextcloud_folders == [] and loaded.nextcloud_folders_migrated


def test_fresh_settings_need_no_migration() -> None:
    assert Settings.defaults().nextcloud_folders_migrated is True


def test_settings_built_from_fields_answer_as_migrated() -> None:
    settings = Settings(nextcloud_url="https://cloud.example.com", nextcloud_user="alice",
                        nextcloud_photos_path="Pics")
    assert settings.nc_folders() == [{"key": "nextcloud", "path": "Pics", "name": "Nextcloud"}]
    assert settings.nextcloud_folders == [], "reading must not change the settings"


def test_a_hand_edited_list_is_cleaned_up(config_dir) -> None:
    _write(config_dir, {
        "nextcloud_url": "https://cloud.example.com", "nextcloud_user": "alice",
        "nextcloud_folders_migrated": True,
        "nextcloud_folders": [
            {"key": "nextcloud", "path": "/Photos/", "name": "Family"},
            "junk",
            {"key": "nextcloud:1", "path": "Photos", "name": ""},       # same path
            {"key": "nextcloud", "path": "Other", "name": ""},          # same key
            {"key": "photos", "path": "Mine", "name": ""},              # not ours
            {"key": "nextcloud:2", "path": "../etc", "name": ""},       # bad path
            {"key": 7, "path": "Seven", "name": ""},                    # bad key
            {"key": "nextcloud:3", "path": "Docs", "name": None},
        ],
        "nextcloud_goa_suggested": ["account_1", "", 5],
    })
    loaded = Settings.load()
    assert loaded.nextcloud_folders == [
        {"key": "nextcloud", "path": "Photos", "name": "Family"},
        {"key": "nextcloud:3", "path": "Docs", "name": ""},
    ]
    assert loaded.nextcloud_goa_suggested == ["account_1"]
    assert _read(config_dir)["nextcloud_folders"] == loaded.nextcloud_folders


def test_a_clean_list_is_not_rewritten(config_dir) -> None:
    folders = [{"key": "nextcloud", "path": "Photos", "name": ""}]
    _write(config_dir, {"nextcloud_folders_migrated": True, "nextcloud_folders": folders})
    loaded = Settings.load()
    assert loaded._sanitize_nextcloud_folders() is False
    assert loaded.nextcloud_folders == folders


# ---------------------------------------------------------------------------
# Several folders
# ---------------------------------------------------------------------------

def test_every_folder_is_a_category_of_its_own() -> None:
    settings = _connected()
    assert settings.add_nc_folders(["Photos", "/Photos/Holidays/", "Shared/Family"]) == [
        "nextcloud", "nextcloud:1", "nextcloud:2",
    ]
    settings.update_nc_folder("nextcloud:2", name="Family")
    cats = [c for c in settings.categories() if c[0].startswith("nextcloud")]
    # Labelled "Nextcloud", never after the folder, until renamed.
    assert cats == [
        ("nextcloud", "Nextcloud", "Photos"),
        ("nextcloud:1", "Nextcloud", "Photos/Holidays"),
        ("nextcloud:2", "Family", "Shared/Family"),
    ]
    assert [e["name"] for e in settings.nextcloud_folders] == [
        "Nextcloud", "Nextcloud", "Family",
    ]
    assert settings.nc_category_keys() == ["nextcloud", "nextcloud:1", "nextcloud:2"]
    assert settings.media_folder_order[-3:] == ["nextcloud", "nextcloud:1", "nextcloud:2"]
    # Every Nextcloud tab sorts by folder until the user picks otherwise.
    assert settings.get_sort_mode("nextcloud:1") == "folder"
    # The first folder is still where an older Muga looks for it.
    assert settings.nextcloud_photos_path == "Photos"


def test_no_categories_while_nextcloud_is_off() -> None:
    settings = _connected(nextcloud_enabled=False)
    settings.add_nc_folders(["Photos"])
    assert not [c for c in settings.categories() if c[0].startswith("nextcloud")]


def test_adding_skips_known_and_unusable_paths() -> None:
    settings = _connected()
    settings.add_nc_folders(["Photos"])
    order = list(settings.media_folder_order)
    assert settings.add_nc_folders(["/Photos", "", "a/../b"]) == []
    assert settings.media_folder_order == order


def test_adding_migrates_an_unmigrated_settings_first() -> None:
    settings = Settings(nextcloud_url="https://cloud.example.com", nextcloud_user="alice",
                        nextcloud_photos_path="Pics", media_folder_order=["nextcloud"])
    assert settings.add_nc_folders(["Other"]) == ["nextcloud:1"]
    assert [e["key"] for e in settings.nextcloud_folders] == ["nextcloud", "nextcloud:1"]
    assert settings.media_folder_order == ["nextcloud", "nextcloud:1"]


def test_keys_are_not_shifted_by_a_removal() -> None:
    settings = _connected()
    settings.add_nc_folders(["A", "B", "C"])
    settings.remove_nc_folder("nextcloud:1")
    assert settings.nc_category_keys() == ["nextcloud", "nextcloud:2"]
    # The gap is filled by the next folder added, whose rows start empty.
    assert settings.add_nc_folders(["D"]) == ["nextcloud:1"]


def test_removing_a_folder_drops_its_order_sorts_and_last_view() -> None:
    settings = _connected(last_category="nextcloud:1")
    settings.add_nc_folders(["A", "B"])
    settings.sort_modes = {"nextcloud:1": "name", "nextcloud:1\x00B/x": "date",
                           "nextcloud": "date", "nextcloud:10": "name"}
    assert settings.remove_nc_folder("nextcloud:1") is True
    assert settings.nc_category_keys() == ["nextcloud"]
    assert "nextcloud:1" not in settings.media_folder_order
    assert settings.sort_modes == {"nextcloud": "date", "nextcloud:10": "name"}
    assert settings.last_category == ""
    assert settings.remove_nc_folder("nextcloud:1") is False


def test_removing_the_first_folder_leaves_the_others_where_they_are() -> None:
    settings = _connected()
    settings.add_nc_folders(["A", "B"])
    settings.remove_nc_folder("nextcloud")
    assert settings.nc_folder("nextcloud") is None
    assert settings.nc_folder("nextcloud:1")["path"] == "B"
    # The next folder takes the free first key again.
    assert settings.add_nc_folders(["C"]) == ["nextcloud"]
    assert settings.nextcloud_photos_path == "C"


def test_updating_a_folder() -> None:
    settings = _connected()
    settings.add_nc_folders(["A"])
    assert settings.update_nc_folder("nextcloud", name="  Mine ") is False
    assert settings.nc_folder("nextcloud")["name"] == "Mine"
    assert settings.update_nc_folder("nextcloud", path="/A/") is False
    assert settings.update_nc_folder("nextcloud", path="..") is False
    assert settings.update_nc_folder("nextcloud", path="/B/") is True
    assert settings.nc_folder("nextcloud") == {"key": "nextcloud", "path": "B", "name": "Mine"}
    assert settings.nextcloud_photos_path == "B"
    assert settings.update_nc_folder("nextcloud:5", path="C") is False


def test_clearing_forgets_every_folder() -> None:
    settings = _connected(last_category="nextcloud:1")
    settings.add_nc_folders(["A", "B"])
    settings.media_folder_order = ["photos", "nextcloud", "nextcloud:1", "videos"]
    assert settings.clear_nc_folders() == ["nextcloud", "nextcloud:1"]
    assert settings.nextcloud_folders == []
    assert settings.media_folder_order == ["photos", "videos"]
    assert settings.last_category == ""
    # Cleared means cleared — not "migrate again from nextcloud_photos_path".
    assert settings.nc_folders() == []


def test_clearing_keeps_a_local_last_view() -> None:
    settings = _connected(last_category="videos")
    settings.clear_nc_folders()
    assert settings.last_category == "videos"


# ---------------------------------------------------------------------------
# A linked account is stored without a password
# ---------------------------------------------------------------------------

def test_a_linked_account_round_trips_without_a_password(config_dir) -> None:
    settings = _connected(nextcloud_goa_account_id="account_1",
                          nextcloud_goa_suggested=["account_1"])
    settings.add_nc_folders(["Photos", "Photos/Holidays"])
    settings.save()
    raw = (config_dir / "settings.json").read_text(encoding="utf-8")
    assert "password" not in raw.lower()
    loaded = Settings.load()
    assert loaded.nextcloud_goa_account_id == "account_1"
    assert loaded.nextcloud_goa_suggested == ["account_1"]
    assert loaded.nc_category_keys() == ["nextcloud", "nextcloud:1"]


def test_the_settings_page_copies_the_nextcloud_fields() -> None:
    """adopt_nc_settings takes exactly these over from the gallery."""
    fields = set(Settings.__dataclass_fields__)
    assert set(config.NC_SETTINGS_FIELDS) <= fields
    for name in ("nextcloud_folders", "nextcloud_goa_account_id",
                 "nextcloud_goa_suggested", "media_folder_order"):
        assert name in config.NC_SETTINGS_FIELDS
