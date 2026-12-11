"""Runs the flow: read diff, validate, build prompt, call the LLM."""

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from diff_analyzer.diff_source import (
    GitMode,
    OnEncodingReplacement,
    WorkingTree,
    read_diff,
    replace_hidden_characters,
    validate_diff,
)
from diff_analyzer.errors import ErrorCode, InputError
from diff_analyzer.llm_client import LLMClient, LLMResponse
from diff_analyzer.prompt import DefaultPrompt, PromptSource, build_messages, resolve_prompt

logger = logging.getLogger(__name__)

OnHiddenCharacters = Callable[[int], None]


@dataclass(frozen=True, slots=True)
class AnalysisRequest:
    source: str
    mode: GitMode = field(default_factory=WorkingTree)
    prompt: PromptSource = field(default_factory=DefaultPrompt)


def analyze(
    request: AnalysisRequest,
    client: LLMClient,
    *,
    on_encoding_replacement: OnEncodingReplacement | None = None,
    on_hidden_characters: OnHiddenCharacters | None = None,
) -> LLMResponse:
    """Send the diff and prompt of `request` to `client` and return its answer."""
    replaced = False

    def _mark_replaced() -> None:
        nonlocal replaced
        replaced = True

    diff = read_diff(request.source, request.mode, on_encoding_replacement=_mark_replaced)
    if not diff.strip():
        raise InputError("O diff está vazio; não há nada para analisar.", code=ErrorCode.EMPTY_DIFF)
    diff = validate_diff(diff)
    logger.debug("diff: %d characters, %d bytes", len(diff), len(diff.encode("utf-8")))
    diff, hidden = replace_hidden_characters(diff)
    prompt = resolve_prompt(request.prompt)
    if replaced and on_encoding_replacement is not None:
        on_encoding_replacement()
    if hidden:
        logger.debug("diff: %d invisible characters replaced", hidden)
        if on_hidden_characters is not None:
            on_hidden_characters(hidden)
    started = time.monotonic()
    response = client.complete(build_messages(prompt, diff))
    logger.debug(
        "llm: %.2f s, finish_reason=%s", time.monotonic() - started, response.finish_reason
    )
    return response
