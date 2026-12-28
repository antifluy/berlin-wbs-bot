#!/usr/bin/env bash
# Save watchdog.json (alert cooldown) to the private state repo.
#
# Env: STATE_DIR - clone of the private state repo
#
# Only watchdog.json is written; state.json stays as it is in origin/main.
# History stays a single snapshot commit (amend + force-with-lease).
set -u

STATE_DIR="${STATE_DIR:-}"
if [ -z "$STATE_DIR" ] || [ ! -d "$STATE_DIR/.git" ]; then
  echo "watchdog_save: STATE_DIR is not a git repo: $STATE_DIR" >&2
  exit 1
fi
if [ ! -f "$STATE_DIR/watchdog.json" ]; then
  echo "no watchdog.json to save"
  exit 0
fi

export GIT_AUTHOR_NAME="flatbot"
export GIT_AUTHOR_EMAIL="flatbot@users.noreply.github.com"
export GIT_COMMITTER_NAME="flatbot"
export GIT_COMMITTER_EMAIL="flatbot@users.noreply.github.com"

backup="$(mktemp -d)"
trap 'rm -rf "$backup"' EXIT
cp "$STATE_DIR/watchdog.json" "$backup/watchdog.json"

for i in 1 2 3; do
  git -C "$STATE_DIR" fetch -q origin main || true
  git -C "$STATE_DIR" reset -q origin/main || true
  cp "$backup/watchdog.json" "$STATE_DIR/watchdog.json"
  git -C "$STATE_DIR" add -A -- watchdog.json 2>/dev/null || true
  if git -C "$STATE_DIR" diff --cached --quiet; then exit 0; fi
  msg="watchdog $(date -u +%Y-%m-%dT%H:%M:%SZ)"
  git -C "$STATE_DIR" commit -q --amend --no-edit -m "$msg" \
    || git -C "$STATE_DIR" commit -q -m "$msg" || true
  if git -C "$STATE_DIR" push -q --force-with-lease origin HEAD:main; then exit 0; fi
  sleep 3
done
echo "watchdog_save: push failed after 3 attempts" >&2
exit 1
