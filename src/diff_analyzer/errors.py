"""Domain exceptions that layers raise and only `cli.py` maps to exit codes."""

from enum import StrEnum
from typing import ClassVar


class ErrorCode(StrEnum):
    """Machine-readable category for each domain error."""

    # Input errors (exit 3)
    INVALID_INPUT = "invalid_input"
    EMPTY_DIFF = "empty_diff"
    INVALID_DIFF_FORMAT = "invalid_diff_format"
    DIFF_NOT_FOUND = "diff_not_found"
    DIFF_UNREADABLE = "diff_unreadable"
    INVALID_GIT_REF = "invalid_git_ref"
    INVALID_GIT_RANGE = "invalid_git_range"
    GIT_MODE_REQUIRES_REPO = "git_mode_requires_repo"
    GIT_NO_COMMITS = "git_no_commits"
    GIT_UNTRUSTED_REPO = "git_untrusted_repo"
    GIT_UNSUPPORTED_FILTER = "git_unsupported_filter"
    GIT_COMMAND_FAILED = "git_command_failed"
    EMPTY_PROMPT = "empty_prompt"
    PROMPT_NOT_FOUND = "prompt_not_found"
    PROMPT_UNREADABLE = "prompt_unreadable"
    PROMPT_INVALID_ENCODING = "prompt_invalid_encoding"

    # Configuration errors (exit 4)
    INVALID_CONFIGURATION = "invalid_configuration"
    ENV_FILE_MISSING = "env_file_missing"
    ENV_INVALID_ENCODING = "env_invalid_encoding"
    ENV_FILE_UNREADABLE = "env_file_unreadable"
    ENV_INVALID_CONFIG = "env_invalid_config"
    MISSING_API_KEY = "missing_api_key"
    GIT_NOT_FOUND = "git_not_found"
    GIT_NOT_EXECUTABLE = "git_not_executable"

    # LLM authentication errors (exit 5)
    LLM_AUTH_REJECTED = "llm_auth_rejected"
    LLM_AUTH_REQUIRED = "llm_auth_required"

    # LLM connectivity errors (exit 6)
    LLM_CONNECTION_FAILED = "llm_connection_failed"
    LLM_TIMEOUT = "llm_timeout"

    # LLM response errors (exit 7)
    LLM_HTTP_ERROR = "llm_http_error"
    LLM_MODEL_NOT_FOUND = "llm_model_not_found"
    LLM_UNAVAILABLE = "llm_unavailable"
    LLM_CONTEXT_EXCEEDED = "llm_context_exceeded"
    LLM_UNSUPPORTED_PARAM_VALUE = "llm_unsupported_param_value"
    LLM_UNSUPPORTED_PARAM = "llm_unsupported_param"
    LLM_UNUSABLE_RESPONSE = "llm_unusable_response"
    LLM_EMPTY_RESPONSE = "llm_empty_response"
    LLM_OUTPUT_LIMIT_REACHED = "llm_output_limit_reached"


class DiffAnalyzerError(Exception):
    """Base of all domain errors.

    The message is shown to the user. Never put secrets, config values or `str(cause)` in it.
    Raise from SDK or pydantic errors with `from None`.
    """

    exit_code: ClassVar[int]
    default_code: ClassVar[ErrorCode]

    def __init__(self, message: str, *, code: ErrorCode | None = None) -> None:
        if type(self) is DiffAnalyzerError:
            raise TypeError("DiffAnalyzerError must be raised through a subclass")
        if not message.strip():
            raise ValueError("message must not be blank")
        super().__init__(message)
        self.message = message
        self.code = self.default_code if code is None else code

    def __str__(self) -> str:
        return self.message


class InputError(DiffAnalyzerError):
    """Invalid or empty input: the diff or the prompt."""

    exit_code = 3
    default_code = ErrorCode.INVALID_INPUT


class ConfigurationError(DiffAnalyzerError):
    """Missing or invalid configuration, credential, or prerequisite such as `git`."""

    exit_code = 4
    default_code = ErrorCode.INVALID_CONFIGURATION


class LLMAuthenticationError(DiffAnalyzerError):
    """The LLM endpoint rejected the credentials (401/403)."""

    exit_code = 5
    default_code = ErrorCode.LLM_AUTH_REJECTED


class LLMUnreachableError(DiffAnalyzerError):
    """The LLM endpoint could not be reached or timed out."""

    exit_code = 6
    default_code = ErrorCode.LLM_CONNECTION_FAILED


class LLMResponseError(DiffAnalyzerError):
    """The LLM returned an error or an unusable response (404 model, 429, 5xx, empty)."""

    exit_code = 7
    default_code = ErrorCode.LLM_HTTP_ERROR
