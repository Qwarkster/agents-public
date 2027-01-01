#!/usr/bin/env bash
# Store a project backup in the common backup area (runtime/backups/<project>/)
# and prune that project's older backups to the retention limit.
#
# Usage: scripts/backup-put.sh <project> <file|dir> [--name NAME] [--move]
#                              [--keep N] [--dry-run]
set -euo pipefail
IFS=$'\n\t'

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
org_root="${AGENTS_HOME:-$(cd "$script_dir/.." && pwd)}"
agentsctl="$org_root/agentsctl"

usage() {
    sed -n '2,8p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
}

command -v python3 >/dev/null || { echo "backup-put: python3 missing" >&2; exit 2; }
[ -x "$agentsctl" ] || { echo "backup-put: agentsctl not executable at $agentsctl" >&2; exit 2; }

project=""
source=""
name=""
keep=""
move=0
dry_run=0
while [ "$#" -gt 0 ]; do
    case "$1" in
        --name) name="${2:?--name requires a value}"; shift 2 ;;
        --keep) keep="${2:?--keep requires a value}"; shift 2 ;;
        --move) move=1; shift ;;
        --dry-run) dry_run=1; shift ;;
        -h|--help) usage; exit 0 ;;
        --*) echo "backup-put: unknown option: $1" >&2; usage >&2; exit 2 ;;
        *)
            if [ -z "$project" ]; then
                project="$1"
            elif [ -z "$source" ]; then
                source="$1"
            else
                echo "backup-put: unexpected argument: $1" >&2; usage >&2; exit 2
            fi
            shift
            ;;
    esac
done

[ -n "$project" ] || { echo "backup-put: project is required" >&2; usage >&2; exit 2; }
[ -n "$source" ] || { echo "backup-put: source path is required" >&2; usage >&2; exit 2; }
[ -e "$source" ] || { echo "backup-put: source not found: $source" >&2; exit 2; }
if [ -n "$keep" ]; then
    case "$keep" in
        ''|*[!0-9]*|0) echo "backup-put: --keep must be a positive integer, got '$keep'" >&2; exit 2 ;;
    esac
fi

args=(backup put "$project" "$source")
[ -n "$name" ] && args+=(--name "$name")
[ -n "$keep" ] && args+=(--keep "$keep")
[ "$move" -eq 1 ] && args+=(--move)
[ "$dry_run" -eq 1 ] && args+=(--dry-run)

if [ "$dry_run" -eq 1 ]; then
    echo "backup-put: dry-run: $agentsctl ${args[*]}"
fi
exec "$agentsctl" "${args[@]}"
