#!/usr/bin/env bash
# Start the next run of a workflow through the GitHub Actions API.
#
# Usage: dispatch.sh <workflow-file> [attempts] [pause-seconds] [ref]
# Env:   GH_TOKEN           - token with actions: write (github.token)
#        GITHUB_REPOSITORY  - owner/repo
set -u

workflow="${1:-}"
attempts="${2:-3}"
pause="${3:-5}"
ref="${4:-main}"

if [ -z "$workflow" ]; then
  echo "dispatch: workflow file is required" >&2
  exit 2
fi
if [ -z "${GH_TOKEN:-}" ] || [ -z "${GITHUB_REPOSITORY:-}" ]; then
  echo "dispatch: GH_TOKEN and GITHUB_REPOSITORY are required" >&2
  exit 2
fi

i=1
while [ "$i" -le "$attempts" ]; do
  code=$(curl -sS -o /dev/null -w '%{http_code}' -X POST \
    -H "Authorization: Bearer $GH_TOKEN" \
    -H "Accept: application/vnd.github+json" \
    "https://api.github.com/repos/${GITHUB_REPOSITORY}/actions/workflows/${workflow}/dispatches" \
    -d "{\"ref\":\"${ref}\"}") || code=000
  echo "dispatch ${workflow}: HTTP $code"
  if [ "$code" = "204" ]; then
    exit 0
  fi
  if [ "$i" -lt "$attempts" ]; then
    sleep "$pause"
  fi
  i=$((i + 1))
done
echo "dispatch ${workflow} failed" >&2
exit 1
