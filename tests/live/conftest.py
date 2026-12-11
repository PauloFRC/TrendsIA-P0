"""Fixtures for the live suite."""

from pathlib import Path

import pytest

from diff_analyzer.config import Settings, load_settings
from diff_analyzer.errors import DiffAnalyzerError

REPO_ROOT = Path(__file__).resolve().parents[2]
ENV_FILE = REPO_ROOT / ".env"


@pytest.fixture(scope="module")
def env_file() -> Path:
    """The repo-root `.env`, which says which endpoint the live suite talks to."""
    if not ENV_FILE.is_file():
        pytest.skip(f"a suíte live lê o endpoint de {ENV_FILE}; copie .env.example e preencha")
    return ENV_FILE


@pytest.fixture(scope="module")
def settings(env_file: Path) -> Settings:
    """The settings of the repo-root `.env`, loaded from the repo root."""
    with pytest.MonkeyPatch.context() as patch:
        patch.chdir(REPO_ROOT)
        try:
            return load_settings()
        except DiffAnalyzerError as exc:
            pytest.skip(f"a suíte live não pôde usar o .env: {exc}")
