"""Integrity tests for the diff fixtures library."""

import pytest
from unidiff.patch import PatchSet

from diff_analyzer.config import Settings
from diff_fixtures import FIXTURE_NAMES, FIXTURES_DIR, fixture_bytes, fixture_path, fixture_text


def test_fixtures_directory_matches_registry() -> None:
    expected = {f"{name}.diff" for name in FIXTURE_NAMES}
    actual = {path.name for path in FIXTURES_DIR.iterdir() if path.is_file()}

    assert actual == expected
    for name in FIXTURE_NAMES:
        assert fixture_path(name).is_file()


def test_valid_fixture_is_a_parsable_utf8_unified_diff() -> None:
    text = fixture_text("valid")
    patch = PatchSet(text)

    assert text.endswith("\n")
    assert len(patch) == 1
    assert not patch[0].is_binary_file
    assert len(patch[0]) >= 1


def test_empty_fixture_has_zero_bytes() -> None:
    assert fixture_bytes("empty") == b""


def test_whitespace_fixture_contains_only_whitespace() -> None:
    raw = fixture_bytes("whitespace")
    text = fixture_text("whitespace")

    assert len(raw) > 0
    assert text.strip() == ""


def test_malformed_fixture_is_non_empty_non_diff_text() -> None:
    text = fixture_text("malformed")

    assert text.strip() != ""
    assert len(PatchSet(text)) == 0


def test_binary_fixture_has_git_binary_patch_and_text_hunk() -> None:
    text = fixture_text("binary")
    patch = PatchSet(text)

    assert "GIT binary patch" in text
    assert len(patch) == 2
    binary_files = [item for item in patch if item.is_binary_file]
    text_files = [item for item in patch if not item.is_binary_file]
    assert len(binary_files) == 1
    assert len(text_files) == 1
    assert len(text_files[0]) >= 1


def test_oversized_fixture_exceeds_default_limit_and_is_a_valid_diff() -> None:
    default_limit = Settings.model_fields["max_input_chars"].default
    assert isinstance(default_limit, int)

    text = fixture_text("oversized")
    patch = PatchSet(text)

    assert len(text) > default_limit
    assert len(patch) >= 1
    assert all(not item.is_binary_file for item in patch)


def test_non_utf8_fixture_has_invalid_utf8_bytes() -> None:
    raw = fixture_bytes("non_utf8")

    assert len(raw) > 0
    with pytest.raises(UnicodeDecodeError):
        raw.decode("utf-8")
    assert "\ufffd" in raw.decode("utf-8", errors="replace")


def test_fake_secret_fixture_is_a_valid_diff_with_synthetic_assignments() -> None:
    text = fixture_text("fake_secret")
    patch = PatchSet(text)

    assert len(patch) == 1
    assert not patch[0].is_binary_file
    added_lines = [line.value for hunk in patch[0] for line in hunk if line.is_added]
    assert any("API_KEY=" in line for line in added_lines)
    assert any("PASSWORD=" in line for line in added_lines)
    assert all("fake" in line.lower() for line in added_lines if "=" in line)
