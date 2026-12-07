#!/usr/bin/env bash
set -euo pipefail

REPO="/Users/kimdhyeon/asset_reallocation_by_claude"
PYTHON="/opt/homebrew/Caskroom/miniforge/base/bin/python3"

export $(grep -v '^\s*#' "$REPO/.env" | sed 's/ *= */=/' | xargs)

"$PYTHON" "$REPO/trading/run.py" --mode krw || RUN_RC=$?

# STATUS.md 스냅샷 갱신 + 로그 push (아침 리밸 반영)
"$REPO/scripts/push_logs.sh" || true

exit ${RUN_RC:-0}
