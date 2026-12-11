"""Harness for end-to-end suite: temp dirs, `.env`, git repos, subprocess runs."""

import os
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

import pytest
from dotenv import set_key

from diff_analyzer.config import safe_url
from stub_server import StubServer

COMMAND_NAME = "diff-analyzer"
MODEL = "modelo:e2e"
API_KEY_SENTINEL = "sk-test-sentinel"
URL_USERINFO_SENTINEL = "SENTINEL-url-password-4e2a"
BODY_SENTINEL = "SENTINEL-body-4b7c"
HEADER_SENTINEL = "SENTINEL-header-2d8e"
RUN_TIMEOUT = 20.0
TOLERANCE_BELOW = 0.05
GAP_TOLERANCE_ABOVE = 1.0
DURATION_TOLERANCE_ABOVE = 2.0

BASE_LINE = "linha-base"
SECOND_COMMIT_LINE = "linha-segundo-commit"
THIRD_COMMIT_LINE = "linha-terceiro-commit"
STAGED_LINE = "linha-preparada"
UNSTAGED_LINE = "linha-nao-preparada"

_GIT_IDENTITY = {
    "GIT_AUTHOR_NAME": "e2e-tests",
    "GIT_AUTHOR_EMAIL": "e2e@example.invalid",
    "GIT_COMMITTER_NAME": "e2e-tests",
    "GIT_COMMITTER_EMAIL": "e2e@example.invalid",
}


@dataclass(frozen=True, slots=True)
class RunResult:
    """Exit code, both streams and wall-clock duration of one CLI run."""

    code: int
    stdout: str
    stderr: str
    duration: float

    @property
    def output(self) -> str:
        """Both streams, for the checks that a secret never reaches the user."""
        return self.stdout + self.stderr


@dataclass(frozen=True, slots=True)
class SpawnedRun:
    """A run still in flight, so the test can signal the command before it finishes."""

    process: subprocess.Popen[str]
    started: float
    timeout: float

    def __enter__(self) -> "SpawnedRun":
        return self

    def __exit__(self, *_exc_info: object) -> None:
        self.close()

    @property
    def exited(self) -> bool:
        """Whether the command has already finished."""
        return self.process.poll() is not None

    def interrupt(self) -> None:
        """Send SIGINT, the signal a terminal sends on Ctrl+C."""
        self.process.send_signal(signal.SIGINT)

    def wait(self) -> RunResult:
        """Wait for the end of the run and return its exit code, streams and duration."""
        try:
            stdout, stderr = self.process.communicate(timeout=self.timeout)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.communicate()
            pytest.fail(f"the command did not finish within {self.timeout} s")
        code = self.process.returncode
        assert code is not None
        return RunResult(code, stdout, stderr, time.monotonic() - self.started)

    def close(self) -> None:
        """Kill and reap the command, so a test that fails early leaves no child behind."""
        if not self.exited:
            self.process.kill()
        self.process.communicate()


@dataclass(frozen=True, slots=True)
class Sentinels:
    """The secrets the suite plants and then looks for in the output."""

    api_key: str
    url_userinfo: str
    body: str
    header: str

    def leak_check(self, output: str) -> None:
        """Fail when `output` carries any sentinel."""
        for secret in (self.api_key, self.url_userinfo, self.body, self.header):
            assert secret not in output


@dataclass(frozen=True, slots=True)
class GitRepo:
    """A built repository and the distinct lines each git mode's diff carries."""

    path: Path
    working_tree: tuple[str, ...]
    staged: tuple[str, ...]
    commit: tuple[str, ...]
    range: tuple[str, ...]

    @property
    def all_lines(self) -> tuple[str, ...]:
        """Every line the four modes' diffs can carry."""
        return self.working_tree + self.staged + self.commit + self.range


def _git_command() -> str:
    git = shutil.which("git")
    if git is None:
        pytest.fail("git not found on PATH: the repository scenarios need it")
    return git


def gap_window(expected: float) -> tuple[float, float]:
    """The range the wait between two attempts must fall in: `expected` - 0.05 s to + 1 s."""
    return expected - TOLERANCE_BELOW, expected + GAP_TOLERANCE_ABOVE


def duration_window(expected: float) -> tuple[float, float]:
    """The range a whole run must fall in: `expected` - 0.05 s to + 2 s."""
    return expected - TOLERANCE_BELOW, expected + DURATION_TOLERANCE_ABOVE


class CliRunner:
    """The installed command, run from one temporary directory holding the `.env`.

    `stub` is the server the hermetic suite points the command at. `env_file`, `env`,
    `env_extra` and `run_timeout` replace the hermetic `.env` source, environment,
    extra environment variables and timeout.
    """

    def __init__(
        self,
        directory: Path,
        stub: StubServer | None = None,
        *,
        env_file: Path | None = None,
        env: Mapping[str, str] | None = None,
        env_extra: Mapping[str, str] | None = None,
        run_timeout: float = RUN_TIMEOUT,
    ) -> None:
        self.directory = directory
        self.model = MODEL
        self.endpoint = ""
        self._run_timeout = run_timeout
        self._stub = stub
        self._env_file = env_file
        self._given_env = env
        self._extra_env = env_extra

    @property
    def stub(self) -> StubServer:
        """The stub server the command talks to; the live suite runs without one."""
        if self._stub is None:
            pytest.fail("this runner has no stub server")
        return self._stub

    def write_env(
        self,
        *,
        base_url: str | None = None,
        auth: str = "required",
        api_key: str | None = None,
        timeout_read: float | str | None = None,
        timeout_connect: float | str | None = None,
    ) -> None:
        """Write the `.env` that points the command at `base_url` and record its endpoint.

        `api_key` defaults to the sentinel and `timeout_read`/`timeout_connect` also
        accept raw text, so a test can plant a value the settings must reject.
        """
        url = self.stub.base_url if base_url is None else base_url
        self.endpoint = safe_url(url)
        lines = [
            f"LLM_BASE_URL={url}",
            f"LLM_MODEL={self.model}",
            f"LLM_AUTH={auth}",
            f"LLM_API_KEY={API_KEY_SENTINEL if api_key is None else api_key}",
        ]
        if timeout_read is not None:
            lines.append(f"LLM_TIMEOUT_READ={timeout_read}")
        if timeout_connect is not None:
            lines.append(f"LLM_TIMEOUT_CONNECT={timeout_connect}")
        (self.directory / ".env").write_text("\n".join(lines) + "\n", encoding="utf-8")

    def copy_env(self, **overrides: str) -> None:
        """Copy `env_file` into the run directory and apply `overrides` to the copy."""
        if self._env_file is None:
            pytest.fail("this runner has no .env to copy; build it with env_file")
        target = self.directory / ".env"
        shutil.copyfile(self._env_file, target)
        for key, value in overrides.items():
            set_key(target, key, value, quote_mode="always")

    def run(self, *args: str) -> RunResult:
        """Run the command with `args` and return what it printed and how long it took."""
        return self.spawn(*args).wait()

    def spawn(self, *args: str) -> SpawnedRun:
        """Start the command without waiting for it, so the caller can signal it."""
        started = time.monotonic()
        process = subprocess.Popen(  # noqa: S603
            [str(self._command()), *args],
            cwd=self.directory,
            env=self._environment(),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        return SpawnedRun(process, started, self._run_timeout)

    def make_repo(self) -> GitRepo:
        """Build the repository whose four git modes give four different diffs."""
        repo = self.directory / "repo"
        app = repo / "app.py"
        repo.mkdir()
        app.write_text(f"{BASE_LINE}\n", encoding="utf-8")
        self._git(repo, "init", "--quiet")
        self._git(repo, "add", "app.py")
        self._git(repo, "commit", "--quiet", "-m", "first")
        self._commit(repo, app, SECOND_COMMIT_LINE, "second")
        self._commit(repo, app, THIRD_COMMIT_LINE, "third")
        self._append(app, STAGED_LINE)
        self._git(repo, "add", "app.py")
        self._append(app, UNSTAGED_LINE)
        return GitRepo(
            path=repo,
            working_tree=(STAGED_LINE, UNSTAGED_LINE),
            staged=(STAGED_LINE,),
            commit=(THIRD_COMMIT_LINE,),
            range=(SECOND_COMMIT_LINE, THIRD_COMMIT_LINE),
        )

    def _command(self) -> Path:
        command = Path(sys.executable).parent / COMMAND_NAME
        if not command.is_file():
            pytest.fail(
                f"{command} not found: run `uv sync --frozen` to install the console script"
            )
        return command

    def _environment(self) -> dict[str, str]:
        if self._given_env is not None:
            environment = dict(self._given_env)
        else:
            # No proxy, OPENAI_*, LLM_* or GIT_* inherited from the shell.
            environment = {
                "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
                "HOME": str(self.directory),
                "LANG": "C.UTF-8",
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_CONFIG_NOSYSTEM": "1",
            }
        environment.update(self._extra_env or {})
        return environment

    def _append(self, app: Path, line: str) -> None:
        with app.open("a", encoding="utf-8") as handle:
            handle.write(f"{line}\n")

    def _commit(self, repo: Path, app: Path, line: str, message: str) -> None:
        self._append(app, line)
        self._git(repo, "add", "app.py")
        self._git(repo, "commit", "--quiet", "-m", message)

    def _git(self, repo: Path, *args: str) -> None:
        completed = subprocess.run(  # noqa: S603
            [_git_command(), "-C", str(repo), *args],
            env={**self._environment(), **_GIT_IDENTITY},
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        if completed.returncode != 0:
            pytest.fail(f"git {args[0]} failed: {completed.stderr.strip()}")
