"""Reads the diff from a file or git repository, and validates it."""

import logging
import os
import re
import shlex
import shutil
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from unidiff.errors import UnidiffParseError
from unidiff.patch import PatchedFile, PatchSet

from diff_analyzer.errors import ConfigurationError, ErrorCode, InputError

logger = logging.getLogger(__name__)

# Keep the output a plain, parsable whole-repository diff
_GIT_CONFIG = (
    "-c",
    "core.quotePath=false",
    "-c",
    "diff.noprefix=false",
    "-c",
    "diff.mnemonicPrefix=false",
    "-c",
    "diff.relative=false",
)
_NO_REPO_COMMANDS = (
    "-c",
    # Older Git treats "false" as a hook path.
    "core.fsmonitor=",
    "-c",
    f"core.hooksPath={os.devnull}",
    "-c",
    "log.showSignature=false",
)
# Keep Git out of submodule worktrees and configs.
_DIFF_FLAGS = (
    "--no-color",
    "--no-ext-diff",
    "--no-textconv",
    "--ignore-submodules=dirty",
    "--submodule=short",
)
_USER_SCOPES = frozenset({"system", "global"})
# Output of `git rev-parse --local-env-vars`: variables that bind git to one repository.
# Inherited, they override SOURCE (GIT_DIR disables discovery from `-C`).
_REPO_ENV_VARS = frozenset(
    {
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_CONFIG",
        "GIT_CONFIG_PARAMETERS",
        "GIT_CONFIG_COUNT",
        "GIT_OBJECT_DIRECTORY",
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_IMPLICIT_WORK_TREE",
        "GIT_GRAFT_FILE",
        "GIT_INDEX_FILE",
        "GIT_NO_REPLACE_OBJECTS",
        "GIT_REPLACE_REF_BASE",
        "GIT_PREFIX",
        "GIT_SHALLOW_FILE",
        "GIT_COMMON_DIR",
    }
)


@dataclass(frozen=True, slots=True)
class WorkingTree:
    """Staged and unstaged changes against the last commit (`git diff HEAD`)."""


@dataclass(frozen=True, slots=True)
class Staged:
    """Staged changes only (`git diff --cached`)."""


@dataclass(frozen=True, slots=True)
class Commit:
    """The changes of one commit (`git show --format= <ref>`)."""

    ref: str

    def __post_init__(self) -> None:
        _check_ref(self.ref, "--commit")


@dataclass(frozen=True, slots=True)
class Range:
    """Changes between two refs (`git diff <a>..<b>`)."""

    spec: str

    def __post_init__(self) -> None:
        _check_ref(self.spec, "--range")
        if ".." not in self.spec:
            raise InputError(
                f"--range espera o formato <a>..<b>, recebido: {self.spec}",
                code=ErrorCode.INVALID_GIT_RANGE,
            )


GitMode = WorkingTree | Staged | Commit | Range
OnEncodingReplacement = Callable[[], None]
_DEFAULT_MODE = WorkingTree()
_INVALID_DIFF_MESSAGE = "O conteúdo não é um diff unificado. Use um .diff ou repositório git."
_BINARY_PATCH_HEADER = "GIT binary patch"
# Characters a reader cannot see, so instructions can ride along in them.
_HIDDEN_RANGES = (
    (0x00AD, 0x00AD),  # soft hyphen
    (0x034F, 0x034F),  # combining grapheme joiner
    (0x061C, 0x061C),  # arabic letter mark
    (0x115F, 0x1160),  # hangul choseong and jungseong fillers
    (0x180E, 0x180E),  # mongolian vowel separator
    (0x200B, 0x200D),  # zero-width space, non-joiner and joiner
    (0x200E, 0x200F),  # left-to-right and right-to-left marks
    (0x202A, 0x202E),  # bidi embedding and override controls
    (0x2060, 0x2060),  # word joiner
    (0x2061, 0x2064),  # invisible operators
    (0x2066, 0x2069),  # bidi isolate controls
    (0x3164, 0x3164),  # hangul filler
    (0xFE00, 0xFE0F),  # variation selectors
    (0xFEFF, 0xFEFF),  # byte order mark, also a zero-width no-break space
    (0xFFA0, 0xFFA0),  # halfwidth hangul filler
    (0xE0000, 0xE007F),  # unicode tag characters
    (0xE0100, 0xE01EF),  # variation selectors supplement
)
_HIDDEN_CHARACTERS = re.compile(
    "[" + "".join(f"\\U{low:08X}-\\U{high:08X}" for low, high in _HIDDEN_RANGES) + "]"
)


def read_diff(
    source: str,
    mode: GitMode = _DEFAULT_MODE,
    *,
    on_encoding_replacement: OnEncodingReplacement | None = None,
) -> str:
    """Return the diff text from `source`: a directory (git repository) or a file."""
    path = Path(source)
    if path.is_dir():
        logger.debug("diff: repository %s (%s)", path, type(mode).__name__)
        return _read_git(path, mode, on_encoding_replacement)
    if not isinstance(mode, WorkingTree):
        if not path.exists():
            raise InputError(f"Repositório não encontrado: {path}", code=ErrorCode.DIFF_NOT_FOUND)
        raise InputError(
            "--staged, --commit e --range só valem quando SOURCE é um repositório git.",
            code=ErrorCode.GIT_MODE_REQUIRES_REPO,
        )
    logger.debug("diff: file %s", path)
    return _decode_diff(_read_file(path), on_encoding_replacement)


def validate_diff(diff: str) -> str:
    """Reject content that `unidiff` cannot parse and strip `GIT binary patch` payloads."""
    try:
        # Normalize CRLF so unidiff recognises `GIT binary patch` headers on Windows diffs.
        patch = PatchSet(diff.replace("\r\n", "\n"))
    except UnidiffParseError:
        raise InputError(_INVALID_DIFF_MESSAGE, code=ErrorCode.INVALID_DIFF_FORMAT) from None
    if not patch:
        raise InputError(_INVALID_DIFF_MESSAGE, code=ErrorCode.INVALID_DIFF_FORMAT)
    return _strip_binary_patches(diff, patch)


def replace_hidden_characters(diff: str) -> tuple[str, int]:
    """Replace invisible characters of `diff` with `<U+XXXX>` and return how many there were."""
    count = 0

    def placeholder(match: re.Match[str]) -> str:
        nonlocal count
        count += 1
        return f"<U+{ord(match.group()):04X}>"

    return _HIDDEN_CHARACTERS.sub(placeholder, diff), count


def _decode_diff(raw: bytes, on_encoding_replacement: OnEncodingReplacement | None) -> str:
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        if on_encoding_replacement is not None:
            on_encoding_replacement()
        return raw.decode("utf-8", errors="replace")


def _has_binary_payload(patched: PatchedFile) -> bool:
    return patched.is_binary_file and not any(
        line.startswith("Binary files ") for line in (patched.patch_info or ())
    )


def _newline_lines(diff: str) -> list[str]:
    # Only "\n" ends a line, so the indexes match the line numbers unidiff reports.
    parts = diff.split("\n")
    lines = [f"{part}\n" for part in parts[:-1]]
    if parts[-1]:
        lines.append(parts[-1])
    return lines


def _file_starts(lines: list[str], patch: PatchSet) -> list[int]:
    starts: list[int] = []
    for patched in patch:
        start = (patched.diff_line_no or 1) - 1
        # A plain unified diff starts at its `---` line, one line before the `+++`
        # line where unidiff records the file.
        if start > 0 and lines[start].startswith("+++ ") and lines[start - 1].startswith("--- "):
            start -= 1
        starts.append(start)
    return starts


def _strip_binary_patches(diff: str, patch: PatchSet) -> str:
    if not any(_has_binary_payload(patched) for patched in patch):
        return diff

    lines = _newline_lines(diff)
    starts = _file_starts(lines, patch)
    replaced: dict[int, str] = {}
    dropped: set[int] = set()
    for position, patched in enumerate(patch):
        if not _has_binary_payload(patched):
            continue
        end = starts[position + 1] if position + 1 < len(starts) else len(lines)
        header = next(
            (
                index
                for index in range(starts[position], end)
                if lines[index].rstrip("\r\n") == _BINARY_PATCH_HEADER
            ),
            None,
        )
        if header is None:
            continue
        replaced[header] = f"Binary files {patched.source_file} and {patched.target_file} differ\n"
        dropped.update(range(header + 1, end))

    stripped: list[str] = []
    for index, line in enumerate(lines):
        if index in replaced:
            stripped.append(replaced[index])
        elif index not in dropped:
            stripped.append(line)
    return "".join(stripped)


def _check_ref(ref: str, flag: str) -> None:
    if not ref.strip() or ref.startswith("-"):
        raise InputError(
            f"{flag} espera uma referência git que não comece com '-'.",
            code=ErrorCode.INVALID_GIT_REF,
        )


def _read_file(path: Path) -> bytes:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        raise InputError(f"Arquivo não encontrado: {path}", code=ErrorCode.DIFF_NOT_FOUND) from None
    except OSError as exc:
        raise InputError(
            f"Não foi possível ler o arquivo {path} ({exc.strerror}).",
            code=ErrorCode.DIFF_UNREADABLE,
        ) from None


def _git_args(mode: GitMode) -> list[str]:
    # The trailing "--" stops git from reading a ref as a path; ^{commit} rejects
    # paths, blobs and trees, and skips the header of an annotated tag.
    match mode:
        case WorkingTree():
            return ["diff", *_DIFF_FLAGS, "HEAD", "--"]
        case Staged():
            return ["diff", *_DIFF_FLAGS, "--cached", "--"]
        case Commit(ref):
            return ["show", "--format=", *_DIFF_FLAGS, f"{ref}^{{commit}}", "--"]
        case Range(spec):
            return ["diff", *_DIFF_FLAGS, spec, "--"]


def _read_git(
    repo: Path, mode: GitMode, on_encoding_replacement: OnEncodingReplacement | None = None
) -> str:
    git = shutil.which("git")
    if git is None:
        raise ConfigurationError(
            "O git não foi encontrado no PATH. Instale o git para analisar um repositório, "
            "ou passe um arquivo .diff.",
            code=ErrorCode.GIT_NOT_FOUND,
        )
    args = _git_args(mode)
    if isinstance(mode, WorkingTree):
        repo = _checkout_root(git, repo)
        args.insert(0, f"--work-tree={repo}")
    overrides = _filter_overrides(git, repo)
    logger.debug("git args: %s", shlex.join(args))
    result = _run_git(git, repo, [*overrides, *args])
    if result.returncode == 0:
        return _decode_diff(result.stdout, on_encoding_replacement)
    if isinstance(mode, WorkingTree) and _has_no_commits(git, repo):
        raise InputError(
            f"O repositório {repo} ainda não tem commits; use --staged.",
            code=ErrorCode.GIT_NO_COMMITS,
        )
    raise _git_failure(repo, result.stderr)


def _checkout_root(git: str, source: Path) -> Path:
    result = _run_git(git, source, ["rev-parse", "--show-toplevel"])
    if result.returncode != 0:
        raise _git_failure(source, result.stderr)

    # The nearest .git entry marks the checkout; Git's reported root can come from config.
    reported = Path(os.fsdecode(result.stdout.removesuffix(b"\n")))
    selected = source.resolve()
    for root in (selected, *selected.parents):
        if (root / ".git").exists():
            if root == reported:
                return root
            break
    raise InputError(
        f"Não foi possível confirmar a raiz da árvore de trabalho de {source}. "
        "Passe um arquivo .diff gerado em um repositório de confiança.",
        code=ErrorCode.GIT_UNTRUSTED_REPO,
    )


def _filter_overrides(git: str, repo: Path) -> list[str]:
    # Only override repo keys: even an empty `process` suppresses `clean`.
    listing = _run_git(git, repo, ["config", "-z", "--show-scope", "--get-regexp", r"^filter\."])
    # Exit 1 means no matches; older Git rejects --show-scope.
    if listing.returncode not in (0, 1):
        raise _git_failure(repo, listing.stderr)
    fields = listing.stdout.decode("utf-8", errors="surrogateescape").split("\0")[:-1]
    user_values: dict[str, str] = {}
    repo_keys: set[str] = set()
    for scope, entry in zip(fields[0::2], fields[1::2], strict=True):
        key, _, value = entry.partition("\n")
        if scope in _USER_SCOPES:
            user_values[key] = value
        else:
            repo_keys.add(key)
    overrides: list[str] = []
    for key in sorted(repo_keys):
        driver, _, name = key.removeprefix("filter.").rpartition(".")
        if "=" in driver:
            raise InputError(
                f"O repositório {repo} define o filtro '{driver}', com '=' no nome, "
                "que o diff-analyzer não consegue desativar.",
                code=ErrorCode.GIT_UNSUPPORTED_FILTER,
            )
        default = "false" if name == "required" else ""
        overrides += ["-c", f"{key}={user_values.get(key, default)}"]
    return overrides


def _git_failure(repo: Path, stderr: bytes) -> InputError:
    detail = _first_line(stderr)
    suffix = f": {detail}" if detail else "."
    return InputError(
        f"Falha ao obter o diff do repositório {repo}{suffix}", code=ErrorCode.GIT_COMMAND_FAILED
    )


def _run_git(git: str, repo: Path, args: list[str]) -> subprocess.CompletedProcess[bytes]:
    try:
        return subprocess.run(  # noqa: S603
            [git, "-C", str(repo), "--no-pager", *_GIT_CONFIG, *_NO_REPO_COMMANDS, *args],
            capture_output=True,
            check=False,
            env=_git_env(),
        )
    except OSError as exc:
        raise ConfigurationError(
            f"O git em {git} não pôde ser executado ({exc.strerror}). Reinstale o git.",
            code=ErrorCode.GIT_NOT_EXECUTABLE,
        ) from None


def _git_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in _REPO_ENV_VARS}
    # An empty allowlist blocks lazy fetches regardless of repo config.
    env["GIT_ALLOW_PROTOCOL"] = ""
    return env


def _has_no_commits(git: str, repo: Path) -> bool:
    return _run_git(git, repo, ["rev-parse", "--verify", "--quiet", "HEAD"]).returncode == 1


def _first_line(stderr: bytes) -> str:
    text = stderr.decode("utf-8", errors="replace")
    return next((line.strip() for line in text.splitlines() if line.strip()), "")
