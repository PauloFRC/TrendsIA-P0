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
    "oversized",
    "non_utf8",
    "fake_secret",
]

FIXTURE_NAMES: Final[tuple[FixtureName, ...]] = (
    "valid",
    "empty",
    "whitespace",
    "malformed",
    "binary",
    "oversized",
    "non_utf8",
    "fake_secret",
)


def fixture_path(name: FixtureName) -> Path:
    """Return the path to the named diff fixture file."""
    return FIXTURES_DIR / f"{name}.diff"


def fixture_bytes(name: FixtureName) -> bytes:
    """Read and return the raw bytes of the named diff fixture."""
    return fixture_path(name).read_bytes()


def fixture_text(name: FixtureName) -> str:
    """Read and return the UTF-8 decoded text of the named diff fixture."""
    return fixture_path(name).read_text(encoding="utf-8")
