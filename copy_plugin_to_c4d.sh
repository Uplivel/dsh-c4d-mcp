#!/bin/zsh
set -euo pipefail
ROOT="${0:A:h}"
exec "$ROOT/setup.sh" --plugin-only
