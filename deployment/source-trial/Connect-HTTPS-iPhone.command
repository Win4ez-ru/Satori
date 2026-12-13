#!/bin/zsh
set -eu
here=${0:A:h}
project=${here:h:h}
export PATH="$PATH:/opt/homebrew/bin:/usr/local/bin:$HOME/.local/bin"
export UV_PROJECT_ENVIRONMENT="$project/var/operator-env"
cd "$project"
exec uv run --frozen --all-groups --no-editable --with cryptography==46.0.3 \
    python -I -B "$here/phone_https.py" "$@"
