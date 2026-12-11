"""Live end-to-end: the installed command against the endpoint in the repo-root `.env`."""

import os
import secrets
from collections.abc import Iterator, Mapping
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from diff_analyzer.config import Settings, safe_url
from diff_analyzer.errors import (
    ConfigurationError,
    LLMAuthenticationError,
    LLMResponseError,
    LLMUnreachableError,
)
from diff_fixtures import fixture_path
from e2e_harness import CliRunner, RunResult

VALID_DIFF = fixture_path("valid")
TRUNCATION_WARNING = "Aviso: a resposta foi cortada pelo limite de tokens.\n"
TLS_WARNING = "Aviso: a verificação do certificado TLS está desligada (LLM_TLS_VERIFY=false).\n"
RETRY_WARNING_PREFIX = "Aviso: tentativa "
BACKOFF_SECONDS = 3.0
MARGIN_SECONDS = 60.0

MODEL_NOT_FOUND = (
    "Erro: O endpoint em {endpoint} não encontrou o modelo {model} (HTTP 404). "
    "Confira LLM_MODEL na lista de modelos do endpoint e o caminho em LLM_BASE_URL.\n"
)
REJECTED_KEY = (
    "Erro: O LLM em {endpoint} recusou a credencial (HTTP {status}). Confira LLM_API_KEY no .env.\n"
)


@pytest.fixture(scope="module")
def shell_env() -> Mapping[str, str]:
    """The user's shell, minus the keys the command reads from `.env` alone."""
    return {
        key: value
        for key, value in os.environ.items()
        if not key.upper().startswith(("LLM_", "OPENAI_"))
    }


@pytest.fixture(scope="module")
def run_timeout(settings: Settings) -> float:
    """The time one run may take: three attempts, the backoff and the model's own latency."""
    return 3 * (settings.timeout_connect + settings.timeout_read) + BACKOFF_SECONDS + MARGIN_SECONDS


@pytest.fixture
def cli(
    tmp_path: Path,
    env_file: Path,
    shell_env: Mapping[str, str],
    run_timeout: float,
) -> Iterator[CliRunner]:
    """The installed command, bound to a fresh directory and the endpoint of `.env`."""
    runner = CliRunner(tmp_path, env_file=env_file, env=shell_env, run_timeout=run_timeout)
    try:
        yield runner
    finally:
        # pytest keeps old tmp dirs; do not leave copies of the real credential behind.
        (tmp_path / ".env").unlink(missing_ok=True)


@pytest.fixture(scope="module")
def answer(
    tmp_path_factory: pytest.TempPathFactory,
    env_file: Path,
    settings: Settings,
    shell_env: Mapping[str, str],
    run_timeout: float,
) -> RunResult:
    """One real run of the command; the whole module skips when the endpoint never answers."""
    runner = CliRunner(
        tmp_path_factory.mktemp("live-probe"),
        env_file=env_file,
        env=shell_env,
        run_timeout=run_timeout,
    )
    try:
        runner.copy_env()
        result = runner.run(str(VALID_DIFF))
    finally:
        (runner.directory / ".env").unlink(missing_ok=True)
    assert_no_secrets(result, *configured_secrets(settings))
    # Exit 4 here is a credential the .env lacks; exit 6 is an endpoint that never answered.
    if result.code in (ConfigurationError.exit_code, LLMUnreachableError.exit_code):
        pytest.skip(result.stderr.strip().splitlines()[-1])
    return result


def configured_secrets(settings: Settings) -> tuple[str, ...]:
    return settings.api_key.get_secret_value(), urlsplit(settings.base_url).password or ""


def assert_no_secrets(result: RunResult, *planted: str) -> None:
    for secret in planted:
        # A plain assert would print the secret in the failure report.
        if secret.strip() and secret in result.output:
            pytest.fail("a configured secret appeared in the command output")


def main_stderr(result: RunResult) -> str:
    # The TLS warning depends on the .env and retry warnings on the endpoint's load.
    lines = result.stderr.splitlines(keepends=True)
    return "".join(
        line for line in lines if line != TLS_WARNING and not line.startswith(RETRY_WARNING_PREFIX)
    )


@pytest.mark.live
def test_diff_file_gets_a_real_answer(answer: RunResult) -> None:
    assert answer.code == 0
    assert answer.stdout.strip()
    assert answer.stdout.endswith("\n")
    assert main_stderr(answer) in ("", TRUNCATION_WARNING)
    # Printed for the RELATORIO: run with -s to see it.
    print(answer.stdout)


@pytest.mark.live
def test_unknown_model_exits_7(cli: CliRunner, settings: Settings, answer: RunResult) -> None:
    # A working endpoint means a 404 below comes from the model name alone.
    assert answer.code == 0, "the run with the unmodified .env failed"
    model = f"diff-analyzer-modelo-inexistente-{secrets.token_hex(8)}"
    cli.copy_env(LLM_MODEL=model)

    result = cli.run(str(VALID_DIFF))

    assert_no_secrets(result, *configured_secrets(settings))
    if result.code == 0:
        pytest.skip("o endpoint aceita qualquer nome de modelo e respondeu ao modelo inexistente")
    assert result.code == LLMResponseError.exit_code
    assert result.stdout == ""
    assert main_stderr(result) == MODEL_NOT_FOUND.format(
        endpoint=safe_url(settings.base_url), model=model
    )


@pytest.mark.live
def test_wrong_key_exits_5(cli: CliRunner, settings: Settings, answer: RunResult) -> None:
    if settings.auth == "none":
        pytest.skip("o endpoint configurado não exige credencial")
    # A working endpoint means a 401 or 403 below comes from the wrong key alone.
    assert answer.code == 0, "the run with the unmodified .env failed"
    wrong_key = f"sk-diff-analyzer-wrong-{secrets.token_hex(8)}"
    cli.copy_env(LLM_API_KEY=wrong_key)

    result = cli.run(str(VALID_DIFF))

    assert_no_secrets(result, *configured_secrets(settings), wrong_key)
    if result.code == 0:
        pytest.skip("o endpoint aceitou uma credencial errada")
    assert result.code == LLMAuthenticationError.exit_code
    assert result.stdout == ""
    endpoint = safe_url(settings.base_url)
    assert main_stderr(result) in {
        REJECTED_KEY.format(endpoint=endpoint, status=status) for status in (401, 403)
    }
