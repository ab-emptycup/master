from __future__ import annotations

import json
from pathlib import Path

import pytest

from master.eagle import EAGLE_API_VERSION, EAGLE_PROTOCOL_VERSION, EAGLE_SCHEMA_VERSION

FIXTURES_DIR = Path(__file__).parent / "fixtures" / "eagle"

FIXTURE_NAMES = [
    "handshake_response.json",
    "capture_request.json",
    "capture_response.json",
    "submission_status.json",
    "error_response.json",
    "page_mapping.json",
    "eligible_tasks.json",
]

# Fixtures that carry a top-level schema_version matching the protocol schema version.
SCHEMA_VERSIONED_FIXTURES = [
    "handshake_response.json",
    "capture_request.json",
    "capture_response.json",
    "submission_status.json",
    "page_mapping.json",
    "eligible_tasks.json",
]

URL_NORMALIZATION_REQUIRED_FIELDS = {"input"}
URL_NORMALIZATION_OPTIONAL_FIELDS = {
    "expected_origin",
    "expected_path_prefix",
    "error",
    "note",
}


def load_fixture(name: str) -> dict:
    return json.loads((FIXTURES_DIR / name).read_text())


@pytest.mark.parametrize("name", FIXTURE_NAMES)
def test_fixture_parses_as_json(name: str) -> None:
    data = load_fixture(name)
    assert isinstance(data, dict)


@pytest.mark.parametrize("name", SCHEMA_VERSIONED_FIXTURES)
def test_fixture_schema_version_matches_protocol(name: str) -> None:
    data = load_fixture(name)
    assert data["schema_version"] == EAGLE_SCHEMA_VERSION


def test_handshake_response_api_version_matches_protocol() -> None:
    data = load_fixture("handshake_response.json")
    assert data["api_version"] == EAGLE_API_VERSION


def test_protocol_version_constants_agree() -> None:
    assert EAGLE_PROTOCOL_VERSION == EAGLE_API_VERSION == EAGLE_SCHEMA_VERSION


def test_error_response_has_required_fields() -> None:
    data = load_fixture("error_response.json")
    error = data["error"]
    assert set(error.keys()) == {"code", "message", "retryable", "details"}
    assert isinstance(error["code"], str)
    assert isinstance(error["message"], str)
    assert isinstance(error["retryable"], bool)
    assert isinstance(error["details"], dict)


def test_url_normalization_vectors_load() -> None:
    vectors = json.loads((FIXTURES_DIR / "url_normalization.json").read_text())
    assert isinstance(vectors, list)
    assert len(vectors) > 0
    allowed_fields = URL_NORMALIZATION_REQUIRED_FIELDS | URL_NORMALIZATION_OPTIONAL_FIELDS
    for vector in vectors:
        assert vector.keys() >= URL_NORMALIZATION_REQUIRED_FIELDS
        assert vector.keys() <= allowed_fields
        assert isinstance(vector["input"], str)
        has_success_fields = "expected_origin" in vector or "expected_path_prefix" in vector
        has_error = "error" in vector
        # a vector describes either a successful normalization or a rejection, not both
        assert has_success_fields != has_error
        if has_success_fields:
            assert "expected_origin" in vector and "expected_path_prefix" in vector
            assert isinstance(vector["expected_origin"], str)
            assert isinstance(vector["expected_path_prefix"], str)
        if has_error:
            assert isinstance(vector["error"], str)


def test_url_normalization_covers_required_cases() -> None:
    vectors = json.loads((FIXTURES_DIR / "url_normalization.json").read_text())
    notes = " ".join(v.get("note", "") for v in vectors)
    inputs = [v["input"] for v in vectors]

    # non-default and default ports
    assert any(":8080" in i for i in inputs)
    assert any(":443" in i for i in inputs)

    # rejected schemes and forms
    assert any(i.startswith("ftp://") for i in inputs)
    assert any(i.startswith("chrome://") for i in inputs)
    assert any("@" in i for i in inputs)  # URL credentials
    assert any("\\" in i for i in inputs)  # literal backslash
    assert any("%2F" in i or "%2f" in i for i in inputs)
    assert any("%5C" in i or "%5c" in i for i in inputs)

    # IDNA and IPv6
    assert "münchen" in "".join(inputs)
    assert any(i.startswith("http://[") for i in inputs)
    assert any("%25" in i for i in inputs)  # zone id rejected

    # segment boundary coverage
    assert "segment boundary" in notes
