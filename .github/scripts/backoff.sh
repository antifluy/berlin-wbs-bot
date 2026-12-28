#!/usr/bin/env bash
# Failure backoff: when a workflow failed several times in a short window,
# wait a few minutes before the next attempt starts. Never fails the job:
# any problem (no token, API error, no python) just skips the sleep.
#
# Usage: bash .github/scripts/backoff.sh [limit] [window_min] [max_sleep] [workflow]
# Env:   GH_TOKEN (or GITHUB_TOKEN), GITHUB_REPOSITORY
set -u

LIMIT="${1:-3}"
WINDOW_MIN="${2:-20}"
MAX_SLEEP="${3:-600}"
WORKFLOW="${4:-flatbot.yml}"
TOKEN="${GH_TOKEN:-${GITHUB_TOKEN:-}}"
SLUG="${GITHUB_REPOSITORY:-}"

if [ -z "$TOKEN" ] || [ -z "$SLUG" ]; then
  echo "backoff: no token or repo, skip"
  exit 0
fi

since="$(date -u -d "$WINDOW_MIN minutes ago" +%Y-%m-%dT%H:%M:%SZ 2>/dev/null || true)"
url="https://api.github.com/repos/$SLUG/actions/workflows/$WORKFLOW/runs?per_page=30"
resp="$(curl -sS -m 15 -H "Authorization: Bearer $TOKEN" \
  -H "Accept: application/vnd.github+json" "$url" 2>/dev/null || true)"
if [ -z "$resp" ]; then
  echo "backoff: no API response, skip"
  exit 0
fi

fails="$(printf '%s' "$resp" | BACKOFF_SINCE="$since" python3 -c '
import json, os, sys
try:
    data = json.load(sys.stdin)
except Exception:
    print(0)
    raise SystemExit(0)
since = os.environ.get("BACKOFF_SINCE") or ""
bad = ("failure", "timed_out", "startup_failure")
n = 0
for run in (data or {}).get("workflow_runs") or []:
    if run.get("conclusion") not in bad:
        continue
    if since and str(run.get("updated_at") or "") < since:
        continue
    n += 1
print(n)
' 2>/dev/null || echo 0)"
case "$fails" in ''|*[!0-9]*) fails=0 ;; esac

if [ "$fails" -lt "$LIMIT" ]; then
  echo "backoff: $fails failed run(s) in ${WINDOW_MIN}m, ok"
  exit 0
fi
delay=$((180 + 60 * (fails - LIMIT)))
if [ "$delay" -gt "$MAX_SLEEP" ]; then delay="$MAX_SLEEP"; fi
echo "backoff: $fails failed runs in ${WINDOW_MIN}m, sleeping ${delay}s"
sleep "$delay"
exit 0
