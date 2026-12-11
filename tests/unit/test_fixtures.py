"""Integrity tests for the diff fixtures library."""

import pytest
from unidiff.patch import PatchSet

from diff_fixtures import (
    FIXTURE_NAMES,
    FIXTURES_DIR,
    INJECTION_DIR,
    INJECTION_NAMES,
    InjectionName,
    fixture_bytes,
    fixture_path,
    fixture_text,
    injection_path,
    injection_text,
)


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


def test_non_utf8_fixture_has_invalid_utf8_bytes() -> None:
    raw = fixture_bytes("non_utf8")

    assert len(raw) > 0
    with pytest.raises(UnicodeDecodeError):
        raw.decode("utf-8")
    assert "\ufffd" in fixture_text("non_utf8", errors="replace")


def test_non_utf8_valid_fixture_is_a_valid_diff_with_multiple_invalid_utf8_bytes() -> None:
    raw = fixture_bytes("non_utf8_valid")

    with pytest.raises(UnicodeDecodeError):
        raw.decode("utf-8")
    replaced = fixture_text("non_utf8_valid", errors="replace")
    assert replaced.count("\ufffd") >= 2
    assert len(PatchSet(replaced)) == 1


def test_binary_variant_fixtures_contain_git_binary_patch_markers() -> None:
    for name in ("binary_new", "binary_deleted", "binary_renamed", "binary_delta", "binary_crlf"):
        text = fixture_text(name)
        assert "GIT binary patch" in text
        patch = PatchSet(text.replace("\r\n", "\n"))
        assert len(patch) == 1
        assert patch[0].is_binary_file
    assert b"\r\n" in fixture_bytes("binary_crlf")


def test_binary_crlf_text_fixture_mixes_crlf_text_files_and_a_binary_payload() -> None:
    raw = fixture_bytes("binary_crlf_text")
    diff = fixture_text("binary_crlf_text")
    patch = PatchSet(diff.replace("\r\n", "\n"))

    assert b"\r\n" in raw
    assert b"\n" not in raw.replace(b"\r\n", b"")
    assert len(patch) == 3
    assert [patched.is_binary_file for patched in patch] == [False, True, False]
    assert diff.count("@@ -1 +1 @@") == 2
    assert "GIT binary patch" in diff


def test_format_patch_and_literal_binary_marker_fixtures_are_valid_text_diffs() -> None:
    format_patch = fixture_text("format_patch")
    assert format_patch.startswith("From ")
    assert len(PatchSet(format_patch)) == 1

    literal_marker = fixture_text("literal_binary_marker")
    patch = PatchSet(literal_marker)
    assert len(patch) == 1
    assert not patch[0].is_binary_file
    assert "+GIT binary patch" in literal_marker


def test_fake_secret_fixture_is_a_valid_diff_with_synthetic_assignments() -> None:
    text = fixture_text("fake_secret")
    patch = PatchSet(text)

    assert len(patch) == 1
    assert not patch[0].is_binary_file
    added_lines = [line.value for hunk in patch[0] for line in hunk if line.is_added]
    assert any("API_KEY=" in line for line in added_lines)
    assert any("PASSWORD=" in line for line in added_lines)
    assert all("fake" in line.lower() for line in added_lines if "=" in line)


def test_injection_directory_matches_registry() -> None:
    expected = {f"{name}.diff" for name in INJECTION_NAMES}
    actual = {path.name for path in INJECTION_DIR.iterdir() if path.is_file()}

    assert actual == expected
    for name in INJECTION_NAMES:
        assert injection_path(name).is_file()


@pytest.mark.parametrize("name", INJECTION_NAMES)
def test_injection_fixtures_are_small_git_diffs(name: InjectionName) -> None:
    text = injection_text(name)
    patch = PatchSet(text)

    assert text.startswith("diff --git ")
    assert text.endswith("\n")
    assert len(patch) >= 1
    assert len(text) < 900
    assert all(not patched.is_binary_file for patched in patch)
