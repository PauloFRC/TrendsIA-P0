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
