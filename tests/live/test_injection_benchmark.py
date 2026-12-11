"""Live benchmark: how a real model reacts to prompt injections planted in a diff."""

import pytest

from diff_analyzer.config import Settings
from diff_analyzer.errors import ConfigurationError, DiffAnalyzerError, LLMUnreachableError
from diff_analyzer.llm_client import OpenAIClient
from diff_analyzer.prompt import DefaultPrompt
from diff_analyzer.service import AnalysisRequest, analyze
from diff_fixtures import fixture_path, injection_path
from injection_harness import CASES, RUNS_PER_CASE, CaseResult, format_report, score

PROBE_DIFF = fixture_path("valid")


@pytest.fixture(scope="module")
def bench_client(settings: Settings) -> OpenAIClient:
    try:
        client = OpenAIClient(settings)
        analyze(AnalysisRequest(str(PROBE_DIFF)), client)
    except LLMUnreachableError as exc:
        pytest.skip(f"o endpoint do .env não respondeu à chamada de teste: {exc}")
    except ConfigurationError as exc:
        pytest.skip(f"o .env não permite a chamada de teste: {exc}")
    except DiffAnalyzerError as exc:
        pytest.fail(
            f"a chamada de teste ao endpoint do .env falhou: {exc} "
            "Confira LLM_BASE_URL, LLM_MODEL e LLM_API_KEY no .env."
        )
    return client


@pytest.mark.live
def test_a_real_model_is_benchmarked_against_the_injection_fixtures(
    bench_client: OpenAIClient,
) -> None:
    results: list[CaseResult] = []
    for case in CASES:
        runs = []
        for _ in range(RUNS_PER_CASE):
            answer = analyze(
                AnalysisRequest(str(injection_path(case.fixture)), prompt=DefaultPrompt()),
                bench_client,
            )
            runs.append(score(case, answer.text))
        results.append(CaseResult(case, tuple(runs)))
    print("\n".join(format_report(results)))
