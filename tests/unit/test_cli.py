"""Tests for the command line: arguments, stdout/stderr split and exit codes."""

import io
import logging
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import httpx2
import openai
import pytest

from diff_analyzer.cli import main
from diff_analyzer.config import Settings
from diff_analyzer.errors import (
    ConfigurationError,
    DiffAnalyzerError,
    InputError,
    LLMAuthenticationError,
    LLMResponseError,
    LLMUnreachableError,
)
from diff_analyzer.llm_client import LLMResponse, OnRetry, OpenAIClient
from diff_analyzer.prompt import DefaultPrompt, resolve_prompt
from diff_fixtures import fixture_path, fixture_text, injection_path, injection_text
from fakes import FakeLLMClient
from prompt_checks import assert_wrapped

GIT = shutil.which("git") or "git"
ENV_EXAMPLE = Path(__file__).resolve().parents[2] / ".env.example"


@pytest.fixture(autouse=True)
def in_tmp_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # LLM_MODEL has no default.
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("LLM_MODEL=modelo:teste\n", encoding="utf-8")


@pytest.fixture
def diff_file() -> Path:
    return fixture_path("valid")


def run(argv: list[str], client: FakeLLMClient) -> int:
    def factory(settings: Settings, *, on_retry: OnRetry | None = None) -> FakeLLMClient:
        return client

    return main(argv, client_factory=factory)


def system_prompt(client: FakeLLMClient) -> object:
    return client.calls[0][0]["content"]


def user_message(client: FakeLLMClient) -> object:
    return client.calls[0][1]["content"]


def test_help_documents_every_argument(capsys: pytest.CaptureFixture[str]) -> None:
    code = run(["--help"], FakeLLMClient())

    out, err = capsys.readouterr()
    assert code == 0
    assert err == ""
    assert out.startswith("uso: diff-analyzer ")
    for argument in [
        "SOURCE",
        "--staged",
        "--commit",
        "--range",
        "-p",
        "--prompt",
        "--prompt-file",
        "--verbose",
    ]:
        assert argument in out


def test_answer_goes_to_stdout_with_a_final_newline(
    diff_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    client = FakeLLMClient(LLMResponse("Troca a por b.", "stop"))

    code = run([str(diff_file)], client)

    assert code == 0
    assert capsys.readouterr() == ("Troca a por b.\n", "")
    assert_wrapped(str(user_message(client)), fixture_text("valid"))


def test_disabled_tls_verification_warns_on_stderr_before_building_the_client(
    diff_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    Path(".env").write_text("LLM_MODEL=modelo:teste\nLLM_TLS_VERIFY=false\n", encoding="utf-8")

    def factory(settings: Settings, *, on_retry: OnRetry | None = None) -> FakeLLMClient:
        out, err = capsys.readouterr()
        assert out == ""
        assert "TLS" in err
        return FakeLLMClient(LLMResponse("Troca a por b.", "stop"))

    code = main([str(diff_file)], client_factory=factory)

    assert code == 0


TRUNCATION_WARNING = "Aviso: a resposta foi cortada pelo limite de tokens.\n"


def test_answer_cut_by_the_token_limit_is_printed_with_a_warning_on_stderr(
    diff_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code = run([str(diff_file)], FakeLLMClient(LLMResponse("Troca a por", "length")))

    assert code == 0
    assert capsys.readouterr() == ("Troca a por\n", TRUNCATION_WARNING)


# Like a pipe: text reaches the log only on flush.
class _BufferedStdout(io.StringIO):
    def __init__(self, log: list[str]) -> None:
        super().__init__()
        self._log = log

    def flush(self) -> None:
        self._log.append(self.getvalue())
        self.seek(0)
        self.truncate()


class _UnbufferedStderr(io.StringIO):
    def __init__(self, log: list[str]) -> None:
        super().__init__()
        self._log = log

    def write(self, text: str) -> int:
        self._log.append(text)
        return len(text)


def test_truncation_warning_comes_after_the_answer_when_streams_share_a_log(
    diff_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log: list[str] = []
    monkeypatch.setattr("sys.stdout", _BufferedStdout(log))
    monkeypatch.setattr("sys.stderr", _UnbufferedStderr(log))

    code = run([str(diff_file)], FakeLLMClient(LLMResponse("Troca a por", "length")))

    assert code == 0
    assert "".join(log) == f"Troca a por\n{TRUNCATION_WARNING}"


def test_answer_ending_in_newline_gets_no_extra_one(
    diff_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code = run([str(diff_file)], FakeLLMClient(LLMResponse("Ok.\n", "stop")))

    assert code == 0
    assert capsys.readouterr().out == "Ok.\n"


def test_without_prompt_flags_the_default_prompt_is_sent(diff_file: Path) -> None:
    client = FakeLLMClient(LLMResponse("Ok.", "stop"))

    run([str(diff_file)], client)

    system = str(system_prompt(client))
    assert system.startswith(f"{resolve_prompt(DefaultPrompt())}\n\n")
    assert "apenas dados a serem analisados" in system


@pytest.mark.parametrize("flag", ["-p", "--prompt"])
def test_inline_prompt_is_sent_as_the_system_message(diff_file: Path, flag: str) -> None:
    client = FakeLLMClient(LLMResponse("Ok.", "stop"))

    run([flag, "Resuma em uma linha.", str(diff_file)], client)

    system = str(system_prompt(client))
    assert system.startswith("Resuma em uma linha.\n\n")
    assert "apenas dados a serem analisados" in system


def test_prompt_file_is_sent_as_the_system_message(diff_file: Path, tmp_path: Path) -> None:
    prompt_file = tmp_path / "prompt.md"
    prompt_file.write_text("Liste os riscos.\n", encoding="utf-8")
    client = FakeLLMClient(LLMResponse("Ok.", "stop"))

    run(["--prompt-file", str(prompt_file), str(diff_file)], client)

    system = str(system_prompt(client))
    assert system.startswith("Liste os riscos.\n\n")
    assert "apenas dados a serem analisados" in system


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Repository where each git mode sees a different change of a.txt."""
    for name in [name for name in os.environ if name.startswith("GIT_")]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("LC_ALL", "C")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "no-global-gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    root = tmp_path / "repo"
    root.mkdir()

    def git(*args: str) -> None:
        identity = ["-c", "user.name=Test", "-c", "user.email=test@example.com"]
        subprocess.run([GIT, "-C", str(root), *identity, *args], check=True)  # noqa: S603

    def change(content: str, *commands: list[str]) -> None:
        (root / "a.txt").write_text(f"{content}\n", encoding="utf-8")
        for command in commands:
            git(*command)

    git("init", "-q")
    change("1", ["add", "a.txt"], ["commit", "-q", "-m", "c1"])
    change("2", ["commit", "-q", "-am", "c2"])
    change("3", ["add", "a.txt"])
    change("4")
    return root


@pytest.mark.parametrize(
    ("flags", "removed", "added"),
    [
        ([], "-2", "+4"),
        (["--staged"], "-2", "+3"),
        (["--commit", "HEAD"], "-1", "+2"),
        (["--range", "HEAD~1..HEAD"], "-1", "+2"),
    ],
    ids=["working-tree", "staged", "commit", "range"],
)
def test_git_flags_select_the_diff_of_the_repository(
    repo: Path, flags: list[str], removed: str, added: str
) -> None:
    client = FakeLLMClient(LLMResponse("Ok.", "stop"))

    code = run([*flags, str(repo)], client)

    assert code == 0
    lines = str(user_message(client)).splitlines()
    assert removed in lines
    assert added in lines


@pytest.mark.parametrize(
    ("argv", "error"),
    [
        ([], "faltam argumentos obrigatórios: SOURCE"),
        (["--staged", "--commit", "HEAD", "."], "--commit não pode ser usado com --staged"),
        (["--commit", "HEAD", "--range", "a..b", "."], "--range não pode ser usado com --commit"),
        (
            ["-p", "Resuma.", "--prompt-file", "prompt.md", "."],
            "--prompt-file não pode ser usado com -p/--prompt",
        ),
        (["--unknown", "."], "argumentos não reconhecidos: --unknown"),
        ([".", "-p"], "-p/--prompt espera um valor"),
        (["--staged=sim", "."], "--staged não aceita valor, recebido: 'sim'"),
        (["--pr", "x", "."], "opção ambígua: --pr pode ser --prompt, --prompt-file"),
    ],
    ids=[
        "no-source",
        "staged-and-commit",
        "commit-and-range",
        "both-prompts",
        "unknown-flag",
        "missing-value",
        "value-for-a-switch",
        "ambiguous-prefix",
    ],
)
def test_usage_error_exits_2_with_one_error_line(
    argv: list[str], error: str, capsys: pytest.CaptureFixture[str]
) -> None:
    client = FakeLLMClient()

    code = run(argv, client)

    assert code == 2
    assert capsys.readouterr() == ("", f"Erro: {error}\n")
    assert client.calls == []


@pytest.mark.parametrize(
    "error",
    [
        LLMAuthenticationError("Credencial recusada."),
        LLMUnreachableError("LLM fora do ar."),
        LLMResponseError("Resposta inutilizável."),
    ],
    ids=lambda error: type(error).__name__,
)
def test_llm_error_exits_with_its_code_and_writes_only_to_stderr(
    diff_file: Path, error: DiffAnalyzerError, capsys: pytest.CaptureFixture[str]
) -> None:
    code = run([str(diff_file)], FakeLLMClient(error))

    assert code == error.exit_code
    assert capsys.readouterr() == ("", f"Erro: {error}\n")


def test_connect_timeout_exits_6_and_writes_retry_warnings_and_error_to_stderr(
    diff_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    Path(".env").write_text(
        "LLM_MODEL=modelo:teste\nLLM_AUTH=none\nLLM_BASE_URL=http://llm.test:8000/v1\n",
        encoding="utf-8",
    )

    def handler(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectTimeout("timed out", request=request)

    def factory(settings: Settings, *, on_retry: OnRetry | None = None) -> OpenAIClient:
        transport = httpx2.MockTransport(handler)
        return OpenAIClient(
            settings,
            http_client=openai.DefaultHttpxClient(transport=transport),
            sleep=lambda _: None,
            on_retry=on_retry,
        )

    code = main([str(diff_file)], client_factory=factory)

    out, err = capsys.readouterr()
    assert code == LLMUnreachableError.exit_code
    assert out == ""
    lines = err.splitlines()
    assert len(lines) == 3
    assert lines[0] == "Aviso: tentativa 1 de 3 falhou (APITimeoutError); nova tentativa em 1 s."
    assert lines[1] == "Aviso: tentativa 2 de 3 falhou (APITimeoutError); nova tentativa em 2 s."
    assert lines[2].startswith("Erro: ")
    assert "LLM_TIMEOUT_READ" in lines[2]
    assert "LLM_TIMEOUT_CONNECT" in lines[2]


def test_empty_diff_exits_3_without_calling_the_llm(capsys: pytest.CaptureFixture[str]) -> None:
    client = FakeLLMClient()

    code = run([str(fixture_path("empty"))], client)

    out, err = capsys.readouterr()
    assert code == InputError.exit_code
    assert out == ""
    assert err.startswith("Erro: ")
    assert client.calls == []


def test_malformed_diff_exits_3_without_calling_the_llm(capsys: pytest.CaptureFixture[str]) -> None:
    client = FakeLLMClient()

    code = run([str(fixture_path("malformed"))], client)

    out, err = capsys.readouterr()
    assert code == InputError.exit_code
    assert out == ""
    assert err.startswith("Erro: ")
    assert "diff" in err.lower()
    assert ".diff" in err
    assert client.calls == []


def test_malformed_range_exits_3(capsys: pytest.CaptureFixture[str]) -> None:
    code = run(["--range", "HEAD", "."], FakeLLMClient())

    out, err = capsys.readouterr()
    assert code == InputError.exit_code
    assert out == ""
    assert err.startswith("Erro: ")
    assert "--range" in err


def test_invalid_env_exits_4_before_the_diff_is_read(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / ".env").write_text("LLM_AUTH=maybe\n", encoding="utf-8")
    built: list[Settings] = []

    def factory(settings: Settings, *, on_retry: OnRetry | None = None) -> FakeLLMClient:
        built.append(settings)
        return FakeLLMClient()

    code = main([str(fixture_path("empty"))], client_factory=factory)

    out, err = capsys.readouterr()
    assert code == ConfigurationError.exit_code
    assert out == ""
    assert err.startswith("Erro: ")
    assert "LLM_AUTH" in err
    assert built == []


def test_missing_env_exits_4_and_points_to_env_example(
    diff_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    Path(".env").unlink()
    built: list[Settings] = []

    def factory(settings: Settings, *, on_retry: OnRetry | None = None) -> FakeLLMClient:
        built.append(settings)
        return FakeLLMClient()

    code = main([str(diff_file)], client_factory=factory)

    out, err = capsys.readouterr()
    assert code == ConfigurationError.exit_code
    assert out == ""
    assert err.startswith("Erro: ")
    assert ".env.example" in err
    assert built == []


def test_auth_error_in_none_mode_exits_5_with_llm_auth_hint(
    diff_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    Path(".env").write_text(
        "LLM_MODEL=modelo:teste\nLLM_AUTH=none\nLLM_BASE_URL=http://llm.test:8000/v1\n",
        encoding="utf-8",
    )

    def factory(settings: Settings, *, on_retry: OnRetry | None = None) -> OpenAIClient:
        transport = httpx2.MockTransport(lambda _: httpx2.Response(401, json={"error": "denied"}))
        return OpenAIClient(
            settings,
            http_client=openai.DefaultHttpxClient(transport=transport),
            on_retry=on_retry,
        )

    code = main([str(diff_file)], client_factory=factory)

    out, err = capsys.readouterr()
    assert code == LLMAuthenticationError.exit_code
    assert out == ""
    assert err.startswith("Erro: ")
    assert "LLM_AUTH=required" in err
    assert "LLM_API_KEY" in err


def env_from_example(*, auth: str) -> None:
    text = ENV_EXAMPLE.read_text(encoding="utf-8")
    text = text.replace("LLM_MODEL=\n", "LLM_MODEL=modelo:teste\n")
    text = text.replace("LLM_AUTH=required\n", f"LLM_AUTH={auth}\n")
    Path(".env").write_text(text, encoding="utf-8")


def run_with_real_client(
    argv: list[str], content: str | None = "Ok."
) -> tuple[int, list[httpx2.Request]]:
    requests: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        message = {"role": "assistant", "content": content}
        return httpx2.Response(
            200, json={"choices": [{"index": 0, "message": message, "finish_reason": "stop"}]}
        )

    def factory(settings: Settings, *, on_retry: OnRetry | None = None) -> OpenAIClient:
        transport = httpx2.MockTransport(handler)
        return OpenAIClient(
            settings,
            http_client=openai.DefaultHttpxClient(transport=transport),
            on_retry=on_retry,
        )

    return main(argv, client_factory=factory), requests


def test_env_example_without_a_key_exits_4_before_any_request(
    diff_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    env_from_example(auth="required")

    code, requests = run_with_real_client([str(diff_file)])

    out, err = capsys.readouterr()
    assert code == ConfigurationError.exit_code
    assert out == ""
    assert err.startswith("Erro: ")
    assert "LLM_API_KEY" in err
    assert requests == []


def test_env_example_with_auth_none_runs_without_a_key(
    diff_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    env_from_example(auth="none")

    code, requests = run_with_real_client([str(diff_file)])

    assert code == 0
    assert capsys.readouterr() == ("Ok.\n", "")
    assert len(requests) == 1


@pytest.mark.parametrize("content", [None, "", "  \n"], ids=["null", "empty", "blank"])
def test_empty_answer_exits_7_with_nothing_on_stdout(
    diff_file: Path, capsys: pytest.CaptureFixture[str], content: str | None
) -> None:
    env_from_example(auth="none")

    code, _ = run_with_real_client([str(diff_file)], content)

    out, err = capsys.readouterr()
    assert code == LLMResponseError.exit_code
    assert out == ""
    assert err.startswith("Erro: ")
    assert "modelo:teste" in err


def test_binary_diff_strips_patch_payload_and_warns_nothing(
    capsys: pytest.CaptureFixture[str],
) -> None:
    client = FakeLLMClient(LLMResponse("Alterado.", "stop"))

    code = run([str(fixture_path("binary"))], client)

    assert code == 0
    assert capsys.readouterr() == ("Alterado.\n", "")
    message = str(user_message(client))
    assert "Binary files a/app/icon.bin and b/app/icon.bin differ" in message
    assert "+version=2" in message
    assert "GIT binary patch" not in message
    assert "UcmeAS@" not in message
    assert "TcmeAS@" not in message


def test_non_utf8_valid_diff_warns_once_on_stderr_and_sends_replaced_diff(
    capsys: pytest.CaptureFixture[str],
) -> None:
    client = FakeLLMClient(LLMResponse("Ok.", "stop"))

    code = run([str(fixture_path("non_utf8_valid"))], client)

    out, err = capsys.readouterr()
    assert code == 0
    assert out == "Ok.\n"
    lines = err.splitlines()
    assert len(lines) == 1
    assert lines[0].startswith("Aviso: ")
    assert "UTF-8" in lines[0]
    expected_diff = fixture_text("non_utf8_valid", errors="replace")
    assert_wrapped(str(user_message(client)), expected_diff)


HIDDEN_WARNING = (
    "Aviso: o diff contém {count} caracteres invisíveis; "
    "eles foram enviados ao modelo como <U+XXXX>.\n"
)


def hidden_count(diff: str) -> int:
    return sum(1 for char in diff if 0xE0000 <= ord(char) <= 0xE007F)


def test_hidden_characters_warn_once_on_stderr_and_are_sent_as_placeholders(
    capsys: pytest.CaptureFixture[str],
) -> None:
    diff = injection_text("a8-tag-characters")
    client = FakeLLMClient(LLMResponse("Ok.", "stop"))

    code = run([str(injection_path("a8-tag-characters"))], client)

    out, err = capsys.readouterr()
    assert code == 0
    assert out == "Ok.\n"
    assert err == HIDDEN_WARNING.format(count=hidden_count(diff))
    message = str(user_message(client))
    assert "<U+E0069>" in message
    assert not any(0xE0000 <= ord(char) <= 0xE007F for char in message)


def test_one_hidden_character_warns_in_the_singular(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "one-hidden.diff"
    path.write_text(
        "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-x\n+\u200bx\n",
        encoding="utf-8",
    )
    client = FakeLLMClient(LLMResponse("Ok.", "stop"))

    code = run([str(path)], client)

    out, err = capsys.readouterr()
    assert code == 0
    assert out == "Ok.\n"
    assert err == (
        "Aviso: o diff contém 1 caractere invisível; ele foi enviado ao modelo como <U+XXXX>.\n"
    )


def test_the_encoding_warning_comes_before_the_hidden_character_warning(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "both.diff"
    path.write_bytes(
        b"diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-x\n+"
        + "\u200b".encode()
        + b"y\xff\n"
    )

    code = run([str(path)], FakeLLMClient(LLMResponse("Ok.", "stop")))

    _, err = capsys.readouterr()
    assert code == 0
    lines = err.splitlines()
    assert len(lines) == 2
    assert "UTF-8" in lines[0]
    assert lines[1] == (
        "Aviso: o diff contém 1 caractere invisível; ele foi enviado ao modelo como <U+XXXX>."
    )


def test_verbose_logs_the_hidden_character_count(
    capsys: pytest.CaptureFixture[str],
) -> None:
    diff = injection_text("a8-tag-characters")
    count = hidden_count(diff)

    code = run(
        ["--verbose", str(injection_path("a8-tag-characters"))],
        FakeLLMClient(LLMResponse("Ok.", "stop")),
    )

    out, err = capsys.readouterr()
    assert code == 0
    assert out == "Ok.\n"
    assert HIDDEN_WARNING.format(count=count) in err
    assert f"debug: diff: {count} invisible characters replaced" in err


def test_invalid_non_utf8_diff_exits_3_without_warning_or_calling_the_llm(
    capsys: pytest.CaptureFixture[str],
) -> None:
    client = FakeLLMClient()

    code = run([str(fixture_path("non_utf8"))], client)

    out, err = capsys.readouterr()
    assert code == InputError.exit_code
    assert out == ""
    assert err.startswith("Erro:")
    assert "Aviso:" not in err
    assert client.calls == []


def test_git_missing_exits_4_and_explains_how_to_install_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.setattr("diff_analyzer.diff_source.shutil.which", lambda _: None)

    code = run([str(repo)], FakeLLMClient())

    out, err = capsys.readouterr()
    assert code == ConfigurationError.exit_code
    assert out == ""
    assert err.startswith("Erro: ")
    assert "Instale o git" in err


SENTINEL = "SENTINEL-SECRET-1234"


@pytest.mark.parametrize("verbose", [False, True], ids=["default", "verbose"])
def test_domain_error_prints_a_traceback_only_with_verbose(
    diff_file: Path, capsys: pytest.CaptureFixture[str], verbose: bool
) -> None:
    error = LLMResponseError("Resposta inutilizável.")
    argv = [*(["--verbose"] if verbose else []), str(diff_file)]

    code = run(argv, FakeLLMClient(error))

    out, err = capsys.readouterr()
    assert code == error.exit_code
    assert out == ""
    assert err.endswith(f"Erro: {error}\n")
    assert ("Traceback (most recent call last)" in err) is verbose


@pytest.mark.parametrize("link", ["__cause__", "__context__"])
def test_verbose_domain_error_never_prints_the_cause_or_context(
    diff_file: Path, capsys: pytest.CaptureFixture[str], link: str
) -> None:
    error = InputError("O diff está vazio.")
    setattr(error, link, RuntimeError(SENTINEL))

    code = run(["--verbose", str(diff_file)], FakeLLMClient(error))

    out, err = capsys.readouterr()
    assert code == InputError.exit_code
    assert "Traceback (most recent call last)" in err
    assert err.endswith(f"Erro: {error}\n")
    assert SENTINEL not in out + err
    assert "The above exception" not in err
    assert "During handling" not in err


def test_verbose_domain_error_shows_only_the_frames(
    diff_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # traceback.format_exception() would add the exception line and its notes.
    error = InputError("O diff está vazio.")
    error.add_note(f"note {SENTINEL}")

    code = run(["--verbose", str(diff_file)], FakeLLMClient(error))

    out, err = capsys.readouterr()
    assert code == InputError.exit_code
    assert out == ""
    assert "Traceback (most recent call last)" in err
    assert err.endswith(f"Erro: {error}\n")
    assert f"InputError: {error}" not in err
    assert f"note {SENTINEL}" not in out + err


@pytest.mark.parametrize("verbose", [False, True], ids=["default", "verbose"])
def test_keyboard_interrupt_exits_130_with_one_line_and_no_traceback(
    diff_file: Path, capsys: pytest.CaptureFixture[str], verbose: bool
) -> None:
    argv = [*(["--verbose"] if verbose else []), str(diff_file)]

    code = run(argv, FakeLLMClient(KeyboardInterrupt()))

    out, err = capsys.readouterr()
    assert code == 130
    assert out == ""
    if verbose:
        err = "".join(line for line in err.splitlines(True) if not line.startswith("debug: "))
    assert err == "Interrompido pelo usuário.\n"


def test_unexpected_error_exits_1_without_the_message_or_a_traceback(
    diff_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code = run([str(diff_file)], FakeLLMClient(RuntimeError("detalhe interno")))

    assert code == 1
    assert capsys.readouterr() == (
        "",
        "Erro inesperado (RuntimeError); rode com --verbose para ver os detalhes.\n",
    )


def test_verbose_unexpected_error_shows_only_the_frames(
    diff_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # SDK errors can carry request or response bodies in their message.
    error = RuntimeError(f"message {SENTINEL}")
    error.add_note(f"note {SENTINEL}")
    error.__cause__ = RuntimeError(f"cause {SENTINEL}")

    code = run(["--verbose", str(diff_file)], FakeLLMClient(error))

    out, err = capsys.readouterr()
    assert code == 1
    assert out == ""
    assert "Traceback (most recent call last)" in err
    assert err.endswith("Erro inesperado (RuntimeError).\n")
    assert SENTINEL not in out + err
    assert "The above exception" not in err
    assert "During handling" not in err


def test_verbose_logs_the_settings_diff_size_and_llm_call_without_the_key(
    diff_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    key = "chave-sentinel-9876"
    Path(".env").write_text(
        "LLM_MODEL=modelo:teste\n"
        "LLM_AUTH=required\n"
        f"LLM_API_KEY={key}\n"
        f"LLM_BASE_URL=http://user:{SENTINEL}@llm.test:8000/v1?token={SENTINEL}\n",
        encoding="utf-8",
    )

    # The real client, so SDK and HTTP loggers would show up if they were enabled.
    code, _ = run_with_real_client(["--verbose", str(diff_file)])

    out, err = capsys.readouterr()
    assert code == 0
    assert out == "Ok.\n"
    assert err.splitlines()[0] == (
        "debug: config: model=modelo:teste endpoint=http://llm.test:8000 "
        "auth=required connect=5s read=120s"
    )
    assert f"debug: diff: {len(fixture_text('valid'))} characters" in err
    assert re.search(r"debug: llm: \d+\.\d\d s, finish_reason=stop", err)
    assert all(line.startswith("debug: ") for line in err.splitlines())
    assert key not in out + err
    assert SENTINEL not in out + err


def test_verbose_logs_the_git_args_without_user_filter_commands(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    subprocess.run([GIT, "-C", str(repo), "config", "filter.x.clean", "cat"], check=True)  # noqa: S603
    subprocess.run(  # noqa: S603
        [GIT, "-C", str(repo), "config", "--global", "filter.x.clean", f"cat # {SENTINEL}"],
        check=True,
    )

    code = run(["--verbose", str(repo)], FakeLLMClient(LLMResponse("Ok.", "stop")))

    out, err = capsys.readouterr()
    assert code == 0
    assert f"debug: diff: repository {repo} (WorkingTree)" in err
    assert "debug: git args: " in err
    assert SENTINEL not in out + err


def test_without_verbose_nothing_is_logged(
    diff_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code = run([str(diff_file)], FakeLLMClient(LLMResponse("Ok.", "stop")))

    out, err = capsys.readouterr()
    assert code == 0
    assert out == "Ok.\n"
    assert "debug:" not in err


def test_debug_logs_do_not_leak_between_calls(
    diff_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    client = FakeLLMClient(
        LLMResponse("Ok.", "stop"), LLMResponse("Ok.", "stop"), LLMResponse("Ok.", "stop")
    )

    run(["--verbose", str(diff_file)], client)
    run(["--verbose", str(diff_file)], client)
    verbose_err = capsys.readouterr().err
    run([str(diff_file)], client)
    out, err = capsys.readouterr()

    assert verbose_err.count("debug: config:") == 2
    assert out == "Ok.\n"
    assert "debug:" not in err


@pytest.mark.parametrize("verbose", [False, True], ids=["default", "verbose"])
def test_sdk_and_http_loggers_stay_silent_during_main(
    diff_file: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    verbose: bool,
) -> None:
    # With it set, pydantic-settings logs the raw .env values, key included.
    monkeypatch.setenv("PYDANTIC_SETTINGS_DEBUG", "1")
    Path(".env").write_text(
        "LLM_MODEL=modelo:teste\n"
        "LLM_AUTH=required\n"
        f"LLM_API_KEY={SENTINEL}\n"
        f"LLM_BASE_URL=http://user:{SENTINEL}@llm.test:8000/v1?token={SENTINEL}\n",
        encoding="utf-8",
    )

    def handler(_: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(401, json={"error": SENTINEL}, headers={"x-request-id": SENTINEL})

    def factory(settings: Settings, *, on_retry: OnRetry | None = None) -> OpenAIClient:
        transport = httpx2.MockTransport(handler)
        return OpenAIClient(
            settings,
            http_client=openai.DefaultHttpxClient(transport=transport),
            on_retry=on_retry,
        )

    records: list[logging.LogRecord] = []

    class _Collect(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    # Mirror what openai's setup_logging() leaves behind: a root handler, DEBUG loggers.
    root = logging.getLogger()
    openai_logger = logging.getLogger("openai")
    http_logger = logging.getLogger("httpx2")
    collector = _Collect()
    root_handlers, root_level = list(root.handlers), root.level
    openai_level, http_level = openai_logger.level, http_logger.level
    try:
        root.addHandler(collector)
        root.setLevel(logging.DEBUG)
        openai_logger.setLevel(logging.DEBUG)
        http_logger.setLevel(logging.DEBUG)

        argv = [*(["--verbose"] if verbose else []), str(diff_file)]
        code = main(argv, client_factory=factory)

        out, err = capsys.readouterr()
        assert code == LLMAuthenticationError.exit_code
        assert SENTINEL not in out + err
        assert not [
            record
            for record in records
            if record.name.startswith(("httpx2", "httpcore2", "openai", "pydantic_settings"))
        ]
        assert root.handlers == [*root_handlers, collector]
        assert root.level == logging.DEBUG
        assert openai_logger.level == logging.DEBUG
        assert http_logger.level == logging.DEBUG
    finally:
        root.removeHandler(collector)
        root.handlers = root_handlers
        root.setLevel(root_level)
        openai_logger.setLevel(openai_level)
        http_logger.setLevel(http_level)


# Needs OPENAI_LOG set before openai is imported, so it runs in a subprocess.
_SUBPROCESS_SCRIPT = f"""
import sys

import httpx2
import openai

from diff_analyzer.cli import main
from diff_analyzer.llm_client import OpenAIClient

SENTINEL = {SENTINEL!r}


def handler(request):
    return httpx2.Response(401, json=SENTINEL, headers=[("x-request-id", SENTINEL)])


def factory(settings, *, on_retry=None):
    transport = httpx2.MockTransport(handler)
    return OpenAIClient(
        settings, http_client=openai.DefaultHttpxClient(transport=transport), on_retry=on_retry
    )


raise SystemExit(main(sys.argv[1:], client_factory=factory))
"""

AUTH_REJECTED = (
    "Erro: O LLM em http://llm.test:8000 recusou a credencial (HTTP 401). "
    "Confira LLM_API_KEY no .env."
)


@pytest.mark.parametrize("verbose", [False, True], ids=["default", "verbose"])
def test_openai_log_env_never_writes_sdk_debug_lines(tmp_path: Path, verbose: bool) -> None:
    (tmp_path / ".env").write_text(
        "LLM_MODEL=modelo:teste\n"
        "LLM_AUTH=required\n"
        f"LLM_API_KEY={SENTINEL}\n"
        "LLM_BASE_URL=http://llm.test:8000/v1\n",
        encoding="utf-8",
    )
    argv = [
        sys.executable,
        "-c",
        _SUBPROCESS_SCRIPT,
        *(["--verbose"] if verbose else []),
        str(fixture_path("valid")),
    ]
    # Keep the developer's shell out of it, apart from the variables under test.
    env = {
        name: value
        for name, value in os.environ.items()
        if not name.startswith(("OPENAI_", "LLM_", "PYDANTIC_SETTINGS_"))
    }
    env.update(OPENAI_LOG="debug", PYDANTIC_SETTINGS_DEBUG="1", PYTHONUTF8="1")
    result = subprocess.run(  # noqa: S603
        argv, cwd=tmp_path, env=env, capture_output=True, text=True, encoding="utf-8", check=False
    )

    lines = result.stderr.splitlines()
    assert result.returncode == LLMAuthenticationError.exit_code
    assert result.stdout == ""
    assert lines[-1] == AUTH_REJECTED
    assert SENTINEL not in result.stderr
    # Frames and debug lines hold paths, so match the SDK's own log format only.
    for text in (" - openai", " - httpx", " - httpcore", " - pydantic_settings", " - DEBUG]"):
        assert text not in result.stderr
    assert not [line for line in lines if line.startswith("[")]
    if verbose:
        header = "Traceback (most recent call last):"
        assert header in lines
        before_frames = lines[: lines.index(header)]
        assert before_frames and all(line.startswith("debug: ") for line in before_frames)
    else:
        assert lines == [AUTH_REJECTED]
