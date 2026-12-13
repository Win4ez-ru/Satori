#!/bin/sh
set -eu
cd "${2:-$(dirname "$0")/..}"
repo=$(pwd -P)
repo_id=$(printf '%s' "$repo" | shasum -a 256 | cut -c1-16)
export UV_PROJECT_ENVIRONMENT="${XDG_CACHE_HOME:-$HOME/.cache}/satori-quality/$repo_id"
PATH="$PATH:/opt/homebrew/bin:/usr/local/bin:$HOME/.local/bin"
export PATH
case "${1:-}" in
  prepare)
    exec uv sync --frozen --all-groups --no-editable --reinstall-package satori-core
    ;;
  fast)
    exec "$UV_PROJECT_ENVIRONMENT/bin/ruff" check .
    ;;
  stop|full)
    export UV_OFFLINE=1
    uv sync --frozen --all-groups --no-editable --reinstall-package satori-core
    failures=""
    check() {
      label=$1
      shift
      if ! uv run --no-sync "$@"; then
        failures="$failures $label"
      fi
    }
    check format ruff format --check .
    check lint ruff check .
    check types mypy src tests
    export QT_QPA_PLATFORM="${QT_QPA_PLATFORM:-offscreen}"
    if [ "$1" = full ]; then
      check tests pytest
    else
      check smoke pytest tests/test_config.py tests/test_telegram_contracts.py \
        tests/test_gmail_http.py tests/test_schedule_journal.py \
        tests/test_reminder_action_reconciliation.py
    fi
    if [ -n "$failures" ]; then
      printf '\nFailed Satori checks:%s\n' "$failures" >&2
      exit 1
    fi
    ;;
  *) echo "Usage: $0 prepare|fast|stop|full" >&2; exit 2 ;;
esac
