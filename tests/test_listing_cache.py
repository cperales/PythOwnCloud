"""
Listing cache invalidation, and every protocol seeing the same folders.

Before the shared ListingService, the browser cached the root under "/" while
invalidation popped "", only the direct parent of a change was invalidated, and
an S3 directory marker invalidated nothing, so new folders could stay hidden
for the 30 s cache lifetime.
"""

import base64
import re

import pytest
from fastapi.testclient import TestClient

from pythowncloud.config import settings
from pythowncloud.domain.entities import FolderListing
from pythowncloud.infrastructure.repositories.ttl_cache import TTLListingCache
from pythowncloud.passwords import hash_password
from test_s3_uploads import S3_ACCESS_KEY, S3_SECRET_KEY, _put, _sign

API_KEY = "listing-cache-key"
PASSWORD = "listing-cache-password"
BASIC = {"Authorization": "Basic " + base64.b64encode(f"admin:{PASSWORD}".encode()).decode()}


class TestTTLListingCache:
    KEYS = ["", "a", "a/b", "a/b/c", "a/bc", "other"]

    @pytest.fixture
    def cache(self):
        cache = TTLListingCache()
        for key in self.KEYS:
            cache.put(key, FolderListing(path=key), cache.generation())
        return cache

    def _left(self, cache):
        return [k for k in self.KEYS if cache.get(k) is not None]

    def test_ancestors_itself_and_below(self, cache):
        cache.invalidate("a/b")
        assert self._left(cache) == ["a/bc", "other"]

    def test_deep_file(self, cache):
        cache.invalidate("a/b/c/new.txt")
        assert self._left(cache) == ["a/bc", "other"]

    def test_top_level_file_invalidates_root(self, cache):
        cache.invalidate("new.txt")
        assert self._left(cache) == ["a", "a/b", "a/b/c", "a/bc", "other"]

    @pytest.mark.parametrize("root", ["", ".", "/"])
    def test_root_clears_everything(self, cache, root):
        cache.invalidate(root)
        assert self._left(cache) == []

    def test_listing_read_before_an_invalidation_is_not_cached(self):
        cache = TTLListingCache()
        before = cache.generation()  # a listing query starts
        cache.invalidate("docs/new.txt")  # an upload finishes meanwhile
        cache.put("docs", FolderListing(path="docs"), before)
        assert cache.get("docs") is None

    @pytest.mark.parametrize("spelling", ["/a/b/", "a/b/"])
    def test_one_key_format(self, cache, spelling):
        assert cache.get(spelling) is not None


@pytest.fixture(scope="module")
def client(tmp_path_factory):
    import pythowncloud.main as main
    import pythowncloud.infrastructure.fast_api as fast_api

    async def no_scan(container=None):
        return {}

    path = tmp_path_factory.mktemp("listing-cache")
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(settings, "storage_path", str(path))
        mp.setattr(settings, "db_path_dir", str(path))
        mp.setattr(settings, "api_key", API_KEY)
        mp.setattr(settings, "login_password_hash", hash_password(PASSWORD))
        mp.setattr(settings, "s3_access_key", S3_ACCESS_KEY)
        mp.setattr(settings, "s3_secret_key", S3_SECRET_KEY)
        mp.setattr(fast_api, "run_scan", no_scan)
        with TestClient(main.app) as test_client:
            r = test_client.post("/login", data={"password": PASSWORD}, follow_redirects=False)
            assert r.status_code == 303
            yield test_client


def _browse_names(client, path=""):
    resp = client.get(f"/browse/{path}")
    assert resp.status_code == 200, resp.text
    return re.findall(r'<a href="/browse/[^"]*/">([^<]+)</a>', resp.text)


def _s3_prefixes(client, prefix=""):
    url, headers = _sign("GET", "/storage", [("delimiter", "/"), ("list-type", "2"), ("prefix", prefix)])
    resp = client.get(url, headers=headers)
    assert resp.status_code == 200, resp.text
    return re.findall(r"<CommonPrefixes><Prefix>([^<]+)</Prefix>", resp.text)


def _s3_keys(client, prefix):
    url, headers = _sign("GET", "/storage", [("delimiter", "/"), ("list-type", "2"), ("prefix", prefix)])
    return re.findall(r"<Key>([^<]+)</Key>", client.get(url, headers=headers).text)


def _dav_folders(client, path=""):
    resp = client.request("PROPFIND", f"/dav/{path}", headers={**BASIC, "Depth": "1"})
    assert resp.status_code == 207, resp.text
    hrefs = re.findall(r"<D:href>([^<]+)</D:href>", resp.text)
    return sorted(h.rstrip("/").rsplit("/", 1)[-1] for h in hrefs[1:] if h.endswith("/"))


def _rest_folders(client, path=""):
    resp = client.get(f"/files/{path}", headers={"X-API-Key": API_KEY})
    assert resp.status_code == 200, resp.text
    return sorted(i["name"] for i in resp.json()["items"] if i["is_dir"])


def test_deep_s3_upload_shows_in_cached_ancestors(client):
    _browse_names(client)  # caches the root listing
    assert _put(client, "/storage/x/y/z.txt", b"z").status_code == 200

    assert "x" in _browse_names(client)
    assert _browse_names(client, "x/") == ["y"]


def test_s3_directory_marker_shows_in_cached_listing(client):
    assert _put(client, "/storage/x/y/z.txt", b"z").status_code == 200
    _browse_names(client, "x/")  # caches x
    assert _put(client, "/storage/x/marker/", b"").status_code == 200

    assert _browse_names(client, "x/") == ["marker", "y"]


def test_deleted_folder_leaves_no_cached_children(client):
    assert _put(client, "/storage/gone/sub/f.txt", b"f").status_code == 200
    assert _s3_keys(client, "gone/sub/") == ["gone/sub/f.txt"]  # caches gone/sub
    assert client.request("DELETE", "/dav/gone", headers=BASIC).status_code == 204

    assert _s3_keys(client, "gone/sub/") == []


def test_every_protocol_lists_the_same_folders(client):
    assert _put(client, "/storage/same/s3only/deep/k.bin", b"k").status_code == 200
    assert client.request("MKCOL", "/dav/same/davdir", headers=BASIC).status_code == 201
    assert client.post("/mkdir/same/restdir", headers={"X-API-Key": API_KEY}).status_code == 200

    expected = ["davdir", "restdir", "s3only"]
    assert _browse_names(client, "same/") == expected
    assert _dav_folders(client, "same/") == expected
    assert _rest_folders(client, "same") == expected
    assert _s3_prefixes(client, "same/") == [f"same/{name}/" for name in expected]
