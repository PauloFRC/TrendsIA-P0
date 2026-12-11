"""LLM client protocol."""

import json
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Protocol

import httpx2
import openai
from openai.types.chat import ChatCompletionMessageParam

from diff_analyzer.config import Settings, safe_url
from diff_analyzer.errors import (
    ConfigurationError,
    DiffAnalyzerError,
    ErrorCode,
    LLMAuthenticationError,
    LLMResponseError,
    LLMUnreachableError,
)

# The SDK needs a key even when the endpoint has no auth.
_NO_AUTH_KEY = "unused"

_MAX_RETRIES = 2
_BACKOFF_SECONDS = (1, 2)

_RETRYABLE_TIMEOUTS: tuple[type[httpx2.TimeoutException], ...] = (
    httpx2.ConnectTimeout,
    httpx2.WriteTimeout,
    httpx2.PoolTimeout,
)

_PARAM_SETTINGS = {
    "temperature": "LLM_TEMPERATURE",
    "seed": "LLM_SEED",
    "max_tokens": "LLM_MAX_OUTPUT_TOKENS",
}


@dataclass(frozen=True, slots=True)
class RetryEvent:
    """Details of a retryable LLM failure: the failed attempt and how many there are."""

    attempt: int
    total_attempts: int
    reason: str
    delay_seconds: float


OnRetry = Callable[[RetryEvent], None]


@dataclass(frozen=True, slots=True)
class LLMResponse:
    """The model's answer and why it stopped (`"stop"`, `"length"`, ...)."""

    text: str
    finish_reason: str | None

    @property
    def truncated(self) -> bool:
        """True when the answer was cut by the output-token limit."""
        return self.finish_reason == "length"


class LLMClient(Protocol):
    """Sends chat messages to a model and returns its answer."""

    def complete(self, messages: Sequence[ChatCompletionMessageParam]) -> LLMResponse:
        """Return the model's answer to `messages`; raise only domain errors."""
        ...


class OpenAIClient:
    """`LLMClient` for any OpenAI-compatible endpoint, configured from `Settings`.

    `http_client` replaces the SDK's HTTP client.
    """

    def __init__(
        self,
        settings: Settings,
        http_client: httpx2.Client | None = None,
        *,
        sleep: Callable[[float], None] | None = None,
        on_retry: OnRetry | None = None,
    ) -> None:
        if settings.auth == "required":
            api_key = settings.api_key.get_secret_value()
            if not api_key.strip():
                raise ConfigurationError(
                    "Credencial ausente: LLM_AUTH=required exige LLM_API_KEY preenchida no .env. "
                    "Se o endpoint não usa credencial, defina LLM_AUTH=none.",
                    code=ErrorCode.MISSING_API_KEY,
                )
        else:
            api_key = _NO_AUTH_KEY
        if http_client is None and not settings.tls_verify:
            http_client = openai.DefaultHttpxClient(verify=False)
        self._settings = settings
        self._sleep = time.sleep if sleep is None else sleep
        self._on_retry = on_retry
        self._sdk = openai.OpenAI(
            base_url=settings.base_url,
            api_key=api_key,
            http_client=http_client,
            timeout=httpx2.Timeout(settings.timeout_read, connect=settings.timeout_connect),
            max_retries=0,
        )
        # Drop SDK settings read to ensure only `.env` is used.
        self._sdk.organization = None
        self._sdk.project = None
        self._sdk._custom_headers = {}

    def complete(self, messages: Sequence[ChatCompletionMessageParam]) -> LLMResponse:
        """Send `messages` with the model and sampling settings; return the first choice."""
        settings = self._settings
        completion = self._create_completion(messages)
        try:
            choice = completion.choices[0]
            content, finish_reason = choice.message.content, choice.finish_reason
        except (AttributeError, LookupError, TypeError):
            raise _unusable_response(settings.model) from None
        if not isinstance(content, str | None):
            raise _unusable_response(settings.model) from None
        if content is None or not content.strip():
            raise _empty_answer(settings.model, finish_reason) from None
        return LLMResponse(content, finish_reason)

    def _create_completion(
        self, messages: Sequence[ChatCompletionMessageParam]
    ) -> openai.types.chat.ChatCompletion:
        settings = self._settings
        attempt = 0
        while True:
            try:
                return self._sdk.chat.completions.create(
                    model=settings.model,
                    messages=messages,
                    temperature=settings.temperature,
                    seed=settings.seed,
                    max_tokens=settings.max_output_tokens,
                )
            except (
                openai.APITimeoutError,
                openai.APIConnectionError,
                openai.APIStatusError,
            ) as exc:
                reason = _retry_reason(exc)
                if reason is None or attempt >= _MAX_RETRIES:
                    raise _request_error(settings, exc) from None
                delay = _BACKOFF_SECONDS[attempt]
                if self._on_retry is not None:
                    failed_attempt = attempt + 1
                    event = RetryEvent(failed_attempt, _MAX_RETRIES + 1, reason, delay)
                    self._on_retry(event)
                self._sleep(delay)
                attempt += 1
            except openai.OpenAIError as exc:
                raise _status_error(settings.model, exc) from None
            except (json.JSONDecodeError, UnicodeDecodeError):
                raise _unusable_response(settings.model) from None


def _retry_reason(exc: openai.APIConnectionError | openai.APIStatusError) -> str | None:
    if isinstance(exc, openai.APIStatusError):
        retryable = exc.status_code == 429 or exc.status_code >= 500
        return f"HTTP {exc.status_code}" if retryable else None
    # Only a timeout that stops the request before the endpoint can answer is retried: a read
    # timeout means the endpoint already has the request, so a retry repeats the work and the
    # wait. An unrecognised cause is treated the same way, since the request may be in flight.
    if isinstance(exc, openai.APITimeoutError) and not isinstance(
        exc.__cause__, _RETRYABLE_TIMEOUTS
    ):
        return None
    return type(exc).__name__


def _request_error(
    settings: Settings, exc: openai.APIConnectionError | openai.APIStatusError
) -> DiffAnalyzerError:
    url = safe_url(settings.base_url)
    if isinstance(exc, openai.APITimeoutError):
        return LLMUnreachableError(
            f"O LLM em {url} não respondeu a tempo ({type(exc).__name__}). "
            "Aumente LLM_TIMEOUT_READ ou LLM_TIMEOUT_CONNECT no .env.",
            code=ErrorCode.LLM_TIMEOUT,
        )
    if isinstance(exc, openai.APIConnectionError):
        return LLMUnreachableError(
            f"Não foi possível falar com o LLM em {url} "
            f"({type(exc).__name__}). Verifique se o servidor está rodando.",
            code=ErrorCode.LLM_CONNECTION_FAILED,
        )
    if isinstance(exc, (openai.AuthenticationError, openai.PermissionDeniedError)):
        if settings.auth == "none":
            return LLMAuthenticationError(
                f"O LLM em {url} exige autenticação (HTTP {exc.status_code}). "
                "Defina LLM_AUTH=required e LLM_API_KEY no .env.",
                code=ErrorCode.LLM_AUTH_REQUIRED,
            )
        return LLMAuthenticationError(
            f"O LLM em {url} recusou a credencial (HTTP {exc.status_code}). "
            "Confira LLM_API_KEY no .env.",
            code=ErrorCode.LLM_AUTH_REJECTED,
        )
    if isinstance(exc, openai.BadRequestError):
        return _bad_request_error(settings.model, exc)
    if isinstance(exc, openai.NotFoundError):
        return LLMResponseError(
            f"O endpoint em {url} não encontrou o modelo {settings.model} (HTTP 404). "
            "Confira LLM_MODEL na lista de modelos do endpoint e o caminho em LLM_BASE_URL.",
            code=ErrorCode.LLM_MODEL_NOT_FOUND,
        )
    if isinstance(exc, (openai.RateLimitError, openai.InternalServerError)):
        return LLMResponseError(
            f"O LLM em {url} está indisponível ou sobrecarregado para o modelo "
            f"{settings.model} (HTTP {exc.status_code}). Tente novamente mais tarde.",
            code=ErrorCode.LLM_UNAVAILABLE,
        )
    return _status_error(settings.model, exc)


def _bad_request_error(model: str, exc: openai.BadRequestError) -> LLMResponseError:
    # Input larger than the model context.
    if exc.code == "context_length_exceeded":
        return LLMResponseError(
            f"O servidor não oferece contexto suficiente para este diff com o modelo "
            f"{model} (HTTP {exc.status_code}). Use um diff menor ou um modelo com mais contexto.",
            code=ErrorCode.LLM_CONTEXT_EXCEEDED,
        )
    param = exc.param if isinstance(exc.param, str) and exc.param in _PARAM_SETTINGS else None
    if param is not None and exc.code == "unsupported_value":
        return LLMResponseError(
            f"O modelo {model} recusou o valor de {param} (HTTP {exc.status_code}). "
            f"Ajuste {_PARAM_SETTINGS[param]} no .env.",
            code=ErrorCode.LLM_UNSUPPORTED_PARAM_VALUE,
        )
    if param is not None and exc.code == "unsupported_parameter":
        return LLMResponseError(
            f"O modelo {model} não aceita o parâmetro {param}, que o diff-analyzer sempre "
            f"envia (HTTP {exc.status_code}). Escolha outro modelo em LLM_MODEL.",
            code=ErrorCode.LLM_UNSUPPORTED_PARAM,
        )
    return _status_error(model, exc)


def _status_error(model: str, exc: openai.OpenAIError) -> LLMResponseError:
    status = f" HTTP {exc.status_code}" if isinstance(exc, openai.APIStatusError) else ""
    return LLMResponseError(
        f"O LLM retornou erro{status} para o modelo {model} ({type(exc).__name__}).",
        code=ErrorCode.LLM_HTTP_ERROR,
    )


def _unusable_response(model: str) -> LLMResponseError:
    return LLMResponseError(
        f"O LLM retornou uma resposta sem conteúdo utilizável para o modelo {model}.",
        code=ErrorCode.LLM_UNUSABLE_RESPONSE,
    )


def _empty_answer(model: str, finish_reason: str | None) -> LLMResponseError:
    if finish_reason == "length":
        return LLMResponseError(
            f"O modelo {model} atingiu o limite de tokens antes de produzir uma resposta. "
            "Aumente LLM_MAX_OUTPUT_TOKENS no .env.",
            code=ErrorCode.LLM_OUTPUT_LIMIT_REACHED,
        )
    return LLMResponseError(
        f"O LLM retornou uma resposta vazia para o modelo {model}.",
        code=ErrorCode.LLM_EMPTY_RESPONSE,
    )
