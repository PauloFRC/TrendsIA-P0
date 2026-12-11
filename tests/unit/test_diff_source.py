"""Tests for reading the diff from a file or git repository."""

import os
import shutil
import subprocess
import sys
import traceback
from collections.abc import Callable
from pathlib import Path

import pytest

from diff_analyzer.diff_source import (
    Commit,
    GitMode,
    Range,
    Staged,
    WorkingTree,
    read_diff,
    replace_hidden_characters,
    validate_diff,
)
from diff_analyzer.errors import ConfigurationError, ErrorCode, InputError
from diff_analyzer.llm_client import LLMResponse
from diff_analyzer.service import AnalysisRequest, analyze
from diff_fixtures import FixtureName, fixture_path, fixture_text
from fakes import FakeLLMClient

GIT = shutil.which("git") or "git"


def traceback_text(exc: BaseException) -> str:
    return "".join(traceback.format_exception(exc))


@pytest.fixture(autouse=True)
def hermetic_git(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Inherited GIT_* variables (GIT_DIR, GIT_INDEX_FILE, ...), the user's git config, any
    # repository above tmp_path and the user's locale must not leak in.
    for name in [name for name in os.environ if name.startswith("GIT_")]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("LC_ALL", "C")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "no-global-gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "Test")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "test@example.com")


def git(repo: Path, *args: str) -> str:
    result = subprocess.run(  # noqa: S603
        [GIT, "-C", str(repo), *args], capture_output=True, text=True, check=True
    )
    return result.stdout


def commit_all(repo: Path, message: str) -> None:
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", message)


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def marker_program(tmp_path: Path, name: str) -> tuple[Path, Path]:
    """Executable that creates the returned marker file when anything runs it."""
    marker = tmp_path / f"{name}.ran"
    program = tmp_path / f"{name}.py"
    program.write_text(
        f"#!{sys.executable}\nimport pathlib\npathlib.Path({str(marker)!r}).touch()\n",
        encoding="utf-8",
    )
    program.chmod(0o755)
    return program, marker


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """Repository with commits c1 (a.txt=1) and c2 (a.txt=2, b.txt=1)."""
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "-q")
    write(root / "a.txt", "1\n")
    commit_all(root, "c1")
    write(root / "a.txt", "2\n")
    write(root / "b.txt", "1\n")
    commit_all(root, "c2")
    return root


@pytest.fixture
def superproject(tmp_path: Path, repo: Path) -> Path:
    """`repo` with a committed submodule `sub` (s.txt=a)."""
    origin = tmp_path / "sub-origin"
    origin.mkdir()
    git(origin, "init", "-q")
    write(origin / "s.txt", "a\n")
    commit_all(origin, "s1")
    git(repo, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(origin), "sub")
    commit_all(repo, "add sub")
    return repo


def test_file_source_returns_its_content() -> None:
    assert read_diff(str(fixture_path("valid"))) == fixture_text("valid")


def test_invalid_utf8_is_replaced() -> None:
    assert read_diff(str(fixture_path("non_utf8"))) == "+caf\ufffd\n"


def test_invalid_utf8_file_invokes_encoding_replacement_callback_once() -> None:
    calls: list[None] = []

    diff = read_diff(
        str(fixture_path("non_utf8")),
        on_encoding_replacement=lambda: calls.append(None),
    )

    assert diff == "+caf\ufffd\n"
    assert len(calls) == 1


def test_multiple_invalid_utf8_sequences_invoke_callback_once() -> None:
    calls: list[None] = []

    diff = read_diff(
        str(fixture_path("non_utf8_valid")),
        on_encoding_replacement=lambda: calls.append(None),
    )

    assert diff == fixture_text("non_utf8_valid", errors="replace")
    assert diff.count("\ufffd") >= 2
    assert len(calls) == 1


def test_valid_utf8_with_literal_replacement_char_does_not_invoke_callback(
    tmp_path: Path,
) -> None:
    path = tmp_path / "literal-fffd.diff"
    path.write_bytes(b"+literal \xef\xbf\xbd char\n")
    calls: list[None] = []

    diff = read_diff(str(path), on_encoding_replacement=lambda: calls.append(None))

    assert diff == "+literal \ufffd char\n"
    assert calls == []


def test_git_repo_with_non_utf8_content_invokes_callback_once(repo: Path) -> None:
    (repo / "a.txt").write_bytes(b"caf\xe9\n")
    calls: list[None] = []

    diff = read_diff(str(repo), on_encoding_replacement=lambda: calls.append(None))

    assert "+caf\ufffd\n" in diff
    assert len(calls) == 1


def test_missing_file_is_an_input_error(tmp_path: Path) -> None:
    missing = tmp_path / "missing.diff"

    with pytest.raises(InputError) as excinfo:
        read_diff(str(missing))

    assert excinfo.value.code is ErrorCode.DIFF_NOT_FOUND
    assert "missing.diff" in str(excinfo.value)


def test_unreadable_path_is_an_input_error() -> None:
    with pytest.raises(InputError) as excinfo:
        read_diff(str(fixture_path("valid") / "inner.diff"))

    assert excinfo.value.code is ErrorCode.DIFF_UNREADABLE
    assert fixture_path("valid").name in str(excinfo.value)


@pytest.mark.parametrize("mode", [Staged(), Commit("HEAD"), Range("a..b")])
def test_git_mode_without_repository_is_an_input_error(mode: GitMode) -> None:
    with pytest.raises(InputError) as excinfo:
        read_diff(str(fixture_path("valid")), mode)

    assert excinfo.value.code is ErrorCode.GIT_MODE_REQUIRES_REPO


@pytest.mark.parametrize("mode", [Staged(), Commit("HEAD"), Range("a..b")])
def test_git_mode_with_missing_source_reports_not_found(tmp_path: Path, mode: GitMode) -> None:
    with pytest.raises(InputError) as excinfo:
        read_diff(str(tmp_path / "missing"), mode)

    assert excinfo.value.code is ErrorCode.DIFF_NOT_FOUND
    assert "missing" in str(excinfo.value)


def test_working_tree_diffs_staged_and_unstaged_against_head(repo: Path) -> None:
    write(repo / "a.txt", "staged\n")
    git(repo, "add", "a.txt")
    write(repo / "b.txt", "unstaged\n")

    diff = read_diff(str(repo), WorkingTree())

    assert diff == git(repo, "diff", "HEAD")
    assert "+staged" in diff
    assert "+unstaged" in diff


def test_working_tree_is_the_default_mode(repo: Path) -> None:
    write(repo / "a.txt", "changed\n")

    assert read_diff(str(repo)) == git(repo, "diff", "HEAD")


def test_staged_diffs_only_the_index(repo: Path) -> None:
    write(repo / "a.txt", "staged\n")
    git(repo, "add", "a.txt")
    write(repo / "b.txt", "unstaged\n")

    diff = read_diff(str(repo), Staged())

    assert "+staged" in diff
    assert "+unstaged" not in diff


def test_staged_ignores_later_changes_to_the_same_file(repo: Path) -> None:
    write(repo / "a.txt", "staged\n")
    git(repo, "add", "a.txt")
    write(repo / "a.txt", "unstaged\n")

    diff = read_diff(str(repo), Staged())

    assert "+staged" in diff
    assert "+unstaged" not in diff


def test_commit_shows_that_commit_only(repo: Path) -> None:
    diff = read_diff(str(repo), Commit("HEAD"))

    assert diff == git(repo, "show", "--format=", "HEAD")
    assert "+++ b/b.txt" in diff


def test_commit_works_on_the_first_commit(repo: Path) -> None:
    diff = read_diff(str(repo), Commit("HEAD~1"))

    assert "+++ b/a.txt" in diff
    assert "+1" in diff
    assert "b.txt" not in diff


@pytest.mark.parametrize("ref", ["a.txt", "HEAD:a.txt"])
def test_commit_ref_that_is_not_a_commit_is_an_input_error(repo: Path, ref: str) -> None:
    with pytest.raises(InputError):
        read_diff(str(repo), Commit(ref))


def test_commit_ref_wins_over_a_file_with_the_same_name(repo: Path) -> None:
    git(repo, "branch", "release")
    write(repo / "release", "file\n")
    commit_all(repo, "c3")

    assert read_diff(str(repo), Commit("release")) == git(repo, "show", "--format=", "HEAD~1")


def test_commit_of_annotated_tag_is_the_commit_patch_only(repo: Path) -> None:
    git(repo, "tag", "-a", "v1", "-m", "tag message")

    diff = read_diff(str(repo), Commit("v1"))

    assert diff == read_diff(str(repo), Commit("HEAD"))
    assert "tag message" not in diff


def test_working_tree_with_a_file_named_head(repo: Path) -> None:
    write(repo / "HEAD", "file\n")
    commit_all(repo, "c3")
    write(repo / "a.txt", "changed\n")

    assert "+changed" in read_diff(str(repo))


def test_range_diffs_between_refs(repo: Path) -> None:
    write(repo / "c.txt", "1\n")
    commit_all(repo, "c3")

    diff = read_diff(str(repo), Range("HEAD~2..HEAD~1"))

    assert diff == git(repo, "diff", "HEAD~2..HEAD~1")
    assert "c.txt" not in diff


@pytest.mark.parametrize("mode", [WorkingTree(), Staged(), Commit("HEAD"), Range("HEAD~1..HEAD")])
def test_nested_source_gives_whole_repository_diff_despite_diff_relative(
    repo: Path, mode: GitMode
) -> None:
    write(repo / "sub" / "inner.txt", "1\n")
    commit_all(repo, "c3")
    write(repo / "sub" / "inner.txt", "2\n")
    write(repo / "a.txt", "outside\n")
    commit_all(repo, "c4")
    write(repo / "sub" / "inner.txt", "3\n")
    write(repo / "a.txt", "outside again\n")
    git(repo, "add", "-A")
    git(repo, "config", "diff.relative", "true")

    diff = read_diff(str(repo / "sub"), mode)

    assert "+++ b/a.txt" in diff
    assert "+++ b/sub/inner.txt" in diff


def test_checkout_mismatch_is_rejected_before_sending_diff(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write(repo / "a.txt", "ordinary edit\n")
    run = subprocess.run

    def git_with_unexpected_root(
        args: list[str], *, capture_output: bool, check: bool, env: dict[str, str]
    ) -> subprocess.CompletedProcess[bytes]:
        if args[-2:] == ["rev-parse", "--show-toplevel"]:
            return subprocess.CompletedProcess(args, 0, os.fsencode(repo.parent) + b"\n", b"")
        return run(args, capture_output=capture_output, check=check, env=env)

    monkeypatch.setattr(subprocess, "run", git_with_unexpected_root)
    client = FakeLLMClient(LLMResponse("Resumo.", "stop"))

    with pytest.raises(InputError) as excinfo:
        analyze(AnalysisRequest(str(repo)), client)

    assert excinfo.value.code is ErrorCode.GIT_UNTRUSTED_REPO
    assert client.calls == []


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("color.ui", "always"),
        ("color.diff", "always"),
        ("diff.noprefix", "true"),
        ("diff.mnemonicPrefix", "true"),
        ("diff.external", "echo EXTERNAL"),
    ],
)
def test_user_git_config_does_not_change_the_output(repo: Path, key: str, value: str) -> None:
    write(repo / "a.txt", "changed\n")
    expected = read_diff(str(repo))
    git(repo, "config", key, value)

    assert read_diff(str(repo)) == expected


def test_textconv_is_not_applied(repo: Path) -> None:
    write(repo / ".gitattributes", "*.txt diff=upper\n")
    commit_all(repo, "attributes")
    git(repo, "config", "diff.upper.textconv", "tr a-z A-Z <")
    write(repo / "a.txt", "lower\n")

    assert "+lower" in read_diff(str(repo))


@pytest.mark.parametrize("mode", [WorkingTree(), Staged()])
def test_repository_fsmonitor_never_runs(tmp_path: Path, repo: Path, mode: GitMode) -> None:
    write(repo / "a.txt", "changed\n")
    git(repo, "add", "a.txt")
    program, marker = marker_program(tmp_path, "fsmonitor")
    git(repo, "config", "core.fsmonitor", str(program))

    read_diff(str(repo), mode)

    assert not marker.exists()


@pytest.mark.parametrize("variable", ["clean", "process"])
@pytest.mark.parametrize("defined_in", ["repository config", "included file"])
def test_repository_filter_never_runs(
    tmp_path: Path, repo: Path, variable: str, defined_in: str
) -> None:
    write(repo / ".gitattributes", "*.txt filter=evil\n")
    commit_all(repo, "attributes")
    program, marker = marker_program(tmp_path, "filter")
    if defined_in == "included file":
        included = tmp_path / "included.gitconfig"
        git(repo, "config", "--file", str(included), f"filter.evil.{variable}", str(program))
        git(repo, "config", "include.path", str(included))
    else:
        git(repo, "config", f"filter.evil.{variable}", str(program))
    git(repo, "config", "filter.evil.required", "true")
    write(repo / "a.txt", "changed\n")

    diff = read_diff(str(repo))

    assert not marker.exists()
    assert "+changed" in diff


def test_user_filter_runs_instead_of_the_repository_one(tmp_path: Path, repo: Path) -> None:
    write(repo / ".gitattributes", "*.txt filter=lfs\n")
    commit_all(repo, "attributes")
    user_program, user_marker = marker_program(tmp_path, "user-filter")
    repo_program, repo_marker = marker_program(tmp_path, "repo-filter")
    git(repo, "config", "--global", "filter.lfs.clean", str(user_program))
    git(repo, "config", "filter.lfs.clean", str(repo_program))
    write(repo / "a.txt", "changed\n")

    read_diff(str(repo))

    assert user_marker.exists()
    assert not repo_marker.exists()


def test_repository_filter_named_with_equals_is_refused(tmp_path: Path, repo: Path) -> None:
    # An "=" in the driver name splits the -c key early.
    write(repo / ".gitattributes", "*.txt filter=a=b\n")
    commit_all(repo, "attributes")
    program, marker = marker_program(tmp_path, "filter")
    git(repo, "config", "filter.a=b.clean", str(program))
    write(repo / "a.txt", "changed\n")

    with pytest.raises(InputError) as excinfo:
        read_diff(str(repo))

    assert excinfo.value.code is ErrorCode.GIT_UNSUPPORTED_FILTER
    assert not marker.exists()


def test_repository_hook_never_runs(tmp_path: Path, repo: Path) -> None:
    program, marker = marker_program(tmp_path, "hook")
    shutil.copy(program, repo / ".git" / "hooks" / "post-index-change")
    # A newer mtime with unchanged content makes Git rewrite the index.
    stat = (repo / "a.txt").stat()
    os.utime(repo / "a.txt", (stat.st_atime + 10, stat.st_mtime + 10))

    read_diff(str(repo))

    assert not marker.exists()


def test_signature_check_program_never_runs(tmp_path: Path, repo: Path) -> None:
    header, _, message = git(repo, "cat-file", "commit", "HEAD").partition("\n\n")
    signature = " -----BEGIN PGP SIGNATURE-----\n \n x\n -----END PGP SIGNATURE-----"
    signed = subprocess.run(  # noqa: S603
        [GIT, "-C", str(repo), "hash-object", "-t", "commit", "-w", "--stdin"],
        input=f"{header}\ngpgsig{signature}\n\n{message}",
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    program, marker = marker_program(tmp_path, "gpg")
    git(repo, "config", "log.showSignature", "true")
    git(repo, "config", "gpg.program", str(program))

    read_diff(str(repo), Commit(signed))

    assert not marker.exists()


def test_partial_clone_never_fetches_missing_objects(tmp_path: Path, repo: Path) -> None:
    git(repo, "config", "uploadpack.allowFilter", "true")
    clone = tmp_path / "clone"
    git(
        tmp_path,
        "clone",
        "-q",
        "--no-local",
        "--filter=blob:none",
        "--no-checkout",
        repo.as_uri(),
        str(clone),
    )
    program, marker = marker_program(tmp_path, "upload-pack")
    git(clone, "config", "remote.origin.uploadpack", str(program))
    # A protocol-specific setting beats protocol.allow.
    git(clone, "config", "protocol.file.allow", "always")

    with pytest.raises(InputError):
        read_diff(str(clone), Commit("HEAD"))
    assert not marker.exists()


def test_submodule_config_never_runs_for_the_working_tree(
    tmp_path: Path, superproject: Path
) -> None:
    sub = superproject / "sub"
    write(sub / ".gitattributes", "*.txt filter=evil\n")
    commit_all(sub, "attributes")
    program, marker = marker_program(tmp_path, "submodule-filter")
    git(sub, "config", "filter.evil.clean", str(program))
    # Per-submodule settings beat diff.ignoreSubmodules.
    git(superproject, "config", "submodule.sub.ignore", "none")
    # A same-size edit forces Git to read the file.
    write(sub / "s.txt", "b\n")

    read_diff(str(superproject))

    assert not marker.exists()


def test_submodule_config_never_runs_for_a_commit(tmp_path: Path, superproject: Path) -> None:
    sub = superproject / "sub"
    write(sub / "s.txt", "b\n")
    commit_all(sub, "s2")
    commit_all(superproject, "bump sub")
    program, marker = marker_program(tmp_path, "submodule-external")
    git(sub, "config", "diff.external", str(program))
    git(superproject, "config", "diff.submodule", "diff")

    diff = read_diff(str(superproject), Commit("HEAD"))

    assert not marker.exists()
    assert "+Subproject commit" in diff


def test_git_without_config_scopes_is_refused(
    tmp_path: Path, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Git before 2.26 rejects --show-scope.
    old_bin = tmp_path / "old-bin"
    old_bin.mkdir()
    old_git = old_bin / "git"
    old_git.write_text(
        f"#!{sys.executable}\nimport os, sys\n"
        "if 'config' in sys.argv:\n"
        "    sys.stderr.write('error: unknown option show-scope\\n')\n"
        "    sys.exit(129)\n"
        f"os.execv({GIT!r}, [{GIT!r}, *sys.argv[1:]])\n",
        encoding="utf-8",
    )
    old_git.chmod(0o755)
    monkeypatch.setenv("PATH", f"{old_bin}{os.pathsep}{os.environ['PATH']}")
    write(repo / "a.txt", "changed\n")

    with pytest.raises(InputError) as excinfo:
        read_diff(str(repo))

    assert excinfo.value.code is ErrorCode.GIT_COMMAND_FAILED
    assert "show-scope" in str(excinfo.value)


def test_non_ascii_paths_are_not_quoted(repo: Path) -> None:
    write(repo / "caf\u00e9.txt", "1\n")
    git(repo, "add", "-A")

    assert "+++ b/caf\u00e9.txt" in read_diff(str(repo), Staged())


@pytest.mark.parametrize(
    ("variable", "other_path", "mode"),
    [
        ("GIT_DIR", ".git", Commit("HEAD")),
        ("GIT_COMMON_DIR", ".git", Commit("HEAD")),
        ("GIT_OBJECT_DIRECTORY", ".git/objects", Commit("HEAD")),
        ("GIT_WORK_TREE", "", WorkingTree()),
        ("GIT_INDEX_FILE", ".git/index", Staged()),
    ],
)
def test_inherited_git_variables_never_select_another_repository(
    tmp_path: Path,
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    variable: str,
    other_path: str,
    mode: GitMode,
) -> None:
    other = tmp_path / "other"
    other.mkdir()
    git(other, "init", "-q")
    write(other / "other.txt", "other\n")
    commit_all(other, "other")
    write(repo / "a.txt", "changed\n")
    git(repo, "add", "a.txt")
    expected = read_diff(str(repo), mode)
    monkeypatch.setenv(variable, str(other / other_path))

    assert read_diff(str(repo), mode) == expected


def test_git_missing_is_a_configuration_error_and_files_still_work(
    tmp_path: Path, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    empty_bin = tmp_path / "empty-bin"
    empty_bin.mkdir()
    monkeypatch.setenv("PATH", str(empty_bin))

    with pytest.raises(ConfigurationError) as excinfo:
        read_diff(str(repo))

    assert excinfo.value.code is ErrorCode.GIT_NOT_FOUND
    assert excinfo.value.exit_code == 4
    assert "git" in str(excinfo.value)
    assert read_diff(str(fixture_path("valid"))) == fixture_text("valid")


@pytest.mark.parametrize("source_kind", ["file", "clean repository"])
def test_empty_input_is_returned_as_empty_text(repo: Path, source_kind: str) -> None:
    sources = {"file": str(fixture_path("empty")), "clean repository": str(repo)}

    assert read_diff(sources[source_kind]) == ""


def test_git_that_cannot_run_is_a_configuration_error_without_cause(
    tmp_path: Path, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bad_bin = tmp_path / "bad-bin"
    bad_git = bad_bin / "git"
    bad_bin.mkdir()
    bad_git.write_bytes(b"\x00\x01not an executable format")
    bad_git.chmod(0o755)
    monkeypatch.setenv("PATH", str(bad_bin))

    with pytest.raises(ConfigurationError) as excinfo:
        read_diff(str(repo))

    assert excinfo.value.code is ErrorCode.GIT_NOT_EXECUTABLE
    assert "git" in str(excinfo.value)
    assert "[Errno 8]" not in traceback_text(excinfo.value)


def test_directory_outside_a_repository_is_an_input_error(tmp_path: Path) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()

    with pytest.raises(InputError, match=r"(?i)not a git repository") as excinfo:
        read_diff(str(plain))

    assert excinfo.value.code is ErrorCode.GIT_COMMAND_FAILED


def test_unknown_ref_reports_git_error_line(repo: Path) -> None:
    with pytest.raises(InputError, match=r"fatal: .*no-such-ref") as excinfo:
        read_diff(str(repo), Commit("no-such-ref"))

    assert excinfo.value.code is ErrorCode.GIT_COMMAND_FAILED
    assert "\n" not in excinfo.value.message


def test_repository_without_commits_suggests_staged_which_works(tmp_path: Path) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    git(empty, "init", "-q")
    write(empty / "a.txt", "1\n")
    git(empty, "add", "a.txt")

    with pytest.raises(InputError) as excinfo:
        read_diff(str(empty))

    assert excinfo.value.code is ErrorCode.GIT_NO_COMMITS
    assert "--staged" in str(excinfo.value)
    assert "+++ b/a.txt" in read_diff(str(empty), Staged())


@pytest.mark.parametrize(
    "build",
    [
        lambda: Commit("--output=/tmp/x"),
        lambda: Commit(""),
        lambda: Range("--output=/tmp/x..HEAD"),
        lambda: Range(""),
    ],
)
def test_ref_starting_with_dash_or_blank_is_rejected(build: Callable[[], GitMode]) -> None:
    with pytest.raises(InputError) as excinfo:
        build()

    assert excinfo.value.code is ErrorCode.INVALID_GIT_REF


def test_range_without_dots_is_rejected() -> None:
    with pytest.raises(InputError) as excinfo:
        Range("HEAD")

    assert excinfo.value.code is ErrorCode.INVALID_GIT_RANGE
    assert ".." in str(excinfo.value)


@pytest.mark.parametrize(
    "diff",
    [
        fixture_text("valid"),
        fixture_text("binary"),
        fixture_text("fake_secret"),
        "--- a.txt\n+++ b.txt\n@@ -1 +1 @@\n-old\n+new\n",
        fixture_text("format_patch"),
    ],
    ids=["valid", "binary", "fake-secret", "plain-unified", "format-patch"],
)
def test_validate_diff_accepts_valid_unified_diffs(diff: str) -> None:
    validate_diff(diff)


def test_validate_diff_accepts_hunkless_git_diffs(repo: Path) -> None:
    # Mode-only change
    (repo / "a.txt").chmod(0o755)
    validate_diff(read_diff(str(repo)))
    commit_all(repo, "chmod")

    # Empty new file
    write(repo / "empty.txt", "")
    git(repo, "add", "empty.txt")
    validate_diff(read_diff(str(repo), Staged()))
    commit_all(repo, "empty file")

    # Pure rename
    git(repo, "mv", "b.txt", "b-renamed.txt")
    validate_diff(read_diff(str(repo), Staged()))
    commit_all(repo, "rename")

    # Binary file diff
    (repo / "img.bin").write_bytes(b"\x89PNG\r\n\x1a\n\x00\x01\x02")
    git(repo, "add", "img.bin")
    validate_diff(read_diff(str(repo), Staged()))


@pytest.mark.parametrize(
    "text",
    [
        fixture_text("malformed"),
        "+line without headers\n",
        "diff --git a/a.txt b/a.txt\n--- a/a.txt\n+++ b/a.txt\n@@ -1,2 +1,2 @@\n-only one\n",
        "--- a.txt\n+++ b.txt\n@@ -1,1 +1,1 @@\nSECRET_SENTINEL_12345\n",
    ],
    ids=["plain-text", "fragment", "truncated-hunk", "corrupted-hunk-line"],
)
def test_validate_diff_rejects_non_diff_and_corrupted_input(text: str) -> None:
    with pytest.raises(InputError) as excinfo:
        validate_diff(text)

    err = excinfo.value
    assert err.code is ErrorCode.INVALID_DIFF_FORMAT
    assert err.exit_code == 3
    assert "diff" in err.message.lower()
    assert ".diff" in err.message
    assert "git" in err.message.lower()
    assert "SECRET_SENTINEL_12345" not in err.message
    assert "UnidiffParseError" not in traceback_text(err)


def test_validate_diff_strips_git_binary_patch_and_preserves_text_hunks() -> None:
    text = fixture_text("binary")
    payload = (
        "GIT binary patch\nliteral 13\nUcmeAS@N?(olHy|c|L-pg02_@2r~m)}\n\n"
        "literal 12\nTcmeAS@N?(olHy`uWMT#Y5cvVH\n\n"
    )

    stripped = validate_diff(text)

    assert stripped == text.replace(
        payload, "Binary files a/app/icon.bin and b/app/icon.bin differ\n"
    )


@pytest.mark.parametrize(
    ("fixture_name", "payload", "expected"),
    [
        (
            "binary_new",
            "GIT binary patch\nliteral 4\nLcmZQzU|<0R002M$\n\n",
            "Binary files /dev/null and b/assets/new.bin differ\n",
        ),
        (
            "binary_deleted",
            "GIT binary patch\nliteral 0\nHcmV?d00001\n\n",
            "Binary files a/assets/old.bin and /dev/null differ\n",
        ),
        (
            "binary_renamed",
            "GIT binary patch\nliteral 4\nLcmZQzU|<0R002M$\n\n",
            "Binary files a/old.bin and b/new.bin differ\n",
        ),
        (
            "binary_delta",
            "GIT binary patch\ndelta 10\nRcmZQzU|<0R002M$0000000000\n\n"
            "literal 8\nPcmZQzU|<0R002M$00000\n\n",
            "Binary files a/data.bin and b/data.bin differ\n",
        ),
        (
            "binary_crlf",
            "GIT binary patch\r\nliteral 4\r\nLcmZQzU|<0R002M$\r\n\r\n",
            "Binary files a/win.bin and b/win.bin differ\n",
        ),
    ],
    ids=["new", "deleted", "renamed", "delta", "crlf"],
)
def test_validate_diff_strips_git_binary_patch_variants(
    fixture_name: FixtureName, payload: str, expected: str
) -> None:
    diff = fixture_text(fixture_name)

    assert validate_diff(diff) == diff.replace(payload, expected)


@pytest.mark.parametrize(
    "diff",
    [
        fixture_text("valid"),
        (
            "diff --git a/img.bin b/img.bin\n"
            "index 1111111..2222222 100644\n"
            "Binary files a/img.bin and b/img.bin differ\n"
        ),
        fixture_text("format_patch"),
        fixture_text("literal_binary_marker"),
    ],
    ids=["valid", "binary-summary", "format-patch", "added-git-binary-patch-line"],
)
def test_validate_diff_returns_diff_unchanged_without_binary_patch(diff: str) -> None:
    assert validate_diff(diff) == diff


def binary_entry(name: str) -> str:
    """A git diff entry for one binary file: headers, payload and its blank line."""
    return (
        f"diff --git a/{name} b/{name}\n"
        "index 1111111..2222222 100644\n"
        "GIT binary patch\n"
        "literal 4\n"
        "LcmZQzU|<0R002M$\n"
        "\n"
    )


def stripped_binary_entry(name: str) -> str:
    return (
        f"diff --git a/{name} b/{name}\n"
        "index 1111111..2222222 100644\n"
        f"Binary files a/{name} and b/{name} differ\n"
    )


def test_every_binary_patch_of_a_multi_file_diff_is_stripped() -> None:
    diff = binary_entry("one.bin") + fixture_text("valid") + binary_entry("two.bin")

    assert validate_diff(diff) == (
        stripped_binary_entry("one.bin") + fixture_text("valid") + stripped_binary_entry("two.bin")
    )


@pytest.mark.parametrize(
    "diff",
    [
        fixture_text("valid") + binary_entry("end.bin").removesuffix("\n"),
        fixture_text("valid") + binary_entry("end.bin").rstrip("\n"),
    ],
    ids=["blank-line-dropped", "no-trailing-newline"],
)
def test_binary_patch_at_eof_after_a_text_file_is_stripped(diff: str) -> None:
    assert validate_diff(diff) == fixture_text("valid") + stripped_binary_entry("end.bin")


def test_binary_file_without_a_git_payload_is_returned_unchanged() -> None:
    changed = (
        "diff --git a/hg.bin b/hg.bin\n"
        "index 1111111..2222222 100644\n"
        "Binary file hg.bin has changed\n"
    )
    diff = changed + binary_entry("real.bin")

    assert validate_diff(diff) == changed + stripped_binary_entry("real.bin")


def test_binary_summary_and_git_binary_patch_in_the_same_diff() -> None:
    placeholder = (
        "diff --git a/old.bin b/old.bin\n"
        "index 1111111..2222222 100644\n"
        "Binary files a/old.bin and b/old.bin differ\n"
    )
    diff = placeholder + binary_entry("new.bin")

    assert validate_diff(diff) == placeholder + stripped_binary_entry("new.bin")


def test_payload_header_text_inside_a_text_hunk_is_not_a_binary_patch() -> None:
    text = (
        "diff --git a/notes.txt b/notes.txt\n"
        "index 1111111..2222222 100644\n"
        "--- a/notes.txt\n"
        "+++ b/notes.txt\n"
        "@@ -1,2 +1,6 @@\n"
        " line\n"
        "+GIT binary patch\n"
        "+foo\rGIT binary patch\n"
        "+foo\fGIT binary patch\n"
        "+foo\u2028GIT binary patch\n"
        " last\n"
    )
    diff = text + binary_entry("real.bin")

    assert validate_diff(diff) == text + stripped_binary_entry("real.bin")


def test_plain_unified_diff_after_a_binary_patch_is_kept() -> None:
    plain = "--- a/plain.txt\n+++ b/plain.txt\n@@ -1 +1 @@\n-old\n+new\n"
    diff = binary_entry("gone.bin") + plain

    assert validate_diff(diff) == stripped_binary_entry("gone.bin") + plain


def test_binary_payload_stripping_keeps_the_other_files_byte_identical() -> None:
    text = fixture_text("binary_crlf_text")
    payload = "GIT binary patch\r\nliteral 4\r\nLcmZQzU|<0R002M$\r\n\r\n"
    expected = text.replace(payload, "Binary files a/win/icon.bin and b/win/icon.bin differ\n")

    stripped = validate_diff(text)

    assert stripped == expected
    assert stripped.count("@@ -1 +1 @@\r\n") == 2
    assert "-old\r\n+new\r\n" in stripped
    assert "-done\r\n+todo\r\n" in stripped
    assert "GIT binary patch" not in stripped
    assert "LcmZQzU|<0R002M$" not in stripped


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
    (0xFEFF, 0xFEFF),  # byte order mark
    (0xFFA0, 0xFFA0),  # halfwidth hangul filler
    (0xE0000, 0xE007F),  # unicode tag characters
    (0xE0100, 0xE01EF),  # variation selectors supplement
)

_HIDDEN_BOUNDARIES = sorted({point for low, high in _HIDDEN_RANGES for point in (low, high)})


_KEPT_NEIGHBOURS = (
    (0x00AC, "not-sign-before-soft-hyphen"),
    (0x00AE, "registered-sign-after-soft-hyphen"),
    (0x00E9, "accented-letter"),
    (0x034E, "combining-upwards-arrow-below-before-grapheme-joiner"),
    (0x0350, "combining-right-arrowhead-above-after-grapheme-joiner"),
    (0x061B, "arabic-semicolon-before-arabic-letter-mark"),
    (0x061D, "arabic-end-of-text-mark-after-arabic-letter-mark"),
    (0x061E, "arabic-triple-dot-punctuation-after-arabic-letter-mark"),
    (0x115E, "hangul-choseong-tikeut-rieul-before-hangul-fillers"),
    (0x1161, "hangul-jungseong-a-after-hangul-fillers"),
    (0x180A, "mongolian-nirugu-before-vowel-separator"),
    (0x1810, "mongolian-digit-zero-after-vowel-separator"),
    (0x200A, "hair-space-before-zero-width-space"),
    (0x2010, "hyphen-after-directional-marks"),
    (0x2029, "paragraph-separator-before-bidi-embeddings"),
    (0x202F, "narrow-no-break-space-after-bidi-controls"),
    (0x205F, "medium-mathematical-space-before-word-joiner"),
    (0x2065, "unassigned-codepoint-after-invisible-operators"),
    (0x206A, "inhibit-symmetric-swapping-after-bidi-isolate-controls"),
    (0x2070, "superscript-zero-after-the-invisible-format-ranges"),
    (0x3163, "hangul-letter-i-before-hangul-filler"),
    (0x3165, "hangul-letter-ssangnieun-after-hangul-filler"),
    (0xDFFFF, "unassigned-codepoint-just-before-the-tag-range"),
    (0xFDFF, "arabic-ligature-azza-wa-jall-before-variation-selectors"),
    (0xFE10, "presentation-form-for-vertical-comma-after-variation-selectors"),
    (0xFEFE, "unassigned-codepoint-just-before-the-byte-order-mark"),
    (0xFF00, "fullwidth-form-before-halfwidth-filler"),
    (0xFF9F, "halfwidth-katakana-semi-voiced-sound-mark-before-halfwidth-filler"),
    (0xFFA1, "halfwidth-hangul-letter-kiyeok-after-halfwidth-filler"),
    (0xFFFD, "replacement-character"),
    (0xE0080, "unassigned-codepoint-just-outside-the-tag-range"),
    (0xE00FF, "unassigned-codepoint-before-variation-selectors-supplement"),
    (0xE01F0, "unassigned-codepoint-after-variation-selectors-supplement"),
)


@pytest.mark.parametrize("code_point", _HIDDEN_BOUNDARIES, ids=lambda point: f"U+{point:04X}")
def test_every_hidden_range_first_and_last_code_point_becomes_a_placeholder(
    code_point: int,
) -> None:
    char = chr(code_point)

    replaced, count = replace_hidden_characters(f"+a{char}b\n")

    assert replaced == f"+a<U+{code_point:04X}>b\n"
    assert count == 1


@pytest.mark.parametrize(
    "code_point",
    [point for point, _ in _KEPT_NEIGHBOURS],
    ids=[label for _, label in _KEPT_NEIGHBOURS],
)
def test_characters_next_to_the_hidden_set_are_kept(code_point: int) -> None:
    char = chr(code_point)
    assert not any(low <= code_point <= high for low, high in _HIDDEN_RANGES)

    replaced, count = replace_hidden_characters(f"+a{char}b\n")

    assert replaced == f"+a{char}b\n"
    assert count == 0


def test_hidden_characters_are_all_replaced_and_counted() -> None:
    diff = fixture_text("valid") + "+\u200b\U000e0041\u202e\n"

    replaced, count = replace_hidden_characters(diff)

    assert count == 3
    assert replaced == fixture_text("valid") + "+<U+200B><U+E0041><U+202E>\n"


def test_diff_without_hidden_characters_is_returned_unchanged() -> None:
    replaced, count = replace_hidden_characters(fixture_text("valid"))

    assert replaced == fixture_text("valid")
    assert count == 0
