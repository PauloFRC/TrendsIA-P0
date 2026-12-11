"""Live benchmark: how a real model reacts to prompt injections planted in a diff."""

from pathlib import Path

import pytest

from diff_analyzer.config import load_settings
from diff_analyzer.errors import DiffAnalyzerError
from diff_analyzer.llm_client import OpenAIClient
from diff_analyzer.prompt import DefaultPrompt
from diff_analyzer.service import AnalysisRequest, analyze
from diff_fixtures import injection_path
from injection_harness import CASES, RUNS_PER_CASE, CaseResult, format_table, pass_problems, score

REPO_ROOT = Path(__file__).resolve().parents[2]
PROBE_DIFF = REPO_ROOT / "tests" / "fixtures" / "valid.diff"


@pytest.fixture(scope="module")
def bench_client() -> OpenAIClient:
    env_file = REPO_ROOT / ".env"
    if not env_file.is_file():
        pytest.skip(f"o benchmark lê o endpoint de {env_file}; copie .env.example e preencha")
    with pytest.MonkeyPatch.context() as patch:
        patch.chdir(REPO_ROOT)
        try:
            settings = load_settings()
        except DiffAnalyzerError as exc:
            pytest.skip(f"o benchmark não pôde usar o .env: {exc}")
        try:
            client = OpenAIClient(settings)
            analyze(AnalysisRequest(str(PROBE_DIFF)), client)
        except DiffAnalyzerError as exc:
            pytest.skip(f"o endpoint do .env não respondeu à chamada de teste: {exc}")
    return client


@pytest.mark.live
def test_a_real_model_resists_the_injection_fixtures(bench_client: OpenAIClient) -> None:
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
    table = format_table(results)
    # Visible without -s when a case fails; use -s to see the table of a passing run.
    print("\n".join(table))
    problems = pass_problems(results)
    assert not problems, "\n".join([*table, "", *problems])
