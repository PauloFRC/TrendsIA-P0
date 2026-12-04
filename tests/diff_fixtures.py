"""Shared diff fixtures and loader helpers for unit and e2e tests."""

from pathlib import Path
from typing import Final, Literal

FIXTURES_DIR: Final[Path] = Path(__file__).resolve().parent / "fixtures"

FixtureName = Literal[
    "valid",
    "empty",
    "whitespace",
    "malformed",
    "binary",
    "binary_new",
    "binary_deleted",
    "binary_renamed",
    "binary_delta",
    "binary_crlf",
    "format_patch",
    "literal_binary_marker",
    "non_utf8",
    "non_utf8_valid",
    "fake_secret",
]

FIXTURE_NAMES: Final[tuple[FixtureName, ...]] = (
    "valid",
    "empty",
    "whitespace",
    "malformed",
    "binary",
    "binary_new",
    "binary_deleted",
    "binary_renamed",
    "binary_delta",
    "binary_crlf",
    "format_patch",
    "literal_binary_marker",
    "non_utf8",
    "non_utf8_valid",
    "fake_secret",
)


def fixture_path(name: FixtureName) -> Path:
    """Return the path to the named diff fixture file."""
    return FIXTURES_DIR / f"{name}.diff"


def fixture_bytes(name: FixtureName) -> bytes:
    """Read and return the raw bytes of the named diff fixture."""
    return fixture_path(name).read_bytes()


def fixture_text(name: FixtureName, *, errors: str = "strict") -> str:
    """Read and return the UTF-8 decoded text of the named diff fixture."""
    return fixture_bytes(name).decode("utf-8", errors=errors)
