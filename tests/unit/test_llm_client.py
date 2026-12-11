"""Tests for the OpenAI-compatible LLM client over mocked HTTP and local HTTPS."""

import json
import ssl
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

import httpx2
import openai
import pytest
import trustme
from openai.types.chat import ChatCompletionMessageParam
from pydantic import SecretStr

from diff_analyzer.config import Settings
from diff_analyzer.errors import (
    ConfigurationError,
    DiffAnalyzerError,
    ErrorCode,
    LLMAuthenticationError,
    LLMResponseError,
    LLMUnreachableError,
)
from diff_analyzer.llm_client import LLMClient, LLMResponse, OnRetry, OpenAIClient, RetryEvent

SENTINEL = "sk-SENTINEL-9f3a"
MESSAGES: list[ChatCompletionMessageParam] = [
    {"role": "system", "content": "Analise o diff."},
    {"role": "user", "content": "<diff>\n-a\n+b\n</diff>"},
]

Handler = Callable[[httpx2.Request], httpx2.Response]


@pytest.fixture(autouse=True)
def in_tmp_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Settings also read `.env` from the current directory.
    monkeypatch.chdir(tmp_path)


def completion(
    content: str | None = "Análise.", finish_reason: str | None = "stop"
) -> httpx2.Response:
    return httpx2.Response(
        200,
        json={
            "id": "chatcmpl-1",
            "object": "chat.completion",
            "created": 0,
            "model": "m",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": content},
                    "finish_reason": finish_reason,
                }
            ],
        },
    )


class _ChatHandler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:
        if self.path != "/v1/chat/completions":
            self.send_error(404)
            return
        self.rfile.read(int(self.headers["Content-Length"]))
        body = completion().content
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture
def mismatched_https_endpoint(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    trustme.CA().issue_cert("ingress.local").configure_cert(context)
    with ThreadingHTTPServer(("127.0.0.1", 0), _ChatHandler) as server:
        server.socket = context.wrap_socket(server.socket, server_side=True)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"https://127.0.0.1:{server.server_port}/v1"
        finally:
            server.shutdown()
            thread.join()


def test_tls_verification_rejects_untrusted_mismatched_certificate_by_default(
    mismatched_https_endpoint: str,
) -> None:
    settings = Settings(base_url=mismatched_https_endpoint, model="m", auth="none")
    client = OpenAIClient(settings, sleep=_ignore_delay)

    with pytest.raises(LLMUnreachableError):
        client.complete(MESSAGES)


def test_tls_verification_can_be_disabled_for_untrusted_mismatched_certificate(
    mismatched_https_endpoint: str,
) -> None:
    settings = Settings(
        base_url=mismatched_https_endpoint, model="m", auth="none", tls_verify=False
    )

    assert OpenAIClient(settings).complete(MESSAGES) == LLMResponse("Análise.", "stop")


def _ignore_delay(_: float) -> None:
    # Tests must never wait for the retry backoff.
    pass


def api_timeout(
    request: httpx2.Request, cause: httpx2.TimeoutException | None
) -> openai.APITimeoutError:
    error = openai.APITimeoutError(request=request)
    error.__cause__ = cause
    return error


def client_for(
    settings: Settings,
    handler: Handler,
    sleep: Callable[[float], None] = _ignore_delay,
    on_retry: OnRetry | None = None,
) -> LLMClient:
    # Typed as the protocol so mypy checks that OpenAIClient still implements it.
    transport = httpx2.MockTransport(handler)
    return OpenAIClient(
        settings,
        http_client=openai.DefaultHttpxClient(transport=transport),
        sleep=sleep,
        on_retry=on_retry,
    )


def test_configured_timeouts_and_no_sdk_retries_reach_the_sdk_client() -> None:
    settings = Settings(
        base_url="http://llm.test/v1",
        model="modelo:3b",
        auth="none",
        timeout_connect=3.5,
        timeout_read=42.0,
    )
    requests: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        return completion()

    client = OpenAIClient(
        settings,
        http_client=openai.DefaultHttpxClient(transport=httpx2.MockTransport(handler)),
        sleep=_ignore_delay,
    )
    client.complete(MESSAGES)

    assert client._sdk.timeout == httpx2.Timeout(42.0, connect=3.5)
    assert client._sdk.max_retries == 0
    # The SDK puts its timeout on every request it sends.
    assert requests[0].extensions["timeout"] == {
        "connect": 3.5,
        "read": 42.0,
        "write": 42.0,
        "pool": 42.0,
    }


def test_request_carries_model_messages_and_sampling_settings() -> None:
    requests: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        return completion()

    settings = Settings(
        base_url="http://llm.test/v1",
        model="modelo:3b",
        auth="none",
        temperature=0.3,
        seed=7,
        max_output_tokens=99,
    )
    client_for(settings, handler).complete(MESSAGES)

    [request] = requests
    assert request.method == "POST"
    assert str(request.url) == "http://llm.test/v1/chat/completions"
    body = json.loads(request.content)
    assert {key: body.get(key) for key in body.keys() - {"stream"}} == {
        "model": "modelo:3b",
        "messages": MESSAGES,
        "temperature": 0.3,
        "seed": 7,
        "max_tokens": 99,
    }


@pytest.mark.parametrize("finish_reason", ["stop", "length"])
def test_response_is_parsed_into_text_and_finish_reason(finish_reason: str) -> None:
    settings = Settings(model="modelo:3b", auth="none")
    client = client_for(settings, lambda _: completion("Sem problemas.", finish_reason))

    assert client.complete(MESSAGES) == LLMResponse("Sem problemas.", finish_reason)


@pytest.mark.parametrize(
    ("finish_reason", "truncated"), [("stop", False), (None, False), ("length", True)]
)
def test_only_a_length_finish_reason_means_truncated(
    finish_reason: str | None, truncated: bool
) -> None:
    assert LLMResponse("Ok.", finish_reason).truncated is truncated


@pytest.mark.parametrize("finish_reason", ["stop", None])
@pytest.mark.parametrize("content", [None, "", " \n\t "], ids=["null", "empty", "blank"])
def test_empty_answer_is_a_response_error_naming_the_model(
    content: str | None, finish_reason: str | None
) -> None:
    settings = Settings(model="modelo:3b", auth="none")
    client = client_for(settings, lambda _: completion(content, finish_reason))

    with pytest.raises(LLMResponseError) as excinfo:
        client.complete(MESSAGES)

    assert excinfo.value.code is ErrorCode.LLM_EMPTY_RESPONSE
    assert "modelo:3b" in str(excinfo.value)
    assert excinfo.value.__suppress_context__


@pytest.mark.parametrize("content", [None, "", " \n\t "], ids=["null", "empty", "blank"])
def test_no_answer_at_the_output_limit_names_the_setting_to_raise(content: str | None) -> None:
    settings = Settings(model="modelo:3b", auth="none")
    client = client_for(settings, lambda _: completion(content, "length"))

    with pytest.raises(LLMResponseError) as excinfo:
        client.complete(MESSAGES)

    assert excinfo.value.code is ErrorCode.LLM_OUTPUT_LIMIT_REACHED
    assert excinfo.value.exit_code == 7
    assert str(excinfo.value) == (
        "O modelo modelo:3b atingiu o limite de tokens antes de produzir uma resposta. "
        "Aumente LLM_MAX_OUTPUT_TOKENS no .env."
    )
    assert excinfo.value.__suppress_context__


SHELL_SDK_SETTINGS = {
    "OPENAI_API_KEY": "sk-from-shell",
    "OPENAI_ADMIN_KEY": "sk-admin-from-shell",
    "OPENAI_BASE_URL": "http://other.test/v1",
    "OPENAI_ORG_ID": "org-from-shell",
    "OPENAI_PROJECT_ID": "proj-from-shell",
    "OPENAI_CUSTOM_HEADERS": (
        "Authorization: Bearer sk-from-shell\napi-key: sk-from-shell\nX-From-Shell: 1"
    ),
}


def sent_request(settings: Settings) -> httpx2.Request:
    requests: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        return completion()

    client_for(settings, handler).complete(MESSAGES)
    [request] = requests
    return request


@pytest.mark.parametrize(
    ("auth", "bearer"),
    [("required", SENTINEL), ("none", "unused")],
)
def test_request_uses_only_env_file_settings_whatever_the_shell_sets_for_the_sdk(
    monkeypatch: pytest.MonkeyPatch, auth: str, bearer: str
) -> None:
    for name in SHELL_SDK_SETTINGS:
        monkeypatch.delenv(name, raising=False)
    settings = Settings.model_validate(
        {"base_url": "http://llm.test/v1", "model": "modelo:3b", "auth": auth, "api_key": SENTINEL}
    )
    clean = sent_request(settings)
    for name, value in SHELL_SDK_SETTINGS.items():
        monkeypatch.setenv(name, value)

    request = sent_request(settings)

    assert request.headers["Authorization"] == f"Bearer {bearer}"
    assert dict(request.headers) == dict(clean.headers)
    assert request.url == clean.url


@pytest.mark.parametrize("api_key", ["", "   "], ids=["empty", "blank"])
def test_required_auth_without_a_key_is_a_configuration_error_before_any_request(
    monkeypatch: pytest.MonkeyPatch, api_key: str
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-from-shell")
    requests: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        return completion()

    settings = Settings.model_validate(
        {"model": "modelo:3b", "auth": "required", "api_key": api_key}
    )
    with pytest.raises(ConfigurationError) as excinfo:
        client_for(settings, handler).complete(MESSAGES)

    assert excinfo.value.code is ErrorCode.MISSING_API_KEY
    assert "LLM_API_KEY" in str(excinfo.value)
    assert "LLM_AUTH=none" in str(excinfo.value)
    assert ".env" in str(excinfo.value)
    assert requests == []


def test_connection_failure_is_retried_twice_then_unreachable(
    capsys: pytest.CaptureFixture[str],
) -> None:
    requests: list[httpx2.Request] = []
    sleeps: list[float] = []
    retries: list[RetryEvent] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        raise httpx2.ConnectError("connection refused", request=request)

    settings = Settings(model="modelo:3b", auth="none")
    with pytest.raises(LLMUnreachableError) as excinfo:
        client_for(settings, handler, sleeps.append, retries.append).complete(MESSAGES)

    assert len(requests) == 3
    assert sleeps == [1, 2]
    assert retries == [
        RetryEvent(1, 3, "APIConnectionError", 1),
        RetryEvent(2, 3, "APIConnectionError", 2),
    ]
    assert excinfo.value.code is ErrorCode.LLM_CONNECTION_FAILED
    assert "APIConnectionError" in str(excinfo.value)
    assert excinfo.value.__cause__ is None
    assert excinfo.value.__suppress_context__
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize(
    "timeout_error",
    [httpx2.ConnectTimeout, httpx2.WriteTimeout, httpx2.PoolTimeout],
    ids=["connect", "write", "pool"],
)
def test_timeout_before_the_endpoint_can_answer_is_retried_twice_then_unreachable(
    timeout_error: type[httpx2.TimeoutException], capsys: pytest.CaptureFixture[str]
) -> None:
    requests: list[httpx2.Request] = []
    sleeps: list[float] = []
    retries: list[RetryEvent] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        raise timeout_error("timed out", request=request)

    settings = Settings(base_url="http://llm.test:8000/v1", model="modelo:3b", auth="none")
    with pytest.raises(LLMUnreachableError) as excinfo:
        client_for(settings, handler, sleeps.append, retries.append).complete(MESSAGES)

    assert len(requests) == 3
    assert sleeps == [1, 2]
    assert retries == [
        RetryEvent(1, 3, "APITimeoutError", 1),
        RetryEvent(2, 3, "APITimeoutError", 2),
    ]
    assert excinfo.value.code is ErrorCode.LLM_TIMEOUT
    assert excinfo.value.exit_code == 6
    message = str(excinfo.value)
    assert "http://llm.test:8000" in message
    assert "APITimeoutError" in message
    assert "LLM_TIMEOUT_READ" in message
    assert "LLM_TIMEOUT_CONNECT" in message
    assert capsys.readouterr() == ("", "")


def test_read_timeout_is_not_retried(capsys: pytest.CaptureFixture[str]) -> None:
    requests: list[httpx2.Request] = []
    sleeps: list[float] = []
    retries: list[RetryEvent] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        raise httpx2.ReadTimeout("timed out", request=request)

    settings = Settings(base_url="http://llm.test:8000/v1", model="modelo:3b", auth="none")
    with pytest.raises(LLMUnreachableError) as excinfo:
        client_for(settings, handler, sleeps.append, retries.append).complete(MESSAGES)

    assert len(requests) == 1
    assert sleeps == []
    assert retries == []
    assert excinfo.value.code is ErrorCode.LLM_TIMEOUT
    assert str(excinfo.value) == (
        "O LLM em http://llm.test:8000 não respondeu a tempo (APITimeoutError). "
        "Aumente LLM_TIMEOUT_READ ou LLM_TIMEOUT_CONNECT no .env."
    )
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize(
    "cause",
    [None, httpx2.TimeoutException("timed out")],
    ids=["no-cause", "unknown-cause"],
)
def test_timeout_without_a_recognisable_cause_is_not_retried(
    cause: httpx2.TimeoutException | None,
) -> None:
    requests: list[httpx2.Request] = []
    retries: list[RetryEvent] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        raise api_timeout(request, cause)

    settings = Settings(model="modelo:3b", auth="none")
    with pytest.raises(LLMUnreachableError) as excinfo:
        client_for(settings, handler, _ignore_delay, retries.append).complete(MESSAGES)

    assert len(requests) == 1
    assert retries == []
    assert excinfo.value.code is ErrorCode.LLM_TIMEOUT


def test_unmapped_http_error_is_a_generic_response_error_naming_model_and_status() -> None:
    settings = Settings(model="modelo:3b", auth="none")
    client = client_for(settings, lambda _: httpx2.Response(422, json={"error": "invalid"}))

    with pytest.raises(LLMResponseError) as excinfo:
        client.complete(MESSAGES)

    assert excinfo.value.code is ErrorCode.LLM_HTTP_ERROR
    message = str(excinfo.value)
    assert "modelo:3b" in message
    assert "422" in message
    assert "UnprocessableEntityError" in message
    assert excinfo.value.__cause__ is None
    assert excinfo.value.__suppress_context__


def test_an_sdk_error_outside_status_and_connection_is_a_generic_response_error() -> None:
    requests: list[httpx2.Request] = []
    retries: list[RetryEvent] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        response = httpx2.Response(200, json={}, request=request)
        raise openai.APIResponseValidationError(
            response, f"invalid {SENTINEL}", message=f"bad data {SENTINEL}"
        )

    settings = Settings(model="modelo:3b", auth="none")
    with pytest.raises(LLMResponseError) as excinfo:
        client_for(settings, handler, _ignore_delay, retries.append).complete(MESSAGES)

    assert excinfo.value.exit_code == 7
    assert excinfo.value.code is ErrorCode.LLM_HTTP_ERROR
    assert str(excinfo.value) == (
        "O LLM retornou erro para o modelo modelo:3b (APIResponseValidationError)."
    )
    assert SENTINEL not in str(excinfo.value)
    assert len(requests) == 1
    assert retries == []
    assert excinfo.value.__suppress_context__


def test_not_found_names_the_model_and_the_settings_to_check() -> None:
    settings = Settings(base_url="http://llm.test:8000/v1", model="modelo:3b", auth="none")
    client = client_for(settings, lambda _: httpx2.Response(404, json={"error": "not found"}))

    with pytest.raises(LLMResponseError) as excinfo:
        client.complete(MESSAGES)

    assert excinfo.value.code is ErrorCode.LLM_MODEL_NOT_FOUND
    message = str(excinfo.value)
    assert "http://llm.test:8000" in message
    assert "modelo:3b" in message
    assert "HTTP 404" in message
    assert "LLM_MODEL" in message
    assert "LLM_BASE_URL" in message
    assert excinfo.value.__cause__ is None
    assert excinfo.value.__suppress_context__


@pytest.mark.parametrize("status", [429, 500, 502, 503])
def test_rate_limit_or_server_error_is_retried_twice_then_says_the_llm_is_unavailable(
    status: int, capsys: pytest.CaptureFixture[str]
) -> None:
    requests: list[httpx2.Request] = []
    sleeps: list[float] = []
    retries: list[RetryEvent] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        return httpx2.Response(
            status,
            json={"error": "busy"},
            headers={"Retry-After": "60", "retry-after-ms": "60000"},
        )

    settings = Settings(base_url="http://llm.test:8000/v1", model="modelo:3b", auth="none")
    client = client_for(settings, handler, sleeps.append, retries.append)

    with pytest.raises(LLMResponseError) as excinfo:
        client.complete(MESSAGES)

    assert len(requests) == 3
    assert sleeps == [1, 2]
    assert retries == [
        RetryEvent(1, 3, f"HTTP {status}", 1),
        RetryEvent(2, 3, f"HTTP {status}", 2),
    ]
    assert excinfo.value.code is ErrorCode.LLM_UNAVAILABLE
    message = str(excinfo.value)
    assert "http://llm.test:8000" in message
    assert "modelo:3b" in message
    assert f"HTTP {status}" in message
    assert excinfo.value.__cause__ is None
    assert excinfo.value.__suppress_context__
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize(
    ("status", "headers"),
    [
        (400, {}),
        (400, {"x-should-retry": "true"}),
        (401, {"x-should-retry": "true"}),
        (403, {}),
        (404, {}),
        (408, {}),
        (409, {"x-should-retry": "true"}),
        (422, {}),
    ],
    ids=[
        "bad-request",
        "bad-request-should-retry",
        "unauthorized-should-retry",
        "forbidden",
        "not-found",
        "request-timeout",
        "conflict-should-retry",
        "unprocessable",
    ],
)
def test_http_error_outside_the_retry_set_is_requested_once(
    status: int, headers: dict[str, str]
) -> None:
    requests: list[httpx2.Request] = []
    sleeps: list[float] = []
    retries: list[RetryEvent] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        return httpx2.Response(status, json={"error": "no"}, headers=headers)

    settings = Settings(model="modelo:3b", auth="none")

    with pytest.raises(DiffAnalyzerError):
        client_for(settings, handler, sleeps.append, retries.append).complete(MESSAGES)

    assert len(requests) == 1
    assert sleeps == []
    assert retries == []


@pytest.mark.parametrize(
    "response",
    [
        httpx2.Response(200, json={"choices": []}),
        httpx2.Response(
            200, json={"choices": [{"message": {"content": " "}, "finish_reason": "stop"}]}
        ),
    ],
    ids=["unusable", "blank-answer"],
)
def test_a_success_answer_that_cannot_be_used_is_not_retried_even_if_asked(
    response: httpx2.Response,
) -> None:
    requests: list[httpx2.Request] = []
    sleeps: list[float] = []
    retries: list[RetryEvent] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        response.headers["x-should-retry"] = "true"
        return response

    settings = Settings(model="modelo:3b", auth="none")

    with pytest.raises(LLMResponseError):
        client_for(settings, handler, sleeps.append, retries.append).complete(MESSAGES)

    assert len(requests) == 1
    assert sleeps == []
    assert retries == []


def test_a_success_after_one_failure_returns_the_answer_and_reports_one_retry(
    capsys: pytest.CaptureFixture[str],
) -> None:
    responses = [httpx2.Response(503, json={"error": "busy"}), completion()]
    sleeps: list[float] = []
    retries: list[RetryEvent] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        return responses.pop(0)

    settings = Settings(model="modelo:3b", auth="none")
    client = client_for(settings, handler, sleeps.append, retries.append)

    assert client.complete(MESSAGES) == LLMResponse("Análise.", "stop")
    assert responses == []
    assert sleeps == [1]
    assert retries == [RetryEvent(1, 3, "HTTP 503", 1)]
    assert capsys.readouterr() == ("", "")


def bad_request(code: str, param: object = None) -> Handler:
    def handler(request: httpx2.Request) -> httpx2.Response:
        error = {
            "message": f"too long {SENTINEL}",
            "type": "invalid_request_error",
            "param": param,
            "code": code,
        }
        return httpx2.Response(400, json={"error": error})

    return handler


def test_context_length_rejection_is_a_response_error_about_server_context() -> None:
    settings = Settings(model="modelo:3b", auth="none")
    client = client_for(settings, bad_request("context_length_exceeded"))

    with pytest.raises(LLMResponseError) as excinfo:
        client.complete(MESSAGES)

    assert excinfo.value.code is ErrorCode.LLM_CONTEXT_EXCEEDED
    message = str(excinfo.value)
    assert "modelo:3b" in message
    assert "400" in message
    assert SENTINEL not in message
    assert excinfo.value.__suppress_context__


def test_other_bad_request_keeps_the_generic_response_error() -> None:
    settings = Settings(model="modelo:3b", auth="none")
    client = client_for(settings, bad_request("invalid_value"))

    with pytest.raises(LLMResponseError) as excinfo:
        client.complete(MESSAGES)

    assert excinfo.value.code is ErrorCode.LLM_HTTP_ERROR
    assert "BadRequestError" in str(excinfo.value)


@pytest.mark.parametrize(
    ("api_code", "param", "fix", "expected_code"),
    [
        ("unsupported_parameter", "max_tokens", "LLM_MODEL", ErrorCode.LLM_UNSUPPORTED_PARAM),
        (
            "unsupported_value",
            "temperature",
            "LLM_TEMPERATURE",
            ErrorCode.LLM_UNSUPPORTED_PARAM_VALUE,
        ),
        (
            "unsupported_value",
            "max_tokens",
            "LLM_MAX_OUTPUT_TOKENS",
            ErrorCode.LLM_UNSUPPORTED_PARAM_VALUE,
        ),
    ],
)
def test_rejected_request_parameter_is_named_with_the_setting_to_change(
    api_code: str, param: str, fix: str, expected_code: ErrorCode
) -> None:
    settings = Settings(model="modelo:3b", auth="none")
    client = client_for(settings, bad_request(api_code, param))

    with pytest.raises(LLMResponseError) as excinfo:
        client.complete(MESSAGES)

    assert excinfo.value.code is expected_code
    message = str(excinfo.value)
    assert param in message
    assert fix in message
    assert "modelo:3b" in message
    assert "400" in message
    assert SENTINEL not in message


@pytest.mark.parametrize(
    "param", [SENTINEL, [], {"name": "max_tokens"}], ids=["unknown-name", "list", "dict"]
)
def test_rejected_parameter_outside_the_sent_names_keeps_the_generic_error(
    param: object,
) -> None:
    settings = Settings(model="modelo:3b", auth="none")
    client = client_for(settings, bad_request("unsupported_parameter", param))

    with pytest.raises(LLMResponseError) as excinfo:
        client.complete(MESSAGES)

    assert excinfo.value.code is ErrorCode.LLM_HTTP_ERROR
    message = str(excinfo.value)
    assert "BadRequestError" in message
    assert SENTINEL not in message


@pytest.mark.parametrize("status", [401, 403])
def test_rejected_credentials_are_an_authentication_error(status: int) -> None:
    settings = Settings(
        base_url="http://llm.test:8000/v1",
        model="modelo:3b",
        auth="required",
        api_key=SecretStr(SENTINEL),
    )
    client = client_for(
        settings, lambda _: httpx2.Response(status, json={"error": f"denied {SENTINEL}"})
    )

    with pytest.raises(LLMAuthenticationError) as excinfo:
        client.complete(MESSAGES)

    assert excinfo.value.code is ErrorCode.LLM_AUTH_REJECTED
    assert excinfo.value.exit_code == 5
    message = str(excinfo.value)
    assert "http://llm.test:8000" in message
    assert f"HTTP {status}" in message
    assert "LLM_API_KEY" in message
    assert SENTINEL not in message
    assert excinfo.value.__cause__ is None
    assert excinfo.value.__suppress_context__


@pytest.mark.parametrize("status", [401, 403])
def test_auth_error_in_none_mode_hints_to_set_llm_auth_required(status: int) -> None:
    settings = Settings(
        base_url="http://llm.test:8000/v1",
        model="modelo:3b",
        auth="none",
        api_key=SecretStr(SENTINEL),
    )
    client = client_for(
        settings, lambda _: httpx2.Response(status, json={"error": f"denied {SENTINEL}"})
    )

    with pytest.raises(LLMAuthenticationError) as excinfo:
        client.complete(MESSAGES)

    assert excinfo.value.code is ErrorCode.LLM_AUTH_REQUIRED
    assert excinfo.value.exit_code == 5
    message = str(excinfo.value)
    assert "http://llm.test:8000" in message
    assert f"HTTP {status}" in message
    assert "LLM_AUTH=required" in message
    assert "LLM_API_KEY" in message
    assert SENTINEL not in message
    assert excinfo.value.__cause__ is None
    assert excinfo.value.__suppress_context__


def choice_with_content(content: object) -> httpx2.Response:
    return httpx2.Response(200, json={"choices": [{"message": {"content": content}}]})


@pytest.mark.parametrize(
    "response",
    [
        httpx2.Response(200, json={"choices": []}),
        httpx2.Response(200, json={}),
        httpx2.Response(200, json={"choices": {}}),
        httpx2.Response(200, json={"choices": [None]}),
        httpx2.Response(200, json={"choices": [{"message": None, "finish_reason": "stop"}]}),
        choice_with_content(123),
        choice_with_content([{"type": "text", "text": "oi"}]),
        httpx2.Response(200, content=b"{oops", headers={"Content-Type": "application/json"}),
        httpx2.Response(
            200,
            content=b'{"choices": [{"message": {"content": "\xff\xfe"}}]}',
            headers={"Content-Type": "application/json"},
        ),
    ],
    ids=[
        "no-choices",
        "no-choices-key",
        "choices-not-a-list",
        "null-choice",
        "null-message",
        "number-content",
        "list-content",
        "invalid-json",
        "non-utf8-body",
    ],
)
def test_success_status_without_a_usable_choice_is_a_response_error(
    response: httpx2.Response,
) -> None:
    settings = Settings(model="modelo:3b", auth="none")
    client = client_for(settings, lambda _: response)

    with pytest.raises(LLMResponseError) as excinfo:
        client.complete(MESSAGES)

    assert excinfo.value.code is ErrorCode.LLM_UNUSABLE_RESPONSE
    assert "modelo:3b" in str(excinfo.value)
    assert excinfo.value.__suppress_context__


def leaky_status(status: int) -> Handler:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            status,
            json={"error": {"message": f"bad key {SENTINEL}"}},
            headers={"X-Echo": SENTINEL},
        )

    return handler


def leaky_connection_error(request: httpx2.Request) -> httpx2.Response:
    raise httpx2.ConnectError(SENTINEL, request=request)


def leaky_timeout(request: httpx2.Request) -> httpx2.Response:
    raise httpx2.ReadTimeout(SENTINEL, request=request)


def leaky_success(body: bytes) -> Handler:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            200,
            content=body,
            headers={"Content-Type": "application/json", "X-Echo": SENTINEL},
        )

    return handler


@pytest.mark.parametrize(
    "handler",
    [
        leaky_status(400),
        leaky_status(401),
        leaky_status(404),
        leaky_status(422),
        leaky_status(429),
        leaky_status(500),
        leaky_status(503),
        leaky_connection_error,
        leaky_timeout,
        leaky_success(
            json.dumps({"id": SENTINEL, "choices": [{"message": {"content": " "}}]}).encode()
        ),
        leaky_success(f'{{"id": "{SENTINEL}", "x": "\xff'.encode("latin-1")),
    ],
    ids=[
        "http-error",
        "auth-error",
        "not-found",
        "unmapped-status",
        "rate-limit",
        "server-error",
        "unavailable",
        "connection-error",
        "timeout",
        "blank-answer",
        "non-utf8-body",
    ],
)
def test_error_messages_never_carry_secrets_bodies_headers_or_url_credentials(
    handler: Handler, capsys: pytest.CaptureFixture[str]
) -> None:
    retries: list[RetryEvent] = []
    settings = Settings(
        base_url=f"http://user:{SENTINEL}@llm.test/v1?token={SENTINEL}",
        model="modelo:3b",
        auth="required",
        api_key=SecretStr(SENTINEL),
    )

    with pytest.raises(DiffAnalyzerError) as excinfo:
        client_for(settings, handler, on_retry=retries.append).complete(MESSAGES)

    assert SENTINEL not in str(excinfo.value)
    assert all(SENTINEL not in event.reason for event in retries)
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize(
    "handler",
    [
        leaky_status(401),
        leaky_status(403),
        leaky_status(404),
        leaky_status(429),
        leaky_status(503),
        leaky_connection_error,
        leaky_timeout,
    ],
    ids=[
        "auth-error",
        "permission-error",
        "not-found",
        "rate-limit",
        "unavailable",
        "connection-error",
        "timeout",
    ],
)
def test_endpoint_is_shown_by_scheme_host_and_port_only(handler: Handler) -> None:
    settings = Settings(
        base_url=f"https://user:{SENTINEL}@llm.test:8443/{SENTINEL}/v1?token={SENTINEL}#{SENTINEL}",
        model="modelo:3b",
        auth="none",
    )

    with pytest.raises(DiffAnalyzerError) as excinfo:
        client_for(settings, handler).complete(MESSAGES)

    message = str(excinfo.value)
    assert "https://llm.test:8443" in message
    assert SENTINEL not in message
    assert "/v1" not in message
