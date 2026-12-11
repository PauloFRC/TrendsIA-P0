"""Fast local end-to-end: configuration and input failures of the installed command."""

import os
import time
from pathlib import Path

import pytest

from diff_analyzer.errors import ConfigurationError, InputError, LLMAuthenticationError
from diff_fixtures import FixtureName, fixture_path
from e2e_harness import (
    API_KEY_SENTINEL,
    BODY_SENTINEL,
    HEADER_SENTINEL,
    CliRunner,
    RunResult,
    SpawnedRun,
)
from stub_server import StubServer, error, success

ANSWER = "Analise."
VALID_DIFF = fixture_path("valid")
ENV_VALUE_SENTINEL = "SENTINEL-env-value-7c1d"
EXAMPLE_FILE_SENTINEL = "SENTINEL-env-example-3a40"
OPENAI_KEY_SENTINEL = "sk-SENTINEL-openai-env-5b2f"
NO_AUTH_HEADER = "Bearer unused"
STUB_DELAY = 5.0
REQUEST_TIMEOUT = 10.0

MISSING_ENV_MESSAGE = (
    "Erro: Arquivo .env não encontrado no diretório atual. "
    "Copie .env.example para .env e preencha as configurações de acesso.\n"
)
MISSING_KEY_MESSAGE = (
    "Erro: Credencial ausente: LLM_AUTH=required exige LLM_API_KEY preenchida no .env. "
    "Se o endpoint não usa credencial, defina LLM_AUTH=none.\n"
)
INVALID_ENV_MESSAGE = (
    "Erro: Configuração inválida no .env: LLM_TIMEOUT_READ "
    "(use um número de segundos maior que 0).\n"
)
EMPTY_DIFF_MESSAGE = "Erro: O diff está vazio; não há nada para analisar.\n"
NOT_A_DIFF_MESSAGE = "Erro: O conteúdo não é um diff unificado. Use um .diff ou repositório git.\n"
REJECTED_KEY_MESSAGE = (
    "Erro: O LLM em {endpoint} recusou a credencial (HTTP 401). Confira LLM_API_KEY no .env.\n"
)
INTERRUPT_MESSAGE = "Interrompido pelo usuário.\n"

INVALID_INPUT_CASES = [
    pytest.param("empty", EMPTY_DIFF_MESSAGE, id="empty"),
    pytest.param("whitespace", EMPTY_DIFF_MESSAGE, id="whitespace"),
    pytest.param("malformed", NOT_A_DIFF_MESSAGE, id="plain-text"),
]


@pytest.fixture
def cli(tmp_path: Path, stub_server: StubServer) -> CliRunner:
    """The installed command, bound to a fresh directory and the stub server."""
    return CliRunner(tmp_path, stub_server)


def assert_failed(result: RunResult, code: int, stderr: str, *sentinels: str) -> None:
    assert result.code == code
    assert result.stdout == ""
    assert result.stderr == stderr
    for sentinel in sentinels:
        assert sentinel not in result.output


def wait_for_request(cli: CliRunner, run: SpawnedRun, timeout: float = REQUEST_TIMEOUT) -> None:
    deadline = time.monotonic() + timeout
    while not cli.stub.requests:
        if run.exited:
            pytest.fail(f"the command exited with {run.process.returncode} before any request")
        if time.monotonic() > deadline:
            pytest.fail(f"the stub received no request within {timeout} s")
        time.sleep(0.01)


def test_missing_env_exits_4_before_any_request(cli: CliRunner) -> None:
    # The message points at .env.example, whose values must not be printed either.
    (cli.directory / ".env.example").write_text(
        f"LLM_API_KEY={EXAMPLE_FILE_SENTINEL}\n", encoding="utf-8"
    )

    result = cli.run(str(VALID_DIFF))

    assert_failed(result, ConfigurationError.exit_code, MISSING_ENV_MESSAGE, EXAMPLE_FILE_SENTINEL)
    assert cli.stub.requests == []


def test_required_auth_with_an_empty_key_exits_4_before_any_request(cli: CliRunner) -> None:
    cli.write_env(api_key="")

    result = cli.run(str(VALID_DIFF))

    assert_failed(result, ConfigurationError.exit_code, MISSING_KEY_MESSAGE)
    assert cli.stub.requests == []


def test_invalid_env_value_exits_4_without_printing_it(cli: CliRunner) -> None:
    cli.write_env(timeout_read=ENV_VALUE_SENTINEL)

    result = cli.run(str(VALID_DIFF))

    assert_failed(result, ConfigurationError.exit_code, INVALID_ENV_MESSAGE, ENV_VALUE_SENTINEL)
    assert cli.stub.requests == []


@pytest.mark.parametrize(("fixture_name", "message"), INVALID_INPUT_CASES)
def test_input_without_a_diff_exits_3_before_any_request(
    cli: CliRunner, fixture_name: FixtureName, message: str
) -> None:
    cli.write_env()

    result = cli.run(str(fixture_path(fixture_name)))

    assert_failed(result, InputError.exit_code, message, API_KEY_SENTINEL)
    assert cli.stub.requests == []


def test_auth_none_sends_the_placeholder_not_the_openai_key(
    tmp_path: Path, stub_server: StubServer
) -> None:
    cli = CliRunner(tmp_path, stub_server, env_extra={"OPENAI_API_KEY": OPENAI_KEY_SENTINEL})
    cli.write_env(auth="none")
    cli.stub.enqueue(success(ANSWER))

    result = cli.run(str(VALID_DIFF))
    (request,) = cli.stub.requests

    assert result.code == 0
    assert result.stdout == f"{ANSWER}\n"
    assert result.stderr == ""
    assert request.headers["authorization"] == NO_AUTH_HEADER
    for sentinel in (OPENAI_KEY_SENTINEL, API_KEY_SENTINEL):
        assert all(sentinel not in value for value in request.headers.values())
        assert sentinel not in result.output


def test_verbose_401_keeps_the_error_payload_out_of_the_output(cli: CliRunner) -> None:
    cli.write_env()
    cli.stub.enqueue(error(401, {"x-echo": HEADER_SENTINEL}, BODY_SENTINEL))

    result = cli.run(str(VALID_DIFF), "--verbose")

    assert result.code == LLMAuthenticationError.exit_code
    assert result.stdout == ""
    assert any(line.startswith("debug: config: ") for line in result.stderr.splitlines())
    assert "Traceback (most recent call last):" in result.stderr
    assert result.stderr.endswith(REJECTED_KEY_MESSAGE.format(endpoint=cli.endpoint))
    assert len(cli.stub.requests) == 1
    for sentinel in (API_KEY_SENTINEL, BODY_SENTINEL, HEADER_SENTINEL):
        assert sentinel not in result.output


@pytest.mark.skipif(os.name != "posix", reason="the scenario delivers a POSIX signal")
def test_sigint_while_the_stub_delays_exits_130(cli: CliRunner) -> None:
    cli.write_env()
    cli.stub.enqueue(success(ANSWER, delay=STUB_DELAY))

    with cli.spawn(str(VALID_DIFF)) as run:
        wait_for_request(cli, run)
        run.interrupt()
        result = run.wait()

    assert_failed(result, 130, INTERRUPT_MESSAGE)
    assert len(cli.stub.requests) == 1
    assert time.monotonic() - cli.stub.requests[0].arrival < STUB_DELAY
