#!/usr/bin/env bash
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
set -a
# shellcheck disable=SC1091
source "$HOME/.plaid-mcp/.env"
set +a
exec "$SCRIPT_DIR/.venv/bin/plaid-mcp" "$@"
