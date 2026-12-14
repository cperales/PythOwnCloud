"""
Tests for S3 ListObjectsV2 against a real database: flat vs delimited listings,
pagination, folders without an is_dir row, and clearing stale rows with DELETE.
"""

import re
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from pythowncloud.config import settings
from test_s3_uploads import S3_ACCESS_KEY, S3_SECRET_KEY, _put, _sign

KEYS = [
    "photos/a.jpg",
    "photos/b.jpg",
    "photos/c.jpg",
    "photos/2024/d.jpg",
    "photos/2025/e.jpg",
    "photos/2025/deep/f.jpg",
    "photos_old/g.jpg",
    "photosXold/h.jpg",
    "top.txt",
]


@pytest.fixture(scope="module")
def storage(tmp_path_factory):
    """Point the app and its database at a temp directory; restore afterwards."""
    path = tmp_path_factory.mktemp("s3-listing")
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(settings, "storage_path", str(path))
        mp.setattr(settings, "db_path_dir", str(path))
        mp.setattr(settings, "s3_access_key", S3_ACCESS_KEY)
        mp.setattr(settings, "s3_secret_key", S3_SECRET_KEY)
        yield path


@pytest.fixture(scope="module")
def client(storage):
    """TestClient as a context manager, so lifespan opens the database."""
    import pythowncloud.main as main
    import pythowncloud.infrastructure.fast_api as fast_api

    async def no_scan(container=None):
        return {}

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(fast_api, "run_scan", no_scan)
        with TestClient(main.app) as test_client:
            for key in KEYS:
                assert _put(test_client, f"/storage/{key}", b"x").status_code == 200
            yield test_client


def _list(client, **params):
    query = [(k.replace("_", "-"), v) for k, v in params.items()]
    url, headers = _sign("GET", "/storage", query)
    resp = client.get(url, headers=headers)
    assert resp.status_code == 200
    return resp.text


def _keys(xml):
    return re.findall(r"<Key>([^<]+)</Key>", xml)


def _prefixes(xml):
    return re.findall(r"<CommonPrefixes><Prefix>([^<]+)</Prefix>", xml)


def _walk(client, **params):
    """Follow continuation tokens; returns every page's (keys + prefixes)."""
    pages = []
    token = None
    while True:
        request = dict(params, continuation_token=token) if token else params
        xml = _list(client, **request)
        pages.append(_keys(xml) + _prefixes(xml))
        match = re.search(r"<NextContinuationToken>([^<]+)<", xml)
        if not match:
            assert "<IsTruncated>false</IsTruncated>" in xml
            return pages
        token = match.group(1)


class TestFlatListing:
    def test_no_delimiter_recurses(self, client):
        xml = _list(client, prefix="photos/")

        assert _keys(xml) == sorted(k for k in KEYS if k.startswith("photos/"))
        assert _prefixes(xml) == []
        assert "<Delimiter>" not in xml

    def test_prefix_is_not_a_like_pattern(self, client):
        assert _keys(_list(client, prefix="photos_old/")) == ["photos_old/g.jpg"]

    def test_paginates(self, client):
        pages = _walk(client, prefix="photos/", max_keys="2")

        assert len(pages) == 3
        assert sum(pages, []) == sorted(k for k in KEYS if k.startswith("photos/"))


class TestDelimitedListing:
    def test_lists_direct_children_only(self, client):
        xml = _list(client, prefix="photos/", delimiter="/")

        assert _keys(xml) == ["photos/a.jpg", "photos/b.jpg", "photos/c.jpg"]
        assert _prefixes(xml) == ["photos/2024/", "photos/2025/"]

    def test_folders_without_a_row_appear_at_the_root(self, client):
        xml = _list(client, delimiter="/")

        assert _keys(xml) == ["top.txt"]
        assert _prefixes(xml) == ["photos/", "photosXold/", "photos_old/"]

    def test_prefix_is_not_a_like_pattern(self, client):
        xml = _list(client, prefix="photos_old/", delimiter="/")

        assert _keys(xml) == ["photos_old/g.jpg"]

    def test_pages_through_every_entry_exactly_once(self, client):
        pages = _walk(client, prefix="photos/", delimiter="/", max_keys="2")

        assert [len(page) for page in pages] == [2, 2, 1]
        assert sorted(sum(pages, [])) == [
            "photos/2024/", "photos/2025/", "photos/a.jpg", "photos/b.jpg", "photos/c.jpg",
        ]

    def test_max_keys_zero_returns_an_empty_page(self, client):
        xml = _list(client, prefix="photos/", delimiter="/", max_keys="0")

        assert _keys(xml) == []
        assert _prefixes(xml) == []
        assert "<IsTruncated>false</IsTruncated>" in xml


class TestListObjectsV1Marker:
    """V1 clients (no list-type=2) page with ?marker=; ignoring it looped them forever."""

    def _walk_v1(self, client, **params):
        pages, marker = [], None
        while True:
            xml = _list(client, **(dict(params, marker=marker) if marker else params))
            pages.append(_keys(xml) + _prefixes(xml))
            match = re.search(r"<NextMarker>([^<]+)<", xml)
            if not match:
                assert "<IsTruncated>false</IsTruncated>" in xml
                return pages
            assert len(pages) < 10, "marker is not advancing"
            marker = match.group(1)

    def test_flat_listing_follows_marker(self, client):
        pages = self._walk_v1(client, prefix="photos/", max_keys="2")

        assert len(pages) == 3
        assert sum(pages, []) == sorted(k for k in KEYS if k.startswith("photos/"))

    def test_delimited_listing_follows_marker(self, client):
        pages = self._walk_v1(client, prefix="photos/", delimiter="/", max_keys="2")

        assert [len(page) for page in pages] == [2, 2, 1]

    def test_marker_starts_after_the_given_key(self, client):
        xml = _list(client, prefix="photos/", delimiter="/", marker="photos/a.jpg")

        assert _keys(xml) == ["photos/b.jpg", "photos/c.jpg"]
        assert _prefixes(xml) == []
        assert "<Marker>photos/a.jpg</Marker>" in xml

    def test_v2_ignores_marker_and_has_no_v1_fields(self, client):
        xml = _list(client, list_type="2", prefix="photos/", max_keys="2", marker="photos/b.jpg")

        assert _keys(xml) == ["photos/2024/d.jpg", "photos/2025/deep/f.jpg"]
        assert "<NextMarker>" not in xml
        assert "<Marker>" not in xml


class TestListObjectsV2StartAfter:
    """V2 clients can start a listing after a key; it used to come back from the top."""

    def test_start_after_skips_earlier_keys(self, client):
        xml = _list(client, list_type="2", prefix="photos/", delimiter="/", start_after="photos/a.jpg")

        assert _keys(xml) == ["photos/b.jpg", "photos/c.jpg"]
        assert _prefixes(xml) == []

    def test_continuation_token_takes_precedence_over_start_after(self, client):
        pages = _walk(client, list_type="2", prefix="photos/", start_after="photos/a.jpg", max_keys="1")

        assert pages == [["photos/b.jpg"], ["photos/c.jpg"]]

    def test_v1_ignores_start_after(self, client):
        xml = _list(client, prefix="photos/", delimiter="/", start_after="photos/a.jpg")

        assert _prefixes(xml) == ["photos/2024/", "photos/2025/"]
        assert "photos/a.jpg" in _keys(xml)


class TestDeleteClearsStaleRow:
    def test_listed_file_missing_from_disk_can_be_deleted(self, client, storage):
        key = "ghost/gone.jpg"
        assert _put(client, f"/storage/{key}", b"x").status_code == 200
        (storage / key).unlink()
        assert key in _keys(_list(client, prefix="ghost/"))

        url, headers = _sign("DELETE", f"/storage/{key}")
        resp = client.delete(url, headers=headers)

        assert resp.status_code == 204
        assert key not in _keys(_list(client, prefix="ghost/"))


class TestETagWithoutMD5:
    def test_listing_sends_the_same_placeholder_as_head(self, client):
        with sqlite3.connect(Path(settings.db_path_dir) / ".pythowncloud.db") as conn:
            conn.execute("UPDATE files SET md5 = '' WHERE path = 'top.txt'")

        xml = _list(client)
        url, headers = _sign("HEAD", "/storage/top.txt", [])
        head = client.head(url, headers=headers)

        listed = re.search(r"<Key>top.txt</Key>.*?<ETag>([^<]+)</ETag>", xml).group(1)
        assert listed == head.headers["etag"]
        assert re.fullmatch(r'"[0-9a-f]+-[0-9a-f]+"', listed)


class TestWebDAVSeesS3Folders:
    """Folders created only by S3 uploads have no is_dir row but must still be listed."""

    @pytest.fixture
    def dav_headers(self, monkeypatch):
        import base64
        from pythowncloud.passwords import hash_password

        monkeypatch.setattr(settings, "login_password_hash", hash_password("pw"))
        creds = base64.b64encode(b"admin:pw").decode()
        return {"Authorization": f"Basic {creds}", "Depth": "1"}

    def _hrefs(self, client, path, headers):
        resp = client.request("PROPFIND", path, headers=headers)
        assert resp.status_code == 207
        return re.findall(r"<D:href>([^<]*)</D:href>", resp.text)

    def test_root_lists_s3_only_folders(self, client, dav_headers):
        hrefs = self._hrefs(client, "/dav/", dav_headers)
        for folder in ("photos", "photos_old", "photosXold"):
            assert any(h.rstrip("/").endswith(f"/{folder}") for h in hrefs), (folder, hrefs)
        assert any(h.endswith("/top.txt") for h in hrefs)

    def test_subfolder_lists_nested_s3_only_folders(self, client, dav_headers):
        hrefs = [h.rstrip("/") for h in self._hrefs(client, "/dav/photos/", dav_headers)]
        assert "/dav/photos/2024" in hrefs
        assert "/dav/photos/2025" in hrefs
        assert "/dav/photos/a.jpg" in hrefs
        assert not any(h.endswith("/deep") for h in hrefs)
