"""Tests for loading settings from `.env` with code defaults."""

import os
import traceback
from pathlib import Path

import pydantic
import pytest

from diff_analyzer.config import Settings, load_settings
from diff_analyzer.errors import ConfigurationError, ErrorCode

SENTINEL = "sk-SENTINEL-9f3a"


@pytest.fixture(autouse=True)
def in_tmp_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    return tmp_path


def write_env(text: str) -> None:
    Path(".env").write_text(text, encoding="utf-8")


def load_error(text: str) -> ConfigurationError:
    write_env(text)
    with pytest.raises(ConfigurationError) as excinfo:
        load_settings()
    return excinfo.value


def test_keys_missing_from_env_use_code_defaults() -> None:
    write_env("LLM_MODEL=modelo:teste\n")

    settings = load_settings()

    assert settings.base_url == "https://api.openai.com/v1"
    assert settings.model == "modelo:teste"
    assert settings.auth == "required"
    assert settings.api_key.get_secret_value() == ""
    assert settings.data_egress == "external"
    assert settings.timeout_connect == 5
    assert settings.timeout_read == 120
    assert settings.tls_verify is True
    assert settings.temperature == 0
    assert settings.seed == 42
    assert settings.max_output_tokens == 1024


def test_env_value_overrides_default_and_missing_key_keeps_default() -> None:
    write_env("LLM_MODEL=llama3.1:8b\nLLM_AUTH=none\nLLM_TIMEOUT_READ=30.5\n")

    settings = load_settings()

    assert settings.model == "llama3.1:8b"
    assert settings.auth == "none"
    assert settings.timeout_read == 30.5
    assert settings.timeout_connect == 5
    assert settings.base_url == "https://api.openai.com/v1"


def test_tls_verification_can_be_disabled_from_env() -> None:
    write_env("LLM_MODEL=modelo:teste\nLLM_TLS_VERIFY=false\n")

    assert load_settings().tls_verify is False


@pytest.mark.parametrize("text", ["", "LLM_MODEL=\n", "LLM_AUTH=none\n"])
def test_model_has_no_default_and_must_be_set_in_env(
    monkeypatch: pytest.MonkeyPatch, text: str
) -> None:
    monkeypatch.setenv("LLM_MODEL", "from-environ")

    err = load_error(text)

    assert err.code is ErrorCode.ENV_INVALID_CONFIG
    assert "LLM_MODEL" in str(err)


def test_process_environment_is_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_MODEL", "from-environ")
    monkeypatch.setenv("LLM_API_KEY", SENTINEL)
    monkeypatch.setenv("LLM_TLS_VERIFY", "false")
    write_env("LLM_MODEL=modelo:teste\nLLM_AUTH=none\n")

    settings = load_settings()

    assert settings.model == "modelo:teste"
    assert settings.api_key.get_secret_value() == ""
    assert settings.tls_verify is True


def test_env_file_does_not_interpolate_process_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOST_MODEL", "from-environ")
    write_env("LLM_MODEL=${HOST_MODEL}\n")

    assert load_settings().model == "${HOST_MODEL}"


def test_empty_value_falls_back_to_default() -> None:
    write_env("LLM_MODEL=modelo:teste\nLLM_TIMEOUT_READ=\nLLM_API_KEY=\n")

    settings = load_settings()

    assert settings.timeout_read == 120
    assert settings.api_key.get_secret_value() == ""


def test_range_boundaries_are_accepted() -> None:
    write_env(
        "LLM_MODEL=modelo:teste\nLLM_TIMEOUT_CONNECT=0.1\nLLM_TEMPERATURE=2\nLLM_SEED=0\n"
        "LLM_MAX_OUTPUT_TOKENS=1\n"
    )

    settings = load_settings()

    assert settings.timeout_connect == 0.1
    assert settings.temperature == 2
    assert settings.seed == 0
    assert settings.max_output_tokens == 1


@pytest.mark.parametrize(
    "line",
    [
        "LLM_TIMEOUT_CONNECT=inf",
        "LLM_TIMEOUT_CONNECT=-inf",
        "LLM_TIMEOUT_CONNECT=nan",
        "LLM_TIMEOUT_CONNECT=1e400",
        "LLM_TIMEOUT_READ=inf",
        "LLM_TIMEOUT_READ=-inf",
        "LLM_TIMEOUT_READ=nan",
        "LLM_TIMEOUT_READ=1e400",
        "LLM_TEMPERATURE=inf",
        "LLM_TEMPERATURE=-inf",
        "LLM_TEMPERATURE=nan",
        "LLM_TEMPERATURE=1e400",
    ],
)
def test_non_finite_number_is_rejected_naming_key_without_value(line: str) -> None:
    key, value = line.split("=", 1)

    err = load_error("LLM_MODEL=modelo:teste\n" + line + "\n")

    assert err.code is ErrorCode.ENV_INVALID_CONFIG
    assert key in str(err)
    assert value not in str(err)


@pytest.mark.parametrize("line", ['LLM_MODEL="   "', "LLM_MODEL='\t'", 'LLM_MODEL=" \t "'])
def test_blank_model_is_rejected_naming_key_without_value(line: str) -> None:
    err = load_error(line + "\n")

    assert err.code is ErrorCode.ENV_INVALID_CONFIG
    assert str(err) == (
        "Configuração inválida no .env: LLM_MODEL (informe o nome do modelo do provedor)."
    )


def test_blank_model_is_rejected_before_any_request() -> None:
    with pytest.raises(pydantic.ValidationError) as excinfo:
        Settings(model="   ")

    assert [error["loc"] for error in excinfo.value.errors()] == [("model",)]


def test_base_url_is_kept_as_written() -> None:
    write_env("LLM_MODEL=modelo:teste\nLLM_BASE_URL=https://gpu-box:8000\n")

    assert load_settings().base_url == "https://gpu-box:8000"


@pytest.mark.parametrize(
    "key",
    [
        "LLM_AUTH",
        "LLM_DATA_EGRESS",
        "LLM_BASE_URL",
        "LLM_TIMEOUT_CONNECT",
        "LLM_TIMEOUT_READ",
        "LLM_TLS_VERIFY",
        "LLM_TEMPERATURE",
        "LLM_SEED",
        "LLM_MAX_OUTPUT_TOKENS",
    ],
)
def test_malformed_value_names_key_without_value(key: str) -> None:
    err = load_error(f"{key}={SENTINEL}\n")

    assert err.code is ErrorCode.ENV_INVALID_CONFIG
    assert key in str(err)
    assert SENTINEL not in str(err)


@pytest.mark.parametrize(
    "line",
    [
        "LLM_AUTH=NONE",
        "LLM_BASE_URL=ftp://example.com/v1",
        "LLM_TIMEOUT_CONNECT=0",
        "LLM_TIMEOUT_READ=-1",
        "LLM_TEMPERATURE=2.1",
        "LLM_TEMPERATURE=-0.1",
        "LLM_SEED=-1",
        "LLM_MAX_OUTPUT_TOKENS=0",
    ],
)
def test_out_of_range_value_is_rejected_naming_key(line: str) -> None:
    key = line.split("=")[0]
    err = load_error(line + "\n")

    assert err.code is ErrorCode.ENV_INVALID_CONFIG
    assert key in str(err)


@pytest.mark.parametrize(
    "line",
    [f"LLM_TIMEOUT_REED={SENTINEL}", "LLM_TIMEOUT_REED=", SENTINEL],
    ids=["unknown-key", "unknown-key-empty-value", "bare-token"],
)
def test_unknown_key_is_rejected_naming_line_not_content(line: str) -> None:
    err = load_error(f"LLM_AUTH=none\n\n{line}\nLLM_SEED=7\nOTHER_TOOL_TOKEN=1\n")

    assert err.code is ErrorCode.ENV_INVALID_CONFIG
    assert "linha 3" in str(err)
    assert "linha 5" in str(err)

    shown = str(err).upper()
    assert "LLM_TIMEOUT_REED" not in shown
    assert "OTHER_TOOL_TOKEN" not in shown
    assert SENTINEL.upper() not in shown


@pytest.mark.parametrize("bad_line", [f'LLM_MODEL="{SENTINEL}', f"{SENTINEL} is not a setting"])
def test_unparsable_line_is_rejected_naming_line(bad_line: str) -> None:
    err = load_error(f"LLM_AUTH=none\n\n{bad_line}\nLLM_SEED=7\n")

    assert err.code is ErrorCode.ENV_INVALID_CONFIG
    assert "linha 3" in str(err)
    assert SENTINEL not in str(err)


def test_every_invalid_key_is_reported() -> None:
    err = load_error("LLM_AUTH=maybe\nLLM_TIMEOUT_READ=abc\n")

    assert "LLM_AUTH" in str(err)
    assert "LLM_TIMEOUT_READ" in str(err)
    assert "maybe" not in str(err)
    assert "abc" not in str(err)


def test_secret_never_leaks_through_configuration_error() -> None:
    err = load_error(f"LLM_API_KEY={SENTINEL}\nLLM_AUTH=maybe\nLLM_SEED={SENTINEL}\n")

    assert SENTINEL not in str(err)
    # What --verbose would print.
    assert SENTINEL not in "".join(traceback.format_exception(err))


def test_api_key_is_kept_and_masked() -> None:
    write_env(f"LLM_MODEL=modelo:teste\nLLM_API_KEY={SENTINEL}\n")

    settings = load_settings()

    assert SENTINEL not in repr(settings)
    assert SENTINEL not in str(settings)
    assert settings.api_key.get_secret_value() == SENTINEL


def test_env_file_not_in_utf8_is_rejected_without_its_content() -> None:
    Path(".env").write_bytes(
        f"LLM_MODEL=modelo:teste\nLLM_API_KEY={SENTINEL}\xe9\n".encode("latin-1")
    )

    with pytest.raises(ConfigurationError) as excinfo:
        load_settings()

    assert excinfo.value.code is ErrorCode.ENV_INVALID_ENCODING
    assert "UTF-8" in str(excinfo.value)
    shown = "".join(traceback.format_exception(excinfo.value))
    assert SENTINEL not in shown
    assert "0xe9" not in shown


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads files without read permission")
def test_unreadable_env_file_is_rejected() -> None:
    write_env("LLM_MODEL=modelo:teste\n")
    Path(".env").chmod(0)

    with pytest.raises(ConfigurationError) as excinfo:
        load_settings()

    assert excinfo.value.code is ErrorCode.ENV_FILE_UNREADABLE
    assert ".env" in str(excinfo.value)


def test_missing_env_file_explains_how_to_create_it() -> None:
    with pytest.raises(ConfigurationError) as excinfo:
        load_settings()

    assert excinfo.value.code is ErrorCode.ENV_FILE_MISSING
    assert ".env" in str(excinfo.value)
    assert ".env.example" in str(excinfo.value)


def test_env_directory_is_rejected_as_missing_env_file() -> None:
    Path(".env").mkdir()

    with pytest.raises(ConfigurationError) as excinfo:
        load_settings()

    assert excinfo.value.code is ErrorCode.ENV_FILE_MISSING
    assert ".env.example" in str(excinfo.value)
