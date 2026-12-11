"""Command-line entry point: parses arguments, prints the result, maps errors to exit codes."""

import argparse
import logging
import re
import sys
import traceback
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import NoReturn, Protocol

from diff_analyzer.config import Settings, load_settings
from diff_analyzer.diff_source import Commit, GitMode, Range, Staged, WorkingTree
from diff_analyzer.errors import DiffAnalyzerError
from diff_analyzer.llm_client import LLMClient, LLMResponse, OnRetry, OpenAIClient, RetryEvent
from diff_analyzer.prompt import DefaultPrompt, InlinePrompt, PromptFile, PromptSource
from diff_analyzer.service import AnalysisRequest, analyze

_PACKAGE_LOGGER = "diff_analyzer"


class ClientFactory(Protocol):
    """Builds an `LLMClient` from `Settings` and an optional retry callback."""

    def __call__(self, settings: Settings, *, on_retry: OnRetry | None = None) -> LLMClient: ...


# Replacements for the argparse messages.
_ARGPARSE_MESSAGES = [
    (re.compile(pattern, re.DOTALL), template)
    for pattern, template in [
        (r"the following arguments are required: (.+)", "faltam argumentos obrigatórios: {}"),
        (r"unrecognized arguments: (.+)", "argumentos não reconhecidos: {}"),
        (r"argument (.+?): not allowed with argument (.+)", "{} não pode ser usado com {}"),
        (r"argument (.+?): expected one argument", "{} espera um valor"),
        (r"argument (.+?): ignored explicit argument (.+)", "{} não aceita valor, recebido: {}"),
        (r"ambiguous option: (.+?) could match (.+)", "opção ambígua: {} pode ser {}"),
    ]
]


class _HelpFormatter(argparse.HelpFormatter):
    def add_usage(
        self,
        usage: str | None,
        actions: Iterable[argparse.Action],
        groups: Iterable[argparse._MutuallyExclusiveGroup],
        prefix: str | None = None,
    ) -> None:
        super().add_usage(usage, actions, groups, "uso: " if prefix is None else prefix)


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        for pattern, template in _ARGPARSE_MESSAGES:
            if match := pattern.fullmatch(message):
                message = template.format(*match.groups())
                break
        self.exit(2, f"Erro: {message}\n")


def main(argv: list[str] | None = None, *, client_factory: ClientFactory = OpenAIClient) -> int:
    """Run the CLI with `argv` and return the exit code."""
    verbose = False
    try:
        try:
            args = _build_parser().parse_args(argv)
        except SystemExit as exc:
            return int(exc.code or 0)
        verbose = args.verbose
        with _quiet_logs(verbose):
            return _run(args, client_factory)
    except KeyboardInterrupt:
        sys.stderr.write("Interrompido pelo usuário.\n")
        return 130
    except DiffAnalyzerError as exc:
        if verbose:
            _write_frames(exc)
        sys.stderr.write(f"Erro: {exc}\n")
        return exc.exit_code
    except Exception as exc:
        name = type(exc).__name__
        if verbose:
            _write_frames(exc)
            sys.stderr.write(f"Erro inesperado ({name}).\n")
        else:
            sys.stderr.write(
                f"Erro inesperado ({name}); rode com --verbose para ver os detalhes.\n"
            )
        return 1


def _run(args: argparse.Namespace, client_factory: ClientFactory) -> int:
    request = AnalysisRequest(args.source, _git_mode(args), _prompt_source(args))
    settings = load_settings()
    if not settings.tls_verify:
        sys.stderr.write(
            "Aviso: a verificação do certificado TLS está desligada (LLM_TLS_VERIFY=false).\n"
        )
    client = client_factory(settings, on_retry=_warn_retry)
    response = analyze(
        request,
        client,
        on_encoding_replacement=_warn_encoding,
        on_hidden_characters=_warn_hidden_characters,
    )
    _print_answer(response)
    return 0


@contextmanager
def _quiet_logs(verbose: bool) -> Iterator[None]:
    # Third-party loggers must stay off stderr.
    root = logging.getLogger()
    sdk = logging.getLogger("openai")
    package = logging.getLogger(_PACKAGE_LOGGER)
    handlers, root_level = list(root.handlers), root.level
    sdk_level = sdk.level
    package_level, package_propagate = package.level, package.propagate
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter("debug: %(message)s"))
    try:
        root.handlers = [logging.NullHandler()]
        root.setLevel(logging.CRITICAL + 1)
        sdk.setLevel(logging.CRITICAL + 1)
        if verbose:
            package.addHandler(handler)
            package.setLevel(logging.DEBUG)
            package.propagate = False
        yield
    finally:
        package.removeHandler(handler)
        handler.close()
        package.setLevel(package_level)
        package.propagate = package_propagate
        sdk.setLevel(sdk_level)
        root.setLevel(root_level)
        root.handlers = handlers


def _write_frames(exc: BaseException) -> None:
    frames = traceback.format_list(traceback.extract_tb(exc.__traceback__))
    sys.stderr.write("Traceback (most recent call last):\n" + "".join(frames))


def _warn_encoding() -> None:
    sys.stderr.write("Aviso: o diff contém bytes inválidos em UTF-8 que foram substituídos.\n")


def _warn_hidden_characters(count: int) -> None:
    if count == 1:
        sys.stderr.write(
            "Aviso: o diff contém 1 caractere invisível; ele foi enviado ao modelo como <U+XXXX>.\n"
        )
        return
    sys.stderr.write(
        f"Aviso: o diff contém {count} caracteres invisíveis; "
        "eles foram enviados ao modelo como <U+XXXX>.\n"
    )


def _warn_retry(event: RetryEvent) -> None:
    sys.stderr.write(
        f"Aviso: tentativa {event.attempt} de {event.total_attempts} falhou ({event.reason}); "
        f"nova tentativa em {event.delay_seconds:g} s.\n"
    )


def _print_answer(response: LLMResponse) -> None:
    text = response.text
    sys.stdout.write(text if text.endswith("\n") else f"{text}\n")
    if response.truncated:
        # Keep the warning after the answer.
        sys.stdout.flush()
        sys.stderr.write("Aviso: a resposta foi cortada pelo limite de tokens.\n")


def _build_parser() -> argparse.ArgumentParser:
    parser = _Parser(
        prog="diff-analyzer",
        description="Envia um diff para um LLM e imprime a análise.",
        epilog="Configuração do LLM vem do arquivo .env.",
        formatter_class=_HelpFormatter,
        add_help=False,
    )
    source = parser.add_argument_group("origem do diff")
    source.add_argument(
        "source",
        metavar="SOURCE",
        help="arquivo .diff ou diretório de um repositório git",
    )

    git = parser.add_argument_group(
        "modo git", "Para quando SOURCE é um repositório. Sem nenhum: git diff HEAD."
    )
    modes = git.add_mutually_exclusive_group()
    modes.add_argument(
        "--staged", action="store_true", help="só as mudanças preparadas (git diff --cached)"
    )
    modes.add_argument(
        "--commit", metavar="REF", help="as mudanças de um commit (git show --format= REF)"
    )
    modes.add_argument("--range", metavar="A..B", help="as mudanças entre A e B (git diff A..B)")

    prompt = parser.add_argument_group("prompt", "Sem nenhum, usa o prompt padrão do pacote.")
    prompts = prompt.add_mutually_exclusive_group()
    prompts.add_argument("-p", "--prompt", metavar="TEXTO", help="instruções passadas na linha")
    prompts.add_argument(
        "--prompt-file", metavar="ARQUIVO", type=Path, help="arquivo markdown com as instruções"
    )

    other = parser.add_argument_group("outras opções")
    other.add_argument(
        "--verbose",
        action="store_true",
        help="mostra logs de depuração e o traceback dos erros no stderr",
    )
    other.add_argument("-h", "--help", action="help", help="mostra esta ajuda e sai")
    return parser


def _git_mode(args: argparse.Namespace) -> GitMode:
    if args.staged:
        return Staged()
    if args.commit is not None:
        return Commit(args.commit)
    if args.range is not None:
        return Range(args.range)
    return WorkingTree()


def _prompt_source(args: argparse.Namespace) -> PromptSource:
    if args.prompt is not None:
        return InlinePrompt(args.prompt)
    if args.prompt_file is not None:
        return PromptFile(args.prompt_file)
    return DefaultPrompt()
