"""CLI-level matrix of HTTP failures and edge answers."""

import socket
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import NoReturn

import httpx2
import openai
import pytest

from diff_analyzer.cli import main
from diff_analyzer.config import Settings
from diff_analyzer.errors import LLMAuthenticationError, LLMResponseError, LLMUnreachableError
from diff_analyzer.llm_client import OnRetry, OpenAIClient
from diff_fixtures import fixture_path

SENTINEL = "sk-SENTINEL-matrix-9f3a"
MODEL = "modelo:teste"
SAFE_ENDPOINT = "http://llm.test:8000"
LEAKY_ENDPOINT = f"http://user:{SENTINEL}@llm.test:8000/v1?token={SENTINEL}"
TRUNCATION_WARNING = "Aviso: a resposta foi cortada pelo limite de tokens.\n"

Handler = Callable[[httpx2.Request], httpx2.Response]


@pytest.fixture(autouse=True)
def no_network(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    attempts: list[str] = []

    def blocker(name: str) -> Callable[..., NoReturn]:
        def entry(*args: object, **kwargs: object) -> NoReturn:
            attempts.append(name)
            raise AssertionError("network access attempted")

        return entry

    for name in ("socket", "create_connection", "getaddrinfo"):
        monkeypatch.setattr(socket, name, blocker(name))
    yield
    assert not attempts


@pytest.fixture(autouse=True)
def cwd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    # Settings read `.env` from the current directory.
    monkeypatch.chdir(tmp_path)
    return tmp_path


def write_env(directory: Path, *, auth: str, base_url: str, api_key: str | None = None) -> None:
    lines = [f"LLM_MODEL={MODEL}", f"LLM_AUTH={auth}", f"LLM_BASE_URL={base_url}"]
    if api_key is not None:
        lines.append(f"LLM_API_KEY={api_key}")
    (directory / ".env").write_text("\n".join(lines) + "\n", encoding="utf-8")


def run_cli(handler: Handler) -> int:
    def factory(settings: Settings, *, on_retry: OnRetry | None = None) -> OpenAIClient:
        return OpenAIClient(
            settings,
            http_client=openai.DefaultHttpxClient(transport=httpx2.MockTransport(handler)),
            sleep=lambda _: None,
            on_retry=on_retry,
        )

    return main([str(fixture_path("valid"))], client_factory=factory)


def leaky_failure(requests: list[httpx2.Request], status: int) -> Handler:
    def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        return httpx2.Response(
            status,
            json={"error": {"message": f"falha {SENTINEL}"}},
            headers={"x-echo": SENTINEL},
        )

    return handler


def leaky_answer(
    requests: list[httpx2.Request], content: str | None, finish_reason: str
) -> Handler:
    def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        return httpx2.Response(
            200,
            json={
                "id": SENTINEL,
                "object": "chat.completion",
                "created": 0,
                "model": MODEL,
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": content},
                        "finish_reason": finish_reason,
                    }
                ],
            },
            headers={"Content-Type": "application/json", "x-echo": SENTINEL},
        )

    return handler


def test_http_401_exits_5_with_the_rejected_credential_message(
    cwd: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_env(cwd, auth="required", base_url=LEAKY_ENDPOINT, api_key=SENTINEL)
    requests: list[httpx2.Request] = []

    code = run_cli(leaky_failure(requests, 401))

    out, err = capsys.readouterr()
    assert code == LLMAuthenticationError.exit_code
    assert out == ""
    assert len(requests) == 1
    assert err.startswith("Erro: ")
    assert err.count("\n") == 1
    assert "recusou a credencial" in err
    assert "HTTP 401" in err
    assert "LLM_API_KEY" in err
    assert SAFE_ENDPOINT in err
    assert SENTINEL not in out + err


def test_http_403_exits_5_with_the_rejected_credential_message(
    cwd: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_env(cwd, auth="required", base_url=LEAKY_ENDPOINT, api_key=SENTINEL)
    requests: list[httpx2.Request] = []

    code = run_cli(leaky_failure(requests, 403))

    out, err = capsys.readouterr()
    assert code == LLMAuthenticationError.exit_code
    assert out == ""
    assert len(requests) == 1
    assert err.startswith("Erro: ")
    assert err.count("\n") == 1
    assert "recusou a credencial" in err
    assert "HTTP 403" in err
    assert "LLM_API_KEY" in err
    assert SAFE_ENDPOINT in err
    assert SENTINEL not in out + err


def test_http_404_exits_7_and_names_the_model_and_settings_to_check(
    cwd: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_env(cwd, auth="required", base_url=LEAKY_ENDPOINT, api_key=SENTINEL)
    requests: list[httpx2.Request] = []

    code = run_cli(leaky_failure(requests, 404))

    out, err = capsys.readouterr()
    assert code == LLMResponseError.exit_code
    assert out == ""
    assert len(requests) == 1
    assert err.startswith("Erro: ")
    assert err.count("\n") == 1
    assert "HTTP 404" in err
    assert MODEL in err
    assert "LLM_MODEL" in err
    assert "LLM_BASE_URL" in err
    assert SAFE_ENDPOINT in err
    assert SENTINEL not in out + err


def test_http_429_is_retried_twice_then_exits_7_as_unavailable(
    cwd: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_env(cwd, auth="required", base_url=LEAKY_ENDPOINT, api_key=SENTINEL)
    requests: list[httpx2.Request] = []

    code = run_cli(leaky_failure(requests, 429))

    out, err = capsys.readouterr()
    assert code == LLMResponseError.exit_code
    assert out == ""
    assert len(requests) == 3
    lines = err.splitlines()
    assert len(lines) == 3
    assert lines[0] == "Aviso: tentativa 1 de 3 falhou (HTTP 429); nova tentativa em 1 s."
    assert lines[1] == "Aviso: tentativa 2 de 3 falhou (HTTP 429); nova tentativa em 2 s."
    assert lines[2].startswith("Erro: ")
    assert "HTTP 429" in lines[2]
    assert MODEL in lines[2]
    assert "Tente novamente" in lines[2]
    assert SAFE_ENDPOINT in lines[2]
    assert SENTINEL not in out + err


@pytest.mark.parametrize("status", [500, 502, 503])
def test_http_5xx_is_retried_twice_then_exits_7_as_unavailable(
    status: int, cwd: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_env(cwd, auth="required", base_url=LEAKY_ENDPOINT, api_key=SENTINEL)
    requests: list[httpx2.Request] = []

    code = run_cli(leaky_failure(requests, status))

    out, err = capsys.readouterr()
    assert code == LLMResponseError.exit_code
    assert out == ""
    assert len(requests) == 3
    lines = err.splitlines()
    assert len(lines) == 3
    assert lines[0] == f"Aviso: tentativa 1 de 3 falhou (HTTP {status}); nova tentativa em 1 s."
    assert lines[1] == f"Aviso: tentativa 2 de 3 falhou (HTTP {status}); nova tentativa em 2 s."
    assert lines[2].startswith("Erro: ")
    assert f"HTTP {status}" in lines[2]
    assert MODEL in lines[2]
    assert "Tente novamente" in lines[2]
    assert SAFE_ENDPOINT in lines[2]
    assert SENTINEL not in out + err


def test_connect_timeout_is_retried_twice_then_exits_6_with_the_timeout_message(
    cwd: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_env(cwd, auth="required", base_url=LEAKY_ENDPOINT, api_key=SENTINEL)
    requests: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        raise httpx2.ConnectTimeout(f"timed out {SENTINEL}", request=request)

    code = run_cli(handler)

    out, err = capsys.readouterr()
    assert code == LLMUnreachableError.exit_code
    assert out == ""
    assert len(requests) == 3
    lines = err.splitlines()
    assert len(lines) == 3
    assert lines[0] == "Aviso: tentativa 1 de 3 falhou (APITimeoutError); nova tentativa em 1 s."
    assert lines[1] == "Aviso: tentativa 2 de 3 falhou (APITimeoutError); nova tentativa em 2 s."
    assert lines[2].startswith("Erro: ")
    assert "APITimeoutError" in lines[2]
    assert "LLM_TIMEOUT_READ" in lines[2]
    assert "LLM_TIMEOUT_CONNECT" in lines[2]
    assert SAFE_ENDPOINT in lines[2]
    assert SENTINEL not in out + err


def test_read_timeout_is_requested_once_then_exits_6_with_the_timeout_message(
    cwd: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_env(cwd, auth="required", base_url=LEAKY_ENDPOINT, api_key=SENTINEL)
    requests: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        raise httpx2.ReadTimeout(f"timed out {SENTINEL}", request=request)

    code = run_cli(handler)

    out, err = capsys.readouterr()
    assert code == LLMUnreachableError.exit_code
    assert out == ""
    assert len(requests) == 1
    lines = err.splitlines()
    assert len(lines) == 1
    assert lines[0].startswith("Erro: ")
    assert "APITimeoutError" in lines[0]
    assert "LLM_TIMEOUT_READ" in lines[0]
    assert "LLM_TIMEOUT_CONNECT" in lines[0]
    assert SAFE_ENDPOINT in lines[0]
    assert SENTINEL not in out + err


def test_connection_refused_is_retried_twice_then_exits_6(
    cwd: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_env(cwd, auth="required", base_url=LEAKY_ENDPOINT, api_key=SENTINEL)
    requests: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        raise httpx2.ConnectError(f"connection refused {SENTINEL}", request=request)

    code = run_cli(handler)

    out, err = capsys.readouterr()
    assert code == LLMUnreachableError.exit_code
    assert out == ""
    assert len(requests) == 3
    lines = err.splitlines()
    assert len(lines) == 3
    assert lines[0] == "Aviso: tentativa 1 de 3 falhou (APIConnectionError); nova tentativa em 1 s."
    assert lines[1] == "Aviso: tentativa 2 de 3 falhou (APIConnectionError); nova tentativa em 2 s."
    assert lines[2].startswith("Erro: ")
    assert "APIConnectionError" in lines[2]
    assert "Verifique se o servidor está rodando" in lines[2]
    assert SAFE_ENDPOINT in lines[2]
    assert SENTINEL not in out + err


def test_empty_response_exits_7_naming_the_model(
    cwd: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_env(cwd, auth="required", base_url=LEAKY_ENDPOINT, api_key=SENTINEL)
    requests: list[httpx2.Request] = []

    code = run_cli(leaky_answer(requests, "", "stop"))

    out, err = capsys.readouterr()
    assert code == LLMResponseError.exit_code
    assert out == ""
    assert len(requests) == 1
    assert err.startswith("Erro: ")
    assert err.count("\n") == 1
    assert "resposta vazia" in err
    assert MODEL in err
    assert SENTINEL not in out + err


def test_answer_at_the_output_limit_without_content_names_the_setting_to_raise(
    cwd: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_env(cwd, auth="required", base_url=LEAKY_ENDPOINT, api_key=SENTINEL)
    requests: list[httpx2.Request] = []

    code = run_cli(leaky_answer(requests, None, "length"))

    out, err = capsys.readouterr()
    assert code == LLMResponseError.exit_code
    assert out == ""
    assert len(requests) == 1
    assert err == (
        f"Erro: O modelo {MODEL} atingiu o limite de tokens antes de produzir uma resposta. "
        "Aumente LLM_MAX_OUTPUT_TOKENS no .env.\n"
    )
    assert SAFE_ENDPOINT not in err
    assert SENTINEL not in out + err


def test_finish_reason_length_prints_the_answer_and_warns_on_stderr(
    cwd: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_env(cwd, auth="required", base_url=LEAKY_ENDPOINT, api_key=SENTINEL)
    requests: list[httpx2.Request] = []

    code = run_cli(leaky_answer(requests, "Análise cortada.", "length"))

    out, err = capsys.readouterr()
    assert code == 0
    assert out == "Análise cortada.\n"
    assert err == TRUNCATION_WARNING
    assert len(requests) == 1
    assert SENTINEL not in out + err
