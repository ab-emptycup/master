from __future__ import annotations

import json
from pathlib import Path

import pytest

from master.eagle.errors import UnsupportedURL
from master.eagle.url_normalize import normalize_url

FIXTURES_DIR = Path(__file__).parent / "fixtures" / "eagle"
VECTORS = json.loads((FIXTURES_DIR / "url_normalization.json").read_text())

SUCCESS_VECTORS = [v for v in VECTORS if "expected_origin" in v]
ERROR_VECTORS = [v for v in VECTORS if "error" in v]


@pytest.mark.parametrize("vector", SUCCESS_VECTORS, ids=[v["note"] for v in SUCCESS_VECTORS])
def test_normalize_url_success_vectors(vector: dict) -> None:
    result = normalize_url(vector["input"])
    assert result.origin == vector["expected_origin"]
    assert result.path == vector["expected_path_prefix"]
    assert result.raw_url == vector["input"]


@pytest.mark.parametrize("vector", ERROR_VECTORS, ids=[v["note"] for v in ERROR_VECTORS])
def test_normalize_url_error_vectors(vector: dict) -> None:
    with pytest.raises(UnsupportedURL) as excinfo:
        normalize_url(vector["input"])
    assert excinfo.value.code == "unsupported_url"
    assert excinfo.value.reason == vector["error"]


def test_all_vectors_are_covered() -> None:
    assert len(SUCCESS_VECTORS) + len(ERROR_VECTORS) == len(VECTORS)
    assert len(ERROR_VECTORS) > 0
    assert len(SUCCESS_VECTORS) > 0


def test_normalize_url_is_idempotent_for_success_vectors() -> None:
    for vector in SUCCESS_VECTORS:
        once = normalize_url(vector["input"])
        twice = normalize_url(once.origin + once.path)
        assert once.origin == twice.origin
        assert once.path == twice.path
