#!/usr/bin/env bash
# Clone the private state repo into $RUNNER_TEMP/state and export STATE_DIR.
#
# Env: STATE_DEPLOY_KEY - private deploy key of the state repo (write access)
#      STATE_REPO       - owner/name of the state repo
#      STATE_CLONE_URL  - override clone URL (tests use a local bare repo)
#
# GIT_SSH_COMMAND and STATE_DIR are written to $GITHUB_ENV for the next steps.
set -euo pipefail

STATE_REPO="${STATE_REPO:-antifluy/berlin-wbs-bot-state}"
STATE_CLONE_URL="${STATE_CLONE_URL:-git@github.com:${STATE_REPO}.git}"
RUNNER_TEMP="${RUNNER_TEMP:-/tmp}"
GITHUB_ENV="${GITHUB_ENV:-/dev/null}"

install -m 700 -d "$HOME/.ssh"
printf '%s\n' "${STATE_DEPLOY_KEY:-}" > "$HOME/.ssh/state_key"
chmod 600 "$HOME/.ssh/state_key"
printf '%s\n' 'github.com ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl' > "$HOME/.ssh/known_hosts"
export GIT_SSH_COMMAND="ssh -i $HOME/.ssh/state_key -o IdentitiesOnly=yes -o UserKnownHostsFile=$HOME/.ssh/known_hosts"
echo "GIT_SSH_COMMAND=$GIT_SSH_COMMAND" >> "$GITHUB_ENV"

state_dir="$RUNNER_TEMP/state"
rm -rf "$state_dir"
git clone -q "$STATE_CLONE_URL" "$state_dir"
git -C "$state_dir" config user.name "flatbot"
git -C "$state_dir" config user.email "flatbot@users.noreply.github.com"
echo "STATE_DIR=$state_dir" >> "$GITHUB_ENV"

if [ -f "$state_dir/state.json" ]; then
  python -c 'import json, sys; st = json.load(open(sys.argv[1], encoding="utf-8")); print("state loaded: subs=%d listings=%d" % (len(st.get("subs") or []), len(st.get("listings") or {})))' "$state_dir/state.json" || true
fi
