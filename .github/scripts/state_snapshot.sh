#!/usr/bin/env bash
# Save runtime state to the private state repo as one amended snapshot.
#
# Usage: bash .github/scripts/state_snapshot.sh "<commit message>"
# Env:   STATE_DIR - clone of the private state repo
#
# Everything the bot writes at runtime goes only to the private state repo:
# state.json, state.backup.json and the runtime copies of config.json and
# portals.json. Its history is a single snapshot commit (amend + force-with-lease):
# the repo does not grow, old copies do not pile up, and a concurrent push
# (watchdog.json) is not overwritten.
set -u

STATE_DIR="${STATE_DIR:-}"
msg="${1:-state snapshot}"
if [ -z "$STATE_DIR" ] || [ ! -d "$STATE_DIR/.git" ]; then
  echo "state_snapshot: STATE_DIR is not a git repo: $STATE_DIR" >&2
  exit 1
fi

export GIT_AUTHOR_NAME="flatbot"
export GIT_AUTHOR_EMAIL="flatbot@users.noreply.github.com"
export GIT_COMMITTER_NAME="flatbot"
export GIT_COMMITTER_EMAIL="flatbot@users.noreply.github.com"

backup="$(mktemp -d)"
trap 'rm -rf "$backup"' EXIT
for f in state.json state.backup.json; do
  if [ -f "$STATE_DIR/$f" ]; then cp "$STATE_DIR/$f" "$backup/$f"; fi
done
for f in config.json portals.json; do
  if [ -f "$f" ]; then cp "$f" "$backup/$f"; fi
done

for i in 1 2 3; do
  git -C "$STATE_DIR" fetch -q origin main || true
  git -C "$STATE_DIR" reset -q origin/main || true
  present=()
  for f in state.json state.backup.json config.json portals.json; do
    if [ -f "$backup/$f" ]; then
      cp "$backup/$f" "$STATE_DIR/$f"
      present+=("$f")
    fi
  done
  if [ "${#present[@]}" -eq 0 ]; then exit 0; fi
  git -C "$STATE_DIR" add -A -- "${present[@]}" || true
  if git -C "$STATE_DIR" diff --cached --quiet; then exit 0; fi
  git -C "$STATE_DIR" commit -q --amend --no-edit -m "$msg" \
    || git -C "$STATE_DIR" commit -q -m "$msg" || true
  if git -C "$STATE_DIR" push -q --force-with-lease origin HEAD:main; then exit 0; fi
  sleep 3
done
echo "state_snapshot: push failed after 3 attempts" >&2
exit 1
