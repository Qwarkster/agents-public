#!/usr/bin/env bash
# Stage 2: one-time, human-run switch of the user unit to the release tree.
# Run with no arguments for a dry run; add --apply to change anything.
# There is no override for the agent/CI refusal below.
set -u

# 1. Hard refuse inside agents/CI, before touching anything at all.
refuse_reason=""
for gate in AGENTS_AGENT AGENTS_AGENT_NAME CI COPILOT_AGENT_ID; do
  if [ -n "${!gate:-}" ]; then refuse_reason="$gate is set"; break; fi
done
if [ -z "$refuse_reason" ] && env | grep -qE '^GITHUB_COPILOT_[A-Za-z0-9_]+='; then
  refuse_reason="a GITHUB_COPILOT_* variable is set"
fi
if [ -n "$refuse_reason" ]; then
  echo "REFUSED: this script changes a live systemd unit and must be run by a human." >&2
  echo "Detected an agent/CI environment ($refuse_reason). No override exists." >&2
  exit 2
fi

usage() {
  echo "usage: $0 [--apply] [--root PATH] [--unit PATH]"
  echo "  no flags = dry run; --apply performs the one-time unit switch"
}

APPLY=0
ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
UNIT="${AGENTSCTL_UNIT:-${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user/agentsctl.service}"
while [ $# -gt 0 ]; do
  case "$1" in
    --apply) APPLY=1 ;;
    --root) shift; ROOT="${1:?--root needs a path}" ;;
    --unit) shift; UNIT="${1:?--unit needs a path}" ;;
    -h|--help) usage; exit 0 ;;
    *) echo "unknown argument: $1" >&2; usage >&2; exit 2 ;;
  esac
  shift
done

ROOT="$(cd "$ROOT" 2>/dev/null && pwd)" || { echo "REFUSED: checkout root not found" >&2; exit 2; }
HOST="$(hostname 2>/dev/null || echo unknown)"
case "$HOST" in
  *office-host*|*office*) HOST_LABEL="office" ;;
  *home-host*|*home*) HOST_LABEL="home" ;;
  *) HOST_LABEL="unknown" ;;
esac
TEMPLATE="$ROOT/scripts/deploy/agentsctl.user.service.template"
RELEASES="$ROOT/runtime/releases"

echo "host:     $HOST_LABEL ($HOST)"
echo "checkout: $ROOT"
echo "unit:     $UNIT"
echo "mode:     $([ "$APPLY" -eq 1 ] && echo APPLY || echo 'dry run (no changes)')"

# 3. Require at least one Stage 1 release.
LATEST=""
LATEST_NAME=""
LATEST_STAMP=""
# Newest means newest release.json created_at, not the lexicographically highest
# sha: with two releases the sha order says nothing about which one is newer.
while IFS= read -r candidate; do
  [ -n "$candidate" ] || continue
  name="$(basename "$candidate")"
  stamp="$(sed -n 's/.*"created_at"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' \
    "$candidate/release.json" 2>/dev/null | head -n 1)"
  [ -n "$stamp" ] || stamp="1970-01-01T00:00:00Z"
  if [ -z "$LATEST" ] || [[ "$stamp" > "$LATEST_STAMP" ]] \
    || { [[ "$stamp" == "$LATEST_STAMP" ]] && [[ "$name" > "$LATEST_NAME" ]]; }; then
    LATEST="$candidate"
    LATEST_NAME="$name"
    LATEST_STAMP="$stamp"
  fi
done <<EOF_CANDIDATES
$(find "$RELEASES" -mindepth 1 -maxdepth 1 -type d ! -name current ! -name '.incoming' \
  -exec test -f '{}/release.json' \; -exec test -f '{}/agentsctl' \; -print 2>/dev/null)
EOF_CANDIDATES
if [ -z "$LATEST" ]; then
  echo "REFUSED: no Stage 1 release found under $RELEASES." >&2
  echo "Run ./agentsctl deploy release first, then re-run this script." >&2
  exit 3
fi
echo "release:  $LATEST_NAME (current -> $LATEST_NAME, created $LATEST_STAMP)"

if [ ! -f "$TEMPLATE" ]; then
  echo "REFUSED: missing template $TEMPLATE" >&2
  exit 3
fi
if [ ! -f "$ROOT/copilot.env" ]; then
  echo "REFUSED: $ROOT/copilot.env is missing; the unit needs it." >&2
  exit 3
fi

# 4. Back up the live unit before anything else.
TS="$(date -u +%Y%m%dT%H%M%SZ)"
BACKUP_DIR="$ROOT/runtime/deploy/units"
BACKUP="$BACKUP_DIR/agentsctl.user.service.$TS"
RENDERED="$(mktemp "${TMPDIR:-/tmp}/agentsctl-unit.XXXXXX.service")"
VALIDATED="$(mktemp "${TMPDIR:-/tmp}/agentsctl-validate.XXXXXX.service")"
trap 'rm -f "$RENDERED" "$VALIDATED"' EXIT

if [ ! -f "$UNIT" ]; then
  echo "note: no live unit at $UNIT; a fresh one will be created (no backup needed)"
  BACKUP=""
fi
echo "backup:   ${BACKUP:-(none; no live unit)}"
if [ "$APPLY" -eq 1 ] && [ -n "$BACKUP" ]; then
  if ! mkdir -p "$BACKUP_DIR"; then
    echo "FAILED: cannot create backup directory $BACKUP_DIR; nothing was changed" >&2
    exit 5
  fi
  if ! cp -p "$UNIT" "$BACKUP" || [ ! -f "$BACKUP" ]; then
    echo "FAILED: could not back up $UNIT; nothing was changed" >&2
    exit 5
  fi
fi

# 5. Render ExecStart/EnvironmentFile/WorkingDirectory to the release tree.
sed "s|@ROOT@|$ROOT|g" "$TEMPLATE" > "$RENDERED"
# Validate against the concrete release path: ``current`` does not exist yet on
# the first run, and verify checks that the ExecStart binary exists.
sed "s|/runtime/releases/current/|/runtime/releases/$LATEST_NAME/|" "$RENDERED" > "$VALIDATED"
if command -v systemd-analyze >/dev/null 2>&1; then
  if ! systemd-analyze verify "$VALIDATED" >/dev/null 2>"${VALIDATED}.err"; then
    echo "REFUSED: rendered unit failed systemd-analyze verify:" >&2
    cat "${VALIDATED}.err" >&2 || true
    rm -f "${VALIDATED}.err"
    exit 4
  fi
  rm -f "${VALIDATED}.err"
  echo "verify:   systemd-analyze verify ok"
else
  echo "verify:   systemd-analyze not available (skipped)"
fi

grep -E '^(WorkingDirectory|EnvironmentFile|ExecStart)=' "$RENDERED" | sed 's/^/  /'

UNDO=""
if [ -n "$BACKUP" ]; then
  UNDO="cp '$BACKUP' '$UNIT' && systemctl --user daemon-reload && systemctl --user restart agentsctl"
else
  UNDO="rm -f '$UNIT' && systemctl --user daemon-reload && systemctl --user restart agentsctl"
fi

if [ "$APPLY" -eq 0 ]; then
  echo "DRY RUN: would point runtime/releases/current at $LATEST_NAME, back up the unit,"
  echo "         install the rendered unit, daemon-reload, restart and poll health."
  echo "Undo if applied: $UNDO"
  echo "re-run with --apply to do it."
  exit 0
fi

# Remember what ``current`` pointed at so restore can put it back.
CURRENT_LINK="$RELEASES/current"
PREV_CURRENT=""
if [ -L "$CURRENT_LINK" ]; then
  PREV_CURRENT="$(readlink "$CURRENT_LINK")"
fi

health_once() {
  # The overall verdict is the top-level "ok"; nested check objects also contain
  # "ok": true, so a grep would pass even when the org is unhealthy.
  "$ROOT/agentsctl" health --json 2>/dev/null \
    | python3 -c 'import json, sys; sys.exit(0 if json.load(sys.stdin).get("ok") is True else 1)' \
      2>/dev/null
}

health_ok() {
  local i
  for i in $(seq 1 30); do
    if health_once; then
      return 0
    fi
    sleep 2
  done
  return 1
}

restore_unit() {
  if [ -n "$BACKUP" ]; then
    if [ ! -f "$BACKUP" ]; then
      # Never delete or overwrite the live unit on the strength of a backup
      # that is not there.
      echo "ERROR: backup $BACKUP is missing; left $UNIT untouched" >&2
      return 1
    fi
    if ! cp -p "$BACKUP" "$UNIT"; then
      echo "ERROR: could not restore $UNIT from $BACKUP" >&2
      return 1
    fi
  else
    if ! rm -f "$UNIT"; then
      echo "ERROR: could not remove $UNIT" >&2
      return 1
    fi
  fi
  return 0
}

restore_current() {
  local tmp="$RELEASES/.current.$TS.restore"
  if [ -n "$PREV_CURRENT" ]; then
    if ! ln -sfn "$PREV_CURRENT" "$tmp"; then
      echo "ERROR: could not create $tmp" >&2
      return 1
    fi
    if ! mv -Tf "$tmp" "$CURRENT_LINK"; then
      rm -f "$tmp"
      echo "ERROR: could not restore $CURRENT_LINK" >&2
      return 1
    fi
  else
    if ! rm -f "$CURRENT_LINK"; then
      echo "ERROR: could not remove $CURRENT_LINK" >&2
      return 1
    fi
  fi
  return 0
}

restore() {
  echo "restoring the previous unit..." >&2
  restore_unit || echo "WARNING: unit restore failed; see the error above" >&2
  restore_current || echo "WARNING: current restore failed; see the error above" >&2
  # The restore reload must not be swallowed: a failure here means systemd may
  # still hold the failed unit even though the files are back.
  if ! systemctl --user daemon-reload; then
    echo "WARNING: daemon-reload failed while restoring; systemd may still hold the new unit" >&2
  fi
  if ! systemctl --user restart agentsctl; then
    echo "WARNING: restart failed while restoring; check journalctl --user -u agentsctl -n 50" >&2
  fi
  sleep 5
  if health_once; then
    echo "restored: health is ok on the previous unit" >&2
  else
    echo "WARNING: restored unit installed but health is still not ok; check"
    echo "  journalctl --user -u agentsctl -n 50" >&2
  fi
  echo "UNDO (same as restore): $UNDO" >&2
}

# Point current at the newest release atomically.
LINK_TMP="$RELEASES/.current.$TS"
if ! ln -s "$LATEST" "$LINK_TMP"; then
  rm -f "$LINK_TMP"
  echo "FAILED: could not create $LINK_TMP; nothing was changed" >&2
  exit 5
fi
if ! mv -Tf "$LINK_TMP" "$CURRENT_LINK"; then
  rm -f "$LINK_TMP"
  echo "FAILED: could not move $LINK_TMP onto $CURRENT_LINK; current was not changed" >&2
  exit 5
fi

if ! install -m 0644 "$RENDERED" "$UNIT"; then
  echo "FAILED: could not install the rendered unit; restoring" >&2
  restore
  exit 5
fi

if ! systemctl --user daemon-reload; then
  # systemd still runs the OLD unit, so health would pass without anything
  # having switched. Restore and fail instead of printing DONE.
  echo "FAILED: daemon-reload failed; systemd is still running the previous unit" >&2
  restore
  exit 5
fi
if ! systemctl --user restart agentsctl; then
  restore
  exit 5
fi
if health_ok; then
  echo "DONE: unit now runs runtime/releases/current ($LATEST_NAME); health ok."
  echo "Undo: $UNDO"
  exit 0
fi

echo "FAILED: health gate did not pass after restart" >&2
restore
exit 5
