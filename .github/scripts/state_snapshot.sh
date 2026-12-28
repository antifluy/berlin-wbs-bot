#!/usr/bin/env bash
# Save runtime state to the private state repo as one amended snapshot.
#
# Usage: bash .github/scripts/state_snapshot.sh "<commit message>"
# Env:   STATE_DIR - clone of the private state repo
#
# Runtime files kept in the private state repo: state.json, state.backup.json
# and the runtime copy of config.json. portals.json is NOT stored here: the
# bot always takes portals.json from the repo, only portal toggles live in
# state.json. History is a single snapshot commit (amend + force-with-lease):
# the repo does not grow, old copies do not pile up, and a concurrent push
# (watchdog.json) is not overwritten.
#
# Safety guard: the new state.json must be a non-empty JSON object and must
# not lose subscribers/users/owner that exist in origin. A broken or empty
# state is never pushed over a good one; the script exits 1 instead.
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
if [ -f config.json ]; then cp config.json "$backup/config.json"; fi
if [ ! -f "$backup/state.json" ]; then
  echo "state_snapshot: no state.json to save" >&2
  exit 1
fi

check_state() {
  # $1 = new state file, $2 = origin state file (may be empty)
  python3 - "$1" "$2" <<'PY'
import json
import sys

new_path, old_path = sys.argv[1], sys.argv[2]
try:
    with open(new_path, encoding="utf-8") as f:
        new = json.load(f)
except Exception as exc:
    print("state_snapshot: new state.json is not valid JSON: %s" % exc,
          file=sys.stderr)
    sys.exit(1)
if not isinstance(new, dict) or not new:
    print("state_snapshot: new state.json is empty or not an object",
          file=sys.stderr)
    sys.exit(1)
try:
    with open(old_path, encoding="utf-8") as f:
        old = json.load(f)
except Exception:
    old = None
if isinstance(old, dict):
    for key in ("subs", "users"):
        before = old.get(key)
        if before and not new.get(key):
            print("state_snapshot: new state.json lost %s (origin has %d)"
                  % (key, len(before)), file=sys.stderr)
            sys.exit(1)
    if old.get("owner_id") not in (None, "") and \
            new.get("owner_id") in (None, ""):
        print("state_snapshot: new state.json lost owner_id", file=sys.stderr)
        sys.exit(1)
PY
}

orig=""
cleanup() {
  rm -rf "$backup"
  if [ -n "$orig" ]; then rm -f "$orig"; fi
}
trap cleanup EXIT

for i in 1 2 3; do
  git -C "$STATE_DIR" fetch -q origin main || true
  orig="$(mktemp)"
  git -C "$STATE_DIR" show origin/main:state.json > "$orig" 2>/dev/null || : > "$orig"
  git -C "$STATE_DIR" reset -q origin/main || true
  if ! check_state "$backup/state.json" "$orig"; then
    exit 1
  fi
  rm -f "$orig"
  orig=""
  present=()
  for f in state.json state.backup.json config.json; do
    if [ -f "$backup/$f" ]; then
      cp "$backup/$f" "$STATE_DIR/$f"
      present+=("$f")
    fi
  done
  # portals.json is no longer kept in the state repo: drop an old copy.
  if git -C "$STATE_DIR" ls-files --error-unmatch portals.json >/dev/null 2>&1; then
    git -C "$STATE_DIR" rm -q --cached portals.json || true
  fi
  rm -f "$STATE_DIR/portals.json"
  git -C "$STATE_DIR" add -A -- "${present[@]}" || true
  if git -C "$STATE_DIR" diff --cached --quiet; then exit 0; fi
  git -C "$STATE_DIR" commit -q --amend --no-edit -m "$msg" \
    || git -C "$STATE_DIR" commit -q -m "$msg" || true
  if git -C "$STATE_DIR" push -q --force-with-lease origin HEAD:main; then exit 0; fi
  sleep 3
done
echo "state_snapshot: push failed after 3 attempts" >&2
exit 1
