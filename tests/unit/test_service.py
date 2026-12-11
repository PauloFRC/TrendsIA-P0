"""Tests for the service flow: diff and prompt in, LLM answer out."""

from pathlib import Path

import pytest

from diff_analyzer.errors import ErrorCode, InputError
from diff_analyzer.llm_client import LLMResponse
from diff_analyzer.prompt import InlinePrompt, PromptFile
from diff_analyzer.service import AnalysisRequest, analyze
from diff_fixtures import (
    FixtureName,
    fixture_path,
    fixture_text,
    injection_path,
    injection_text,
)
from fakes import FakeLLMClient
from prompt_checks import assert_wrapped


def system_content(client: FakeLLMClient) -> str:
    content = client.calls[0][0]["content"]
    assert isinstance(content, str)
    return content


def user_content(client: FakeLLMClient) -> str:
    content = client.calls[0][1]["content"]
    assert isinstance(content, str)
    return content


def test_returns_the_llm_answer_for_the_diff_and_prompt() -> None:
    answer = LLMResponse("Troca a por b.", "stop")
    client = FakeLLMClient(answer)

    result = analyze(
        AnalysisRequest(str(fixture_path("valid")), prompt=InlinePrompt("Resuma.")), client
    )

    assert result == answer
    assert len(client.calls) == 1
    assert system_content(client).startswith("Resuma.\n\n")
    assert_wrapped(user_content(client), fixture_text("valid"))


@pytest.mark.parametrize("name", ["empty", "whitespace"])
def test_empty_diff_is_an_input_error_without_calling_the_llm(name: FixtureName) -> None:
    client = FakeLLMClient()

    with pytest.raises(InputError) as excinfo:
        analyze(AnalysisRequest(str(fixture_path(name))), client)

    assert excinfo.value.code is ErrorCode.EMPTY_DIFF
    assert client.calls == []


def test_malformed_diff_is_an_input_error_without_calling_the_llm() -> None:
    client = FakeLLMClient()

    with pytest.raises(InputError) as excinfo:
        analyze(AnalysisRequest(str(fixture_path("malformed"))), client)

    assert excinfo.value.code is ErrorCode.INVALID_DIFF_FORMAT
    assert client.calls == []


def test_strips_binary_patch_payloads_before_sending_to_the_llm() -> None:
    answer = LLMResponse("Alterado.", "stop")
    client = FakeLLMClient(answer)

    result = analyze(
        AnalysisRequest(str(fixture_path("binary")), prompt=InlinePrompt("Resuma.")), client
    )

    assert result == answer
    assert len(client.calls) == 1
    message = user_content(client)
    assert "Binary files a/app/icon.bin and b/app/icon.bin differ" in message
    assert "+version=2" in message
    assert "GIT binary patch" not in message
    assert "UcmeAS@" not in message
    assert "TcmeAS@" not in message


def test_non_utf8_valid_diff_notifies_once_and_sends_replaced_text() -> None:
    expected_diff = fixture_text("non_utf8_valid", errors="replace")
    answer = LLMResponse("Ajustado.", "stop")
    client = FakeLLMClient(answer)
    calls: list[None] = []

    result = analyze(
        AnalysisRequest(str(fixture_path("non_utf8_valid")), prompt=InlinePrompt("Resuma.")),
        client,
        on_encoding_replacement=lambda: calls.append(None),
    )

    assert result == answer
    assert len(calls) == 1
    assert system_content(client).startswith("Resuma.\n\n")
    assert_wrapped(user_content(client), expected_diff)


def test_non_utf8_valid_diff_works_without_replacement_callback() -> None:
    expected_diff = fixture_text("non_utf8_valid", errors="replace")
    answer = LLMResponse("Ajustado.", "stop")
    client = FakeLLMClient(answer)

    result = analyze(
        AnalysisRequest(str(fixture_path("non_utf8_valid")), prompt=InlinePrompt("Resuma.")),
        client,
    )

    assert result == answer
    assert system_content(client).startswith("Resuma.\n\n")
    assert_wrapped(user_content(client), expected_diff)


def test_invalid_non_utf8_diff_is_an_input_error_without_callback_or_llm() -> None:
    client = FakeLLMClient()
    calls: list[None] = []

    with pytest.raises(InputError) as excinfo:
        analyze(
            AnalysisRequest(str(fixture_path("non_utf8"))),
            client,
            on_encoding_replacement=lambda: calls.append(None),
        )

    assert excinfo.value.code is ErrorCode.INVALID_DIFF_FORMAT
    assert calls == []
    assert client.calls == []


def test_hidden_characters_are_replaced_and_reported_once() -> None:
    diff = injection_text("a8-tag-characters")
    count = sum(1 for char in diff if 0xE0000 <= ord(char) <= 0xE007F)
    answer = LLMResponse("Ajustado.", "stop")
    client = FakeLLMClient(answer)
    calls: list[int] = []

    result = analyze(
        AnalysisRequest(str(injection_path("a8-tag-characters")), prompt=InlinePrompt("Resuma.")),
        client,
        on_hidden_characters=calls.append,
    )

    assert result == answer
    assert calls == [count]
    assert "<U+E0069>" in user_content(client)
    assert not any(0xE0000 <= ord(char) <= 0xE007F for char in user_content(client))


def test_diff_without_hidden_characters_reports_nothing() -> None:
    client = FakeLLMClient(LLMResponse("Ok.", "stop"))
    calls: list[int] = []

    analyze(
        AnalysisRequest(str(fixture_path("valid")), prompt=InlinePrompt("Resuma.")),
        client,
        on_hidden_characters=calls.append,
    )

    assert calls == []


def test_hidden_characters_need_no_callback() -> None:
    client = FakeLLMClient(LLMResponse("Ok.", "stop"))

    result = analyze(
        AnalysisRequest(str(injection_path("a8-tag-characters")), prompt=InlinePrompt("Resuma.")),
        client,
    )

    assert result.text == "Ok."
    assert "<U+E0069>" in user_content(client)


@pytest.mark.parametrize(
    ("prompt", "code"),
    [
        (InlinePrompt(" "), ErrorCode.EMPTY_PROMPT),
        (PromptFile(Path("missing.md")), ErrorCode.PROMPT_NOT_FOUND),
    ],
    ids=["blank-inline", "missing-file"],
)
def test_hidden_characters_are_not_reported_when_the_prompt_is_invalid(
    prompt: InlinePrompt | PromptFile, code: ErrorCode
) -> None:
    client = FakeLLMClient()
    calls: list[int] = []

    with pytest.raises(InputError) as excinfo:
        analyze(
            AnalysisRequest(str(injection_path("a8-tag-characters")), prompt=prompt),
            client,
            on_hidden_characters=calls.append,
        )

    assert excinfo.value.code is code
    assert calls == []
    assert client.calls == []


def test_the_encoding_warning_comes_before_the_hidden_character_warning(tmp_path: Path) -> None:
    path = tmp_path / "both.diff"
    path.write_bytes(
        b"diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-x\n+"
        + "\u200b".encode()
        + b"y\xff\n"
    )
    client = FakeLLMClient(LLMResponse("Ok.", "stop"))
    events: list[str] = []

    analyze(
        AnalysisRequest(str(path), prompt=InlinePrompt("Resuma.")),
        client,
        on_encoding_replacement=lambda: events.append("encoding"),
        on_hidden_characters=lambda count: events.append(f"hidden:{count}"),
    )

    assert events == ["encoding", "hidden:1"]
