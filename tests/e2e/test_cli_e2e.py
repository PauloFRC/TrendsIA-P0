"""End-to-end scenarios: the installed command against the local stub server."""

import base64
import itertools
from collections.abc import Sequence
from pathlib import Path

import pytest

from diff_analyzer.errors import LLMAuthenticationError, LLMResponseError, LLMUnreachableError
from diff_fixtures import fixture_path, fixture_text
from e2e_harness import (
    API_KEY_SENTINEL,
    BODY_SENTINEL,
    HEADER_SENTINEL,
    URL_USERINFO_SENTINEL,
    CliRunner,
    GitRepo,
    RunResult,
    Sentinels,
    duration_window,
    gap_window,
)
from stub_server import CHAT_PATH, RecordedRequest, StubServer, drop, empty_content, error, success

ANSWER = "Analise."
VALID_DIFF = fixture_path("valid")
TRUNCATION_WARNING = "Aviso: a resposta foi cortada pelo limite de tokens.\n"
BACKOFF_SECONDS = 3.0
SHORT_TIMEOUT = 0.3
STUB_DELAY = 1.0

TIMEOUT_MESSAGE = (
    "O LLM em {endpoint} não respondeu a tempo (APITimeoutError). "
    "Aumente LLM_TIMEOUT_READ ou LLM_TIMEOUT_CONNECT no .env."
)
CONNECTION_MESSAGE = (
    "Não foi possível falar com o LLM em {endpoint} (APIConnectionError). "
    "Verifique se o servidor está rodando."
)

NO_RETRY_CASES: list[tuple[int, int, str]] = [
    (
        400,
        LLMResponseError.exit_code,
        "O LLM retornou erro HTTP 400 para o modelo {model} (BadRequestError).",
    ),
    (
        401,
        LLMAuthenticationError.exit_code,
        "O LLM em {endpoint} recusou a credencial (HTTP 401). Confira LLM_API_KEY no .env.",
    ),
    (
        403,
        LLMAuthenticationError.exit_code,
        "O LLM em {endpoint} recusou a credencial (HTTP 403). Confira LLM_API_KEY no .env.",
    ),
    (
        404,
        LLMResponseError.exit_code,
        "O endpoint em {endpoint} não encontrou o modelo {model} (HTTP 404). "
        "Confira LLM_MODEL na lista de modelos do endpoint e o caminho em LLM_BASE_URL.",
    ),
    (
        408,
        LLMResponseError.exit_code,
        "O LLM retornou erro HTTP 408 para o modelo {model} (APIStatusError).",
    ),
    (
        409,
        LLMResponseError.exit_code,
        "O LLM retornou erro HTTP 409 para o modelo {model} (ConflictError).",
    ),
]
NO_RETRY_EXIT_CODES = {status: exit_code for status, exit_code, _ in NO_RETRY_CASES}
NO_RETRY_MESSAGES = {status: message for status, _, message in NO_RETRY_CASES}


@pytest.fixture
def cli(tmp_path: Path, stub_server: StubServer) -> CliRunner:
    """The installed command, bound to a fresh directory and the stub server."""
    return CliRunner(tmp_path, stub_server)


@pytest.fixture
def git_repo(cli: CliRunner) -> GitRepo:
    """A repository with three commits, one staged change and one unstaged change."""
    return cli.make_repo()


@pytest.fixture
def sentinels() -> Sentinels:
    """The secrets planted in the API key, the URL userinfo, the error body and a header."""
    return Sentinels(
        api_key=API_KEY_SENTINEL,
        url_userinfo=URL_USERINFO_SENTINEL,
        body=BODY_SENTINEL,
        header=HEADER_SENTINEL,
    )


def expected_error(template: str, cli: CliRunner) -> str:
    return f"Erro: {template.format(endpoint=cli.endpoint, model=cli.model)}\n"


def unavailable_error(cli: CliRunner, status: int) -> str:
    return (
        f"Erro: O LLM em {cli.endpoint} está indisponível ou sobrecarregado para o modelo "
        f"{cli.model} (HTTP {status}). Tente novamente mais tarde.\n"
    )


def retry_warnings(reason: str) -> str:
    return (
        f"Aviso: tentativa 1 de 3 falhou ({reason}); nova tentativa em 1 s.\n"
        f"Aviso: tentativa 2 de 3 falhou ({reason}); nova tentativa em 2 s.\n"
    )


def request_text(request: RecordedRequest) -> str:
    payload = request.json_body
    assert isinstance(payload, dict)
    messages = payload["messages"]
    assert isinstance(messages, list)
    return "".join(str(message["content"]) for message in messages)


def assert_duration(duration: float, expected: float) -> None:
    low, high = duration_window(expected)
    assert low <= duration <= high, f"duration {duration:.3f}s outside {low:.2f}-{high:.2f}s"


def assert_gaps(requests: Sequence[RecordedRequest], expected: Sequence[float]) -> None:
    arrivals = [request.arrival for request in requests]
    gaps = [later - earlier for earlier, later in itertools.pairwise(arrivals)]
    assert len(gaps) == len(expected)
    for gap, wanted in zip(gaps, expected, strict=True):
        low, high = gap_window(wanted)
        assert low <= gap <= high, f"gap {gap:.3f}s outside {low:.2f}-{high:.2f}s"


def assert_carries(
    cli: CliRunner, sentinels: Sentinels, repo: GitRepo, lines: Sequence[str]
) -> None:
    (request,) = cli.stub.requests
    assert request.headers["authorization"] == f"Bearer {sentinels.api_key}"
    text = request_text(request)
    for line in lines:
        assert f"+{line}" in text
    for line in sorted(set(repo.all_lines) - set(lines)):
        assert f"+{line}" not in text
        assert f"-{line}" not in text


def assert_success(result: RunResult, sentinels: Sentinels, *, stderr: str = "") -> None:
    assert result.code == 0
    assert result.stdout == f"{ANSWER}\n"
    assert result.stderr == stderr
    sentinels.leak_check(result.output)


def test_diff_file_is_analysed(cli: CliRunner, sentinels: Sentinels) -> None:
    cli.write_env()
    cli.stub.enqueue(success(ANSWER))

    result = cli.run(str(VALID_DIFF))
    (request,) = cli.stub.requests

    assert_success(result, sentinels)
    assert fixture_text("valid") in request_text(request)
    assert request.headers["authorization"] == f"Bearer {sentinels.api_key}"


def test_repository_working_tree_carries_staged_and_unstaged_changes(
    cli: CliRunner, git_repo: GitRepo, sentinels: Sentinels
) -> None:
    cli.write_env()
    cli.stub.enqueue(success(ANSWER))

    result = cli.run(str(git_repo.path))

    assert_success(result, sentinels)
    assert_carries(cli, sentinels, git_repo, git_repo.working_tree)


def test_repository_staged_carries_only_the_staged_change(
    cli: CliRunner, git_repo: GitRepo, sentinels: Sentinels
) -> None:
    cli.write_env()
    cli.stub.enqueue(success(ANSWER))

    result = cli.run(str(git_repo.path), "--staged")

    assert_success(result, sentinels)
    assert_carries(cli, sentinels, git_repo, git_repo.staged)


def test_repository_commit_carries_the_last_commit(
    cli: CliRunner, git_repo: GitRepo, sentinels: Sentinels
) -> None:
    cli.write_env()
    cli.stub.enqueue(success(ANSWER))

    result = cli.run(str(git_repo.path), "--commit", "HEAD")

    assert_success(result, sentinels)
    assert_carries(cli, sentinels, git_repo, git_repo.commit)


def test_repository_range_carries_both_commits(
    cli: CliRunner, git_repo: GitRepo, sentinels: Sentinels
) -> None:
    cli.write_env()
    cli.stub.enqueue(success(ANSWER))

    result = cli.run(str(git_repo.path), "--range", "HEAD~2..HEAD")

    assert_success(result, sentinels)
    assert_carries(cli, sentinels, git_repo, git_repo.range)


def test_truncated_answer_prints_the_answer_and_warns(cli: CliRunner, sentinels: Sentinels) -> None:
    cli.write_env()
    cli.stub.enqueue(success(ANSWER, finish_reason="length"))

    result = cli.run(str(VALID_DIFF))

    assert_success(result, sentinels, stderr=TRUNCATION_WARNING)
    assert len(cli.stub.requests) == 1


def test_empty_answer_exits_7(cli: CliRunner, sentinels: Sentinels) -> None:
    cli.write_env()
    cli.stub.enqueue(empty_content())

    result = cli.run(str(VALID_DIFF))

    assert result.code == LLMResponseError.exit_code
    assert result.stdout == ""
    assert result.stderr == f"Erro: O LLM retornou uma resposta vazia para o modelo {cli.model}.\n"
    assert len(cli.stub.requests) == 1
    sentinels.leak_check(result.output)


def test_answer_at_the_output_limit_without_content_exits_7(
    cli: CliRunner, sentinels: Sentinels
) -> None:
    cli.write_env()
    cli.stub.enqueue(success(None, finish_reason="length"))

    result = cli.run(str(VALID_DIFF))

    assert result.code == LLMResponseError.exit_code
    assert result.stdout == ""
    assert result.stderr == (
        f"Erro: O modelo {cli.model} atingiu o limite de tokens antes de produzir uma resposta. "
        "Aumente LLM_MAX_OUTPUT_TOKENS no .env.\n"
    )
    assert len(cli.stub.requests) == 1
    sentinels.leak_check(result.output)


@pytest.mark.parametrize(
    ("status", "exit_code", "message"),
    NO_RETRY_CASES,
    ids=[str(status) for status, _, _ in NO_RETRY_CASES],
)
def test_http_error_outside_the_retry_set_is_requested_once(
    cli: CliRunner, sentinels: Sentinels, status: int, exit_code: int, message: str
) -> None:
    cli.write_env()
    cli.stub.enqueue(error(status, {"x-echo": sentinels.header}, sentinels.body))

    result = cli.run(str(VALID_DIFF))

    assert result.code == exit_code
    assert result.stdout == ""
    assert result.stderr == expected_error(message, cli)
    assert len(cli.stub.requests) == 1
    sentinels.leak_check(result.output)


@pytest.mark.parametrize("status", [400, 408, 409])
def test_should_retry_header_outside_the_retry_set_is_ignored(
    cli: CliRunner, sentinels: Sentinels, status: int
) -> None:
    headers = {"x-should-retry": "true", "x-echo": sentinels.header}
    cli.write_env()
    cli.stub.enqueue(error(status, headers, sentinels.body))

    result = cli.run(str(VALID_DIFF))

    assert result.code == NO_RETRY_EXIT_CODES[status]
    assert result.stdout == ""
    assert result.stderr == expected_error(NO_RETRY_MESSAGES[status], cli)
    assert len(cli.stub.requests) == 1
    sentinels.leak_check(result.output)


def test_credentials_in_the_url_are_used_but_never_printed(
    cli: CliRunner, sentinels: Sentinels
) -> None:
    # httpx turns the userinfo into a Basic header, so the path still matches the stub.
    userinfo = f"user:{sentinels.url_userinfo}"
    url = cli.stub.base_url.replace("://", f"://{userinfo}@", 1)
    cli.write_env(base_url=url)
    cli.stub.enqueue(error(401, {"x-echo": sentinels.header}, sentinels.body))

    result = cli.run(str(VALID_DIFF))
    (request,) = cli.stub.requests

    assert result.code == LLMAuthenticationError.exit_code
    assert result.stdout == ""
    assert result.stderr == expected_error(NO_RETRY_MESSAGES[401], cli)
    assert request.path == CHAT_PATH
    assert request.headers["authorization"].startswith("Basic ")
    sentinels.leak_check(result.output)
    assert base64.b64encode(userinfo.encode()).decode() not in result.output


def test_429_is_retried_after_one_and_two_seconds(cli: CliRunner, sentinels: Sentinels) -> None:
    plan = error(429, {"Retry-After": "60", "x-echo": sentinels.header}, sentinels.body)
    cli.write_env()
    cli.stub.enqueue(plan, plan, plan)

    result = cli.run(str(VALID_DIFF))

    assert result.code == LLMResponseError.exit_code
    assert result.stdout == ""
    assert result.stderr == retry_warnings("HTTP 429") + unavailable_error(cli, 429)
    assert len(cli.stub.requests) == 3
    assert_gaps(cli.stub.requests, (1.0, 2.0))
    assert_duration(result.duration, BACKOFF_SECONDS)
    sentinels.leak_check(result.output)


def test_503_is_retried_after_one_and_two_seconds(cli: CliRunner, sentinels: Sentinels) -> None:
    plan = error(503, {"x-echo": sentinels.header}, sentinels.body)
    cli.write_env()
    cli.stub.enqueue(plan, plan, plan)

    result = cli.run(str(VALID_DIFF))

    assert result.code == LLMResponseError.exit_code
    assert result.stdout == ""
    assert result.stderr == retry_warnings("HTTP 503") + unavailable_error(cli, 503)
    assert len(cli.stub.requests) == 3
    assert_gaps(cli.stub.requests, (1.0, 2.0))
    assert_duration(result.duration, BACKOFF_SECONDS)
    sentinels.leak_check(result.output)


def test_two_failures_then_an_answer_exit_0(cli: CliRunner, sentinels: Sentinels) -> None:
    failure = error(503, {"x-echo": sentinels.header}, sentinels.body)
    cli.write_env()
    cli.stub.enqueue(failure, failure, success(ANSWER))

    result = cli.run(str(VALID_DIFF))

    assert_success(result, sentinels, stderr=retry_warnings("HTTP 503"))
    assert len(cli.stub.requests) == 3
    assert_gaps(cli.stub.requests, (1.0, 2.0))
    assert_duration(result.duration, BACKOFF_SECONDS)


def test_dropped_answer_exits_6(cli: CliRunner, sentinels: Sentinels) -> None:
    cli.write_env()
    cli.stub.enqueue(drop(), drop(), drop())

    result = cli.run(str(VALID_DIFF))

    assert result.code == LLMUnreachableError.exit_code
    assert result.stdout == ""
    assert result.stderr == retry_warnings("APIConnectionError") + expected_error(
        CONNECTION_MESSAGE, cli
    )
    assert len(cli.stub.requests) == 3
    assert_gaps(cli.stub.requests, (1.0, 2.0))
    assert_duration(result.duration, BACKOFF_SECONDS)
    sentinels.leak_check(result.output)


def test_connection_refused_exits_6(cli: CliRunner, sentinels: Sentinels, refused_url: str) -> None:
    cli.write_env(base_url=refused_url)

    result = cli.run(str(VALID_DIFF))

    assert result.code == LLMUnreachableError.exit_code
    assert result.stdout == ""
    assert result.stderr == retry_warnings("APIConnectionError") + expected_error(
        CONNECTION_MESSAGE, cli
    )
    assert cli.stub.requests == []
    assert_duration(result.duration, BACKOFF_SECONDS)
    sentinels.leak_check(result.output)


def test_read_timeout_uses_llm_timeout_read(cli: CliRunner, sentinels: Sentinels) -> None:
    cli.write_env(timeout_read=SHORT_TIMEOUT)
    cli.stub.enqueue(success(delay=STUB_DELAY))

    result = cli.run(str(VALID_DIFF))

    assert result.code == LLMUnreachableError.exit_code
    assert result.stdout == ""
    assert result.stderr == expected_error(TIMEOUT_MESSAGE, cli)
    assert len(cli.stub.requests) == 1
    assert_duration(result.duration, SHORT_TIMEOUT)
    sentinels.leak_check(result.output)


def test_connect_timeout_uses_llm_timeout_connect(
    cli: CliRunner, sentinels: Sentinels, blackhole_url: str
) -> None:
    cli.write_env(base_url=blackhole_url, timeout_connect=SHORT_TIMEOUT)

    result = cli.run(str(VALID_DIFF))

    assert result.code == LLMUnreachableError.exit_code
    assert result.stdout == ""
    assert result.stderr == retry_warnings("APITimeoutError") + expected_error(TIMEOUT_MESSAGE, cli)
    assert cli.stub.requests == []
    assert_duration(result.duration, 3 * SHORT_TIMEOUT + BACKOFF_SECONDS)
    sentinels.leak_check(result.output)
