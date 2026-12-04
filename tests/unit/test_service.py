"""Tests for the service flow: diff and prompt in, LLM answer out."""

import pytest

from diff_analyzer.errors import ErrorCode, InputError
from diff_analyzer.llm_client import LLMResponse
from diff_analyzer.prompt import InlinePrompt
from diff_analyzer.service import AnalysisRequest, analyze
from diff_fixtures import FixtureName, fixture_path, fixture_text
from fakes import FakeLLMClient


def test_returns_the_llm_answer_for_the_diff_and_prompt() -> None:
    answer = LLMResponse("Troca a por b.", "stop")
    client = FakeLLMClient(answer)

    result = analyze(
        AnalysisRequest(str(fixture_path("valid")), prompt=InlinePrompt("Resuma.")), client
    )

    assert result == answer
    assert client.calls == [
        [
            {"role": "system", "content": "Resuma."},
            {"role": "user", "content": f"<diff>\n{fixture_text('valid')}</diff>"},
        ]
    ]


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
    user_content = client.calls[0][1]["content"]
    assert isinstance(user_content, str)
    assert "Binary files a/app/icon.bin and b/app/icon.bin differ" in user_content
    assert "+version=2" in user_content
    assert "GIT binary patch" not in user_content
    assert "UcmeAS@" not in user_content
    assert "TcmeAS@" not in user_content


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
    assert client.calls == [
        [
            {"role": "system", "content": "Resuma."},
            {"role": "user", "content": f"<diff>\n{expected_diff}</diff>"},
        ]
    ]


def test_non_utf8_valid_diff_works_without_replacement_callback() -> None:
    expected_diff = fixture_text("non_utf8_valid", errors="replace")
    answer = LLMResponse("Ajustado.", "stop")
    client = FakeLLMClient(answer)

    result = analyze(
        AnalysisRequest(str(fixture_path("non_utf8_valid")), prompt=InlinePrompt("Resuma.")),
        client,
    )

    assert result == answer
    assert client.calls == [
        [
            {"role": "system", "content": "Resuma."},
            {"role": "user", "content": f"<diff>\n{expected_diff}</diff>"},
        ]
    ]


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
