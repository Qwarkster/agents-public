#!/usr/bin/env bash
# =============================================================================
# deploy-nextdev-poll.sh — merge-triggered UpstreamApp deploy without GitHub Actions.
#
# The org bans GitHub Actions, so .github/workflows/deploy-on-merge.yml (the old
# trigger) no longer exists on nextdev. This host-side watcher replaces the
# *trigger only*: it polls origin/nextdev and, for a commit that is not yet in
# deploy.log, runs the same reviewed scripts the workflow ran —
#   scripts/deploy-source-sync.sh   (best-effort fast-forward of the clone)
#   scripts/auto-deploy-gate.sh     (gates + single-use approval record + deploy)
# No gate is bypassed or reimplemented here; the standing approval and per-commit
# record rules still apply exactly as before.
#
# EXIT CODES (systemd marks the unit failed, so a refusal is never silent)
#   0 deployed / already current / another poll holds the lock
#   2 refused (gate failed; see <prod>/auto-deploy.log) — not retried for the
#     same commit until the branch moves
#   3 deferred (work in progress) — retried on the next tick
# =============================================================================
set -uo pipefail

PROD_ROOT="${UPSTREAM_PROD_ROOT:-$HOME/production}"
SRC="${UPSTREAM_DEPLOY_SOURCE_DIR:-$PROD_ROOT/deploy-source}"
BRANCH="${UPSTREAM_DEPLOY_BRANCH:-nextdev}"
POLL_LOG="$PROD_ROOT/deploy-poll.log"
STATE="$PROD_ROOT/.deploy-poll-last"

note() { printf '%s %s\n' "$(date -u '+%Y-%m-%dT%H:%M:%SZ')" "$*" | tee -a "$POLL_LOG" >&2; }

mkdir -p "$PROD_ROOT"
exec 9>"$PROD_ROOT/.deploy-poll.flock"
flock -n 9 || { note "another poll holds the lock; skipping"; exit 0; }

[[ -e "$SRC/.git" ]] || { note "REFUSED checkout: no deploy clone at $SRC"; exit 2; }

git -C "$SRC" fetch --quiet origin "$BRANCH" || { note "REFUSED fetch: cannot fetch origin/$BRANCH"; exit 2; }
WANT="$(git -C "$SRC" rev-parse "origin/$BRANCH")" || { note "REFUSED fetch: no origin/$BRANCH"; exit 2; }
SHORT="${WANT:0:8}"

if grep -qE "^[^[:space:]]+[[:space:]]+[^[:space:]]+[[:space:]]+$SHORT[0-9a-f]*[[:space:]]+ok" "$PROD_ROOT/deploy.log" 2>/dev/null; then
  note "up-to-date: $BRANCH@$SHORT already deployed"
  exit 0
fi

if [[ -f "$STATE" ]]; then
  read -r last_sha last_rc < "$STATE" 2>/dev/null || true
  if [[ "${last_sha:-}" == "$WANT" && "${last_rc:-}" == "2" ]]; then
    note "not retrying refused commit $SHORT until $BRANCH moves"
    exit 2
  fi
fi

note "deploying $BRANCH@$SHORT"
bash "$SRC/scripts/deploy-source-sync.sh" 2>&1 | sed 's/^/sync: /' >&2 || true

UPSTREAM_DEPLOY_EXPECTED_SHA="$WANT" \
UPSTREAM_DEPLOY_BRANCH="$BRANCH" \
UPSTREAM_DEPLOY_SOURCE_DIR="$SRC" \
UPSTREAM_DEPLOY_RUN_ID="poll-$(date -u +%Y%m%dT%H%M%S)-$SHORT" \
  bash "$SRC/scripts/auto-deploy-gate.sh"
rc=$?
printf '%s %s\n' "$WANT" "$rc" >"$STATE"

case "$rc" in
  0) note "OK deployed $BRANCH@$SHORT" ;;
  3) note "DEFERRED work in progress for $SHORT; will retry" ;;
  2) note "REFUSED for $SHORT; see $PROD_ROOT/auto-deploy.log" ;;
  *) note "FAILED unexpected exit $rc for $SHORT" ;;
esac
exit "$rc"
