#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="/Users/harshavardhanreddy/projects/venomstrike"
VENV_PY="/Users/harshavardhanreddy/projects/trading-sandbox/.venv/bin/python"
ENV_FILE="/Users/harshavardhanreddy/projects/trading-sandbox/.env"
LOG_DIR="$REPO_DIR/logs"
mkdir -p "$LOG_DIR"

set -a
# shellcheck disable=SC1090
source "$ENV_FILE"
set +a

export TZ="Asia/Kolkata"
export SSL_CERT_FILE="$("$VENV_PY" -c "import certifi; print(certifi.where())")"
cd "$REPO_DIR"

DRY_RUN="${1:-}"

gh_active() {
  local wf="$1"
  "$VENV_PY" - "$wf" <<'PY'
import json, sys, urllib.request
wf = sys.argv[1]
try:
    req = urllib.request.Request(
        f"https://api.github.com/repos/harsha8390/venomstrike/actions/workflows/{wf}/runs?per_page=3",
        headers={"User-Agent": "Mozilla/5.0", "Accept": "application/vnd.github+json"},
    )
    runs = json.load(urllib.request.urlopen(req, timeout=10)).get("workflow_runs", [])
    active = any(r.get("status") in ("in_progress", "queued", "waiting") for r in runs)
    sys.exit(0 if active else 1)
except Exception:
    sys.exit(1)
PY
}

launch_one() {
  local script="$1"
  local wf="$2"
  shift 2
  local log_file="$LOG_DIR/${script%.py}.log"

  if pgrep -f "$REPO_DIR/$script" >/dev/null 2>&1; then
    echo "[SKIP] $script already running locally."
    return
  fi
  if gh_active "$wf"; then
    echo "[SKIP] $script skipped because GitHub workflow $wf is already active."
    return
  fi
  if [ "$DRY_RUN" = "--dry-run" ]; then
    echo "[DRY-RUN] Would start $script $* -> $log_file"
    return
  fi
  nohup "$VENV_PY" -u "$REPO_DIR/$script" "$@" >> "$log_file" 2>&1 &
  echo "[STARTED] $script $* (pid=$!) -> $log_file"
}

NOW_HHMM=$(date +%H%M)

if [ "$NOW_HHMM" -lt 1520 ]; then
  launch_one "paper_trade.py" "paper_trade.yml"
else
  echo "[SKIP] paper_trade.py skipped (NSE/BSE closed after 15:20 IST)."
fi

launch_one "gold_paper_trade.py" "gold_paper_trade.yml" --loop

if [ "$NOW_HHMM" -lt 1105 ]; then
  launch_one "stocks_in_play_scanner.py" "stocks_in_play.yml"
else
  echo "[SKIP] stocks_in_play_scanner.py skipped (morning window closed after 11:05 IST)."
fi
