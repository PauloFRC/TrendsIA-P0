"""Self-tests for the stub LLM server: every scenario the other suites rely on."""

import itertools
import time
from pathlib import Path
from typing import Any

import httpx2
import openai
import pytest
from openai.types.chat import ChatCompletionMessageParam

from diff_analyzer.config import AuthMode, Settings
from diff_analyzer.errors import LLMAuthenticationError, LLMResponseError
from diff_analyzer.llm_client import LLMResponse, OpenAIClient
from stub_server import CHAT_PATH, StubServer, drop, empty_content, error, success

MESSAGES: list[ChatCompletionMessageParam] = [
    {"role": "system", "content": "Analise o diff."},
    {"role": "user", "content": "<diff>\n-a\n+b\n</diff>"},
]
API_KEY = "sk-stub-token"


@pytest.fixture(autouse=True)
def in_tmp_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Settings also read `.env` from the current directory.
    monkeypatch.chdir(tmp_path)


def settings_for(url: str, *, auth: AuthMode = "none") -> Settings:
    return Settings(base_url=url, model="stub-model", auth=auth, api_key=API_KEY)


def timeout(connect: float = 1.0, read: float = 1.0) -> httpx2.Timeout:
    return httpx2.Timeout(connect=connect, read=read, write=1.0, pool=1.0)


def sdk_client(
    url: str, *, connect: float = 1.0, read: float = 1.0, max_retries: int = 0
) -> openai.OpenAI:
    return openai.OpenAI(
        base_url=url, api_key=API_KEY, timeout=timeout(connect, read), max_retries=max_retries
    )


def post_chat(client: openai.OpenAI) -> object:
    return client.chat.completions.create(model="stub-model", messages=MESSAGES)


def test_default_answer_is_a_success(stub_server: StubServer) -> None:
    response = OpenAIClient(settings_for(stub_server.base_url)).complete(MESSAGES)

    assert response == LLMResponse("Analise.", "stop")
    (request,) = stub_server.requests
    assert (request.method, request.path) == ("POST", CHAT_PATH)
    assert request.arrival <= time.monotonic()


def test_finish_reason_length_reaches_the_client(stub_server: StubServer) -> None:
    stub_server.enqueue(success("Analise cortada", finish_reason="length"))

    response = OpenAIClient(settings_for(stub_server.base_url)).complete(MESSAGES)

    assert response == LLMResponse("Analise cortada", "length")


@pytest.mark.parametrize("content_is_null", [True, False])
def test_empty_content_is_an_error(stub_server: StubServer, content_is_null: bool) -> None:
    stub_server.enqueue(empty_content(content_is_null=content_is_null))

    with pytest.raises(LLMResponseError, match="resposta vazia"):
        OpenAIClient(settings_for(stub_server.base_url)).complete(MESSAGES)

    assert len(stub_server.requests) == 1


STATUS_CASES = [400, 401, 403, 404, 408, 409, 429, 500, 503]


@pytest.mark.parametrize("status", STATUS_CASES)
def test_status_and_headers_reach_the_client(stub_server: StubServer, status: int) -> None:
    headers = {"Retry-After": "120", "x-should-retry": "true"}
    stub_server.enqueue(error(status, headers), error(status, headers))
    url = f"{stub_server.base_url}/chat/completions"

    with httpx2.Client(timeout=timeout()) as http:
        response = http.post(url, json={"model": "stub-model", "messages": []})
    assert response.status_code == status
    assert response.headers["retry-after"] == "120"
    assert response.headers["x-should-retry"] == "true"

    with pytest.raises(openai.APIStatusError) as sdk_error:
        post_chat(sdk_client(stub_server.base_url))
    assert sdk_error.value.status_code == status
    assert sdk_error.value.response.headers["retry-after"] == "120"
    assert sdk_error.value.response.headers["x-should-retry"] == "true"

    assert [request.path for request in stub_server.requests] == [CHAT_PATH] * 2


def test_error_body_message_can_be_replaced(stub_server: StubServer) -> None:
    stub_server.enqueue(error(400, message="corpo do stub"))
    url = f"{stub_server.base_url}/chat/completions"

    with httpx2.Client(timeout=timeout()) as http:
        response = http.post(url, json={})

    payload: Any = response.json()
    assert payload["error"]["message"] == "corpo do stub"


DOMAIN_CASES = [
    (400, LLMResponseError),
    (401, LLMAuthenticationError),
    (403, LLMAuthenticationError),
    (404, LLMResponseError),
]


@pytest.mark.parametrize(("status", "domain_error"), DOMAIN_CASES)
def test_status_becomes_a_domain_error(
    stub_server: StubServer, status: int, domain_error: type[Exception]
) -> None:
    stub_server.enqueue(error(status))

    with pytest.raises(domain_error):
        OpenAIClient(settings_for(stub_server.base_url)).complete(MESSAGES)

    assert len(stub_server.requests) == 1


def test_reply_sequence_is_served_in_order(stub_server: StubServer) -> None:
    stub_server.enqueue(error(503), error(503), success("OK"))
    client = sdk_client(stub_server.base_url)

    with pytest.raises(openai.APIStatusError):
        post_chat(client)
    with pytest.raises(openai.APIStatusError):
        post_chat(client)
    completion = client.chat.completions.create(model="stub-model", messages=MESSAGES)

    assert completion.choices[0].message.content == "OK"
    arrivals = [request.arrival for request in stub_server.requests]
    assert len(arrivals) == 3
    assert all(earlier < later for earlier, later in itertools.pairwise(arrivals))


def test_authorization_and_json_body_are_recorded(stub_server: StubServer) -> None:
    settings = settings_for(stub_server.base_url, auth="required")

    OpenAIClient(settings).complete(MESSAGES)

    (request,) = stub_server.requests
    assert request.headers["authorization"] == f"Bearer {API_KEY}"
    payload: Any = request.json_body
    assert isinstance(payload, dict)
    assert payload["model"] == "stub-model"
    assert payload["messages"] == MESSAGES
    assert b"Analise o diff." in request.body


def test_wrong_path_and_method_are_recorded_and_answered_with_404(
    stub_server: StubServer,
) -> None:
    stub_server.enqueue(success("OK"))
    root = stub_server.base_url.removesuffix("/v1")

    with httpx2.Client(timeout=timeout()) as http:
        wrong_path = http.post(f"{root}/v2/chat/completions", json={})
        wrong_method = http.get(f"{stub_server.base_url}/chat/completions")
    assert (wrong_path.status_code, wrong_method.status_code) == (404, 404)
    assert [(request.method, request.path) for request in stub_server.requests] == [
        ("POST", "/v2/chat/completions"),
        ("GET", CHAT_PATH),
    ]
    assert stub_server.requests[1].json_body is None
    assert OpenAIClient(settings_for(stub_server.base_url)).complete(MESSAGES) == LLMResponse(
        "OK", "stop"
    )


def test_read_timeout_fires_when_the_plan_delays(stub_server: StubServer) -> None:
    stub_server.enqueue(success(delay=2.0), success(delay=2.0))
    url = f"{stub_server.base_url}/chat/completions"
    start = time.monotonic()

    with pytest.raises(httpx2.ReadTimeout):
        httpx2.post(url, json={"model": "m", "messages": []}, timeout=timeout(read=0.1))
    with pytest.raises(openai.APITimeoutError):
        post_chat(sdk_client(stub_server.base_url, read=0.1))

    assert 0.15 <= time.monotonic() - start < 2.0
    assert len(stub_server.requests) == 2


def test_dropped_answer_is_a_connection_error(stub_server: StubServer) -> None:
    stub_server.enqueue(drop(), drop())
    url = f"{stub_server.base_url}/chat/completions"

    with pytest.raises(httpx2.RemoteProtocolError):
        httpx2.post(url, json={"model": "m", "messages": []}, timeout=timeout())
    with pytest.raises(openai.APIConnectionError) as sdk_error:
        post_chat(sdk_client(stub_server.base_url))
    assert isinstance(sdk_error.value.__cause__, httpx2.RemoteProtocolError)

    assert len(stub_server.requests) == 2


def test_refused_connection_is_a_connection_error(refused_url: str) -> None:
    with pytest.raises(httpx2.ConnectError):
        httpx2.post(f"{refused_url}/chat/completions", json={}, timeout=timeout(connect=1.0))
    with pytest.raises(openai.APIConnectionError):
        post_chat(sdk_client(refused_url, connect=1.0))


def test_connect_timeout_fires_against_a_full_accept_queue(blackhole_url: str) -> None:
    start = time.monotonic()

    with pytest.raises(httpx2.ConnectTimeout):
        httpx2.post(f"{blackhole_url}/chat/completions", json={}, timeout=timeout(connect=0.2))
    first = time.monotonic() - start
    with pytest.raises(openai.APITimeoutError):
        post_chat(sdk_client(blackhole_url, connect=0.2))
    total = time.monotonic() - start

    assert 0.15 <= first < 2.0
    assert 0.3 <= total < 3.0
