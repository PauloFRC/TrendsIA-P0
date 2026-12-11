#!/usr/bin/env bash
# Runs every quality check before a commit
set -euo pipefail

cd "$(dirname "$0")/.."

usage() {
    cat <<'EOF'
usage: scripts/validate.sh [--unit | --deep]

  (no flag)   all checks, tests in tests/unit and tests/e2e
  --unit      all checks, tests in tests/unit only
  --deep      the no-flag run plus the live tests (a real LLM endpoint is needed)
EOF
}

# A second argument is always an error, `--help` included.
if [ "$#" -gt 1 ]; then
    printf 'accepts at most one flag, got %d\n\n' "$#" >&2
    usage >&2
    exit 2
fi

mode=all
if [ "$#" -eq 1 ]; then
    case "$1" in
        -h | --help)
            usage
            exit 0
            ;;
        --unit) mode=unit ;;
        --deep) mode=deep ;;
        *)
            printf 'unknown flag: %s\n\n' "$1" >&2
            usage >&2
            exit 2
            ;;
    esac
fi

step() { printf '\n==> %s\n' "$1"; }

step "Lockfile matches pyproject.toml"
uv lock --check

step "Lint (ruff check)"
uv run --frozen ruff check .

step "Format (ruff format --check)"
uv run --frozen ruff format --check .

step "Type check (mypy)"
uv run --frozen mypy

step "Tests + coverage (minimum in pyproject.toml)"
pytest_args=(--cov --cov-report=term-missing -n auto --dist worksteal)
case "$mode" in
    unit) pytest_args+=(tests/unit) ;;
    deep) pytest_args+=(-m "live or not live") ;;
esac
uv run --frozen pytest "${pytest_args[@]}"

step "Secret scan (gitleaks)"
# Untracked files are not scanned: run this after `git add`.
if ! command -v gitleaks >/dev/null 2>&1; then
    echo "gitleaks not found on PATH. Install it: https://github.com/gitleaks/gitleaks#installing" >&2
    exit 1
fi
gitleaks git --no-banner --redact .
gitleaks git --no-banner --redact --staged .
gitleaks git --no-banner --redact --pre-commit .

printf '\nAll checks passed.\n'
