"""Several Nextcloud folders in the index.

Each folder is scanned into its own category, the Overview folds all of them
in as it did the one, and forgetting a folder clears only its own rows — not
the thumbnail a second folder still shows for the same server file.
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest

scanner_mod = pytest.importorskip("muga.scanner")

from muga.database import Database  # noqa: E402
from muga.models import NC_CATEGORY_SQL, is_nc_category  # noqa: E402
from muga.thumbnails import Thumbnailer  # noqa: E402

DAV_ROOT = "/remote.php/dav/files/alice"


class FakeClient:
    def __init__(self, tree: dict[str, list[str]], *, gone=()) -> None:
        self.dav_root = DAV_ROOT
        self._tree = tree
        self._gone = set(gone)

    def list_files(self, folder):
        if folder in self._gone:
            raise FileNotFoundError(folder)
        return [
            {"dav_path": f"{DAV_ROOT}/{folder}/{name}", "name": name.rsplit("/", 1)[-1],
             "mtime": 1.7e9, "size": 1000 + len(name)}
            for name in self._tree.get(folder, [])
        ]

    def ensure_thumbnail(self, dav, size=256, remote_mtime=None):
        return None


@pytest.fixture
def db(tmp_path):
    return Database(tmp_path / "index.sqlite3")


@pytest.fixture
def scanner(db):
    return scanner_mod.MediaScanner(db, Thumbnailer())


def _add(db, path, category, name, size, *, thumb=None, media_type="image"):
    db.upsert_remote_media(
        path=path, category=category, media_type=media_type, folder="/",
        name=name, mtime=time.time(), size=size, thumb_path=thumb,
    )


# ---------------------------------------------------------------------------
# Keys
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(("key", "expected"), [
    ("nextcloud", True), ("nextcloud:1", True), ("nextcloud:12", True),
    ("nextcloudx", False), ("photos", False), ("", False), (None, False),
    ("location:0", False),
])
def test_nextcloud_keys_are_recognised(key, expected) -> None:
    assert is_nc_category(key) is expected


def test_the_sql_test_matches_the_python_one(db) -> None:
    keys = ["nextcloud", "nextcloud:1", "nextcloud:22", "Nextcloud", "nextcloudx", "photos"]
    for i, key in enumerate(keys):
        _add(db, f"/x/{i}.jpg", key, f"{i}.jpg", i)
    db.commit()
    rows = db.conn.execute(f"SELECT category FROM media WHERE {NC_CATEGORY_SQL}").fetchall()
    assert sorted(r["category"] for r in rows) == sorted(k for k in keys if is_nc_category(k))


# ---------------------------------------------------------------------------
# Scanning
# ---------------------------------------------------------------------------

def test_each_folder_is_scanned_into_its_own_category(scanner, db) -> None:
    client = FakeClient({"Photos": ["a.jpg", "Holidays/b.jpg"], "Photos/Holidays": ["b.jpg"]})
    assert scanner.scan_nc_structure(client, "Photos", "nextcloud") is True
    assert scanner.scan_nc_structure(client, "Photos/Holidays", "nextcloud:1") is True
    assert sorted(i.name for i in db.list_media("nextcloud", media_filter="both")) == ["a.jpg", "b.jpg"]
    assert [i.name for i in db.list_media("nextcloud:1", media_filter="both")] == ["b.jpg"]
    # The same server file sits in both, as one row per category.
    shared = f"nextcloud://{DAV_ROOT.lstrip('/')}/Photos/Holidays/b.jpg"
    assert db.get_media_by_path(shared, "nextcloud") is not None
    assert db.get_media_by_path(shared, "nextcloud:1") is not None


def test_a_rescan_of_one_folder_leaves_the_others_alone(scanner, db) -> None:
    client = FakeClient({"A": ["1.jpg"], "B": ["2.jpg"]})
    scanner.scan_nc_structure(client, "A", "nextcloud")
    scanner.scan_nc_structure(client, "B", "nextcloud:1")
    emptied = FakeClient({"A": [], "B": ["2.jpg"]})
    assert scanner.scan_nc_structure(emptied, "A", "nextcloud") is True
    assert db.count_media("nextcloud") == 0
    assert db.count_media("nextcloud:1") == 1


def test_a_vanished_folder_prunes_only_its_category(scanner, db) -> None:
    client = FakeClient({"A": ["1.jpg"], "B": ["2.jpg"]})
    scanner.scan_nc_structure(client, "A", "nextcloud")
    scanner.scan_nc_structure(client, "B", "nextcloud:1")
    gone = FakeClient({"A": ["1.jpg"]}, gone={"B"})
    assert scanner.scan_nc_structure(gone, "B", "nextcloud:1") is True
    assert scanner.missing_root == {"nextcloud:1": "B"}
    assert db.count_media("nextcloud") == 1
    assert scanner.scan_nc_structure(client, "B", "nextcloud:1") is True
    assert scanner.missing_root == {}


def test_the_full_scan_hands_every_folder_its_category(scanner, db) -> None:
    client = FakeClient({"A": ["1.jpg"], "B": ["2.jpg"]})
    scanner.scan([("nextcloud", "A", "A"), ("nextcloud:1", "B", "B")], nc_client=client)
    assert db.count_media("nextcloud") == 1
    assert db.count_media("nextcloud:1") == 1


def test_a_local_file_is_never_claimed_by_a_nextcloud_folder(scanner, tmp_path) -> None:
    """A Nextcloud folder's path is on the server; a local directory of the
    same name must not pull local files into its tab."""
    photo = tmp_path / "B" / "x.jpg"
    photo.parent.mkdir()
    photo.write_bytes(b"x")
    claims = scanner.categories_for(photo, [("nextcloud:1", "B", str(tmp_path)),
                                            ("nextcloud", "A", str(tmp_path))])
    assert claims == []


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------

def test_the_overview_folds_in_every_folder(db) -> None:
    _add(db, "/home/u/Photos/local.jpg", "photos", "local.jpg", 1)
    _add(db, "nextcloud://a.jpg", "nextcloud", "a.jpg", 2)
    _add(db, "nextcloud://b.jpg", "nextcloud:1", "b.jpg", 3)
    _add(db, "nextcloud://v.mp4", "nextcloud:1", "v.mp4", 4, media_type="video")
    db.commit()
    with_nc = {i.name for i in db.list_media("pictures", include_nc=True, media_filter="both")}
    assert with_nc == {"local.jpg", "a.jpg", "b.jpg", "v.mp4"}
    without = {i.name for i in db.list_media("pictures", include_nc=False, media_filter="both")}
    assert without == {"local.jpg"}
    assert db.count_media("pictures", include_nc=True, media_filter="both") == 4


def test_the_overview_filter_applies_to_nextcloud_too(db) -> None:
    _add(db, "/home/u/Photos/l.jpg", "photos", "l.jpg", 1)
    _add(db, "/home/u/Videos/l.mp4", "videos", "l.mp4", 2, media_type="video")
    _add(db, "nextcloud://r.jpg", "nextcloud", "r.jpg", 3)
    _add(db, "nextcloud://r.mp4", "nextcloud", "r.mp4", 4, media_type="video")
    db.commit()

    def names(media_filter):
        return {i.name for i in db.list_media(
            "pictures", include_nc=True, media_filter=media_filter)}

    assert names("images") == {"l.jpg", "r.jpg"}
    assert names("videos") == {"l.mp4", "r.mp4"}


def test_a_server_file_in_two_folders_is_shown_once_in_the_overview(db) -> None:
    _add(db, "nextcloud://Photos/Holidays/b.jpg", "nextcloud", "b.jpg", 5)
    _add(db, "nextcloud://Photos/Holidays/b.jpg", "nextcloud:1", "b.jpg", 5)
    db.commit()
    assert [i.name for i in db.list_media("pictures", include_nc=True)] == ["b.jpg"]


def test_a_local_view_merged_with_nextcloud_takes_every_folder(db) -> None:
    _add(db, "/home/u/Photos/local.jpg", "photos", "local.jpg", 1)
    _add(db, "nextcloud://a.jpg", "nextcloud", "a.jpg", 2)
    _add(db, "nextcloud://b.jpg", "nextcloud:2", "b.jpg", 3)
    db.commit()
    names = {i.name for i in db.list_media("photos", include_nc=True)}
    assert names == {"local.jpg", "a.jpg", "b.jpg"}
    # A Nextcloud tab itself is not merged with the others.
    assert {i.name for i in db.list_media("nextcloud:2", include_nc=True)} == {"b.jpg"}


def test_the_overview_folder_tiles_leave_nextcloud_out(db) -> None:
    db.upsert_remote_media(path="/home/u/Photos/x/l.jpg", category="photos", media_type="image",
                           folder="x", name="l.jpg", mtime=1.0, size=1, thumb_path=None)
    db.upsert_remote_media(path="nextcloud://y/r.jpg", category="nextcloud:1", media_type="image",
                           folder="y", name="r.jpg", mtime=1.0, size=2, thumb_path=None)
    db.commit()
    assert [f[0] for f in db.child_folders("pictures", None)] == ["x"]
    assert [f[0] for f in db.child_folders("nextcloud:1", None)] == ["y"]


# ---------------------------------------------------------------------------
# Forgetting a folder
# ---------------------------------------------------------------------------

def test_clearing_a_folder_keeps_a_thumbnail_another_folder_shows(db, tmp_path: Path) -> None:
    shared_thumb = tmp_path / "shared.jpg"
    own_thumb = tmp_path / "own.jpg"
    shared_thumb.write_bytes(b"x")
    own_thumb.write_bytes(b"y")
    _add(db, "nextcloud://Photos/Holidays/b.jpg", "nextcloud", "b.jpg", 5, thumb=str(shared_thumb))
    _add(db, "nextcloud://Photos/a.jpg", "nextcloud", "a.jpg", 6, thumb=str(own_thumb))
    _add(db, "nextcloud://Photos/Holidays/b.jpg", "nextcloud:1", "b.jpg", 5, thumb=str(shared_thumb))
    db.commit()

    only_here = db.clear_category("nextcloud")

    assert only_here == ["nextcloud://Photos/a.jpg"]
    assert shared_thumb.exists(), "the other folder's tile lost its thumbnail"
    assert not own_thumb.exists()
    assert db.count_media("nextcloud") == 0
    assert db.count_media("nextcloud:1") == 1


def test_clearing_an_empty_category_returns_nothing(db) -> None:
    assert db.clear_category("nextcloud:4") == []
