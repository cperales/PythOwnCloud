"""
Tests for helpers.safe_path: traversal and storage-root protection (issue #20).
"""

import pytest
from fastapi import HTTPException

from pythowncloud.config import settings
from pythowncloud.helpers import safe_path

# Every one of these resolves to the storage root itself
ROOT_ALIASES = ["", ".", "/", "./", "d/.."]


@pytest.fixture
def storage(tmp_path, monkeypatch):
    path = tmp_path / "storage"
    path.mkdir()
    monkeypatch.setattr(settings, "storage_path", str(path))
    return path.resolve()


@pytest.mark.parametrize("key", ROOT_ALIASES)
def test_root_is_refused_when_not_allowed(storage, key):
    with pytest.raises(HTTPException) as exc:
        safe_path(key, allow_root=False)
    assert exc.value.status_code == 403


@pytest.mark.parametrize("key", ROOT_ALIASES)
def test_root_is_allowed_by_default(storage, key):
    assert safe_path(key) == storage


@pytest.mark.parametrize("key", ["../storage2/x", "../outside", "a/../../storage2"])
def test_paths_outside_storage_are_refused(storage, key):
    # storage2 shares the root's name as a string prefix but is a sibling
    with pytest.raises(HTTPException) as exc:
        safe_path(key)
    assert exc.value.status_code == 403


def test_normal_path(storage):
    assert safe_path("a/b.txt", allow_root=False) == storage / "a" / "b.txt"
