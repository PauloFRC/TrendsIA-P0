"""Tests for the domain error hierarchy and its exit codes."""

import pytest

from diff_analyzer.errors import (
    ConfigurationError,
    DiffAnalyzerError,
    ErrorCode,
    InputError,
    LLMAuthenticationError,
    LLMResponseError,
    LLMUnreachableError,
)


@pytest.mark.parametrize(
    ("error_class", "exit_code", "default_code"),
    [
        (InputError, 3, ErrorCode.INVALID_INPUT),
        (ConfigurationError, 4, ErrorCode.INVALID_CONFIGURATION),
        (LLMAuthenticationError, 5, ErrorCode.LLM_AUTH_REJECTED),
        (LLMUnreachableError, 6, ErrorCode.LLM_CONNECTION_FAILED),
        (LLMResponseError, 7, ErrorCode.LLM_HTTP_ERROR),
    ],
)
def test_each_error_maps_to_its_exit_code_and_default_code(
    error_class: type[DiffAnalyzerError], exit_code: int, default_code: ErrorCode
) -> None:
    err = error_class("mensagem para o usuário")

    assert isinstance(err, DiffAnalyzerError)
    assert err.exit_code == exit_code
    assert err.code is default_code
    assert err.message == "mensagem para o usuário"
    assert str(err) == "mensagem para o usuário"


def test_explicit_error_code_overrides_the_default() -> None:
    err = LLMUnreachableError("tempo esgotado", code=ErrorCode.LLM_TIMEOUT)

    assert err.code is ErrorCode.LLM_TIMEOUT
    assert err.exit_code == 6


@pytest.mark.parametrize("message", ["", "   \n"])
def test_blank_message_is_rejected(message: str) -> None:
    with pytest.raises(ValueError, match="message"):
        InputError(message)


def test_base_class_cannot_be_raised_directly() -> None:
    with pytest.raises(TypeError, match="subclass"):
        DiffAnalyzerError("mensagem")
