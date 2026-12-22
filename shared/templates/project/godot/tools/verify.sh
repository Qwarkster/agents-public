#!/usr/bin/env bash
# Headless verification for this Godot 4.7 project: no display, no network, no
# editor GUI. The template is seeded with mode 0644, so run it through bash:
#
#   bash tools/verify.sh            # parse every script + tests (fast)
#   bash tools/verify.sh --check    # parse only
#   bash tools/verify.sh --export   # fast plus a Linux release export
#
# Import runs only when the project has importable assets; scripts and scenes
# need no import, and the test step loads `main.tscn` (which catches missing
# resources anyway). Godot lookup order: $GODOT_BIN,
# $HOME/Applications/godot-4.7.2/bin/godot, `godot` on PATH. XDG_DATA_HOME is
# pinned under the install because the agent sandbox does not include
# ~/.local/share, and Godot writes there by default.

set -u -o pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
MODE="fast"
LOG_DIR="$(mktemp -d)"
trap 'rm -rf "$LOG_DIR"' EXIT
START_SECONDS="$SECONDS"

usage() {
	sed -n '2,15p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
}

for arg in "$@"; do
	case "$arg" in
		--fast) MODE="fast" ;;
		--check) MODE="check" ;;
		--export) MODE="export" ;;
		-h|--help) usage; exit 0 ;;
		*) echo "verify: unknown option '$arg' (try --help)" >&2; exit 2 ;;
	esac
done

fail() {
	echo "verify: $*" >&2
	exit 1
}

show_log() {
	echo "verify: $1 failed; last lines of the Godot log:" >&2
	sed -n '1,200p' "$2" >&2
}

run_step() {
	local label="$1"
	shift
	local log="$LOG_DIR/${label//[^A-Za-z0-9_.-]/_}.log"
	echo "==> $label"
	if ! "$GODOT" --headless --path "$ROOT" "$@" >"$log" 2>&1; then
		show_log "$label" "$log"
		return 1
	fi
	if grep -Eq 'SCRIPT ERROR|Parse Error' "$log"; then
		show_log "$label" "$log"
		return 1
	fi
	return 0
}

GODOT=""
if [ -n "${GODOT_BIN:-}" ]; then
	[ -x "$GODOT_BIN" ] || fail "GODOT_BIN='$GODOT_BIN' is not executable"
	GODOT="$GODOT_BIN"
elif [ -x "$HOME/Applications/godot-4.7.2/bin/godot" ]; then
	GODOT="$HOME/Applications/godot-4.7.2/bin/godot"
elif command -v godot >/dev/null 2>&1; then
	GODOT="$(command -v godot)"
else
	fail "Godot 4.7 not found. Set GODOT_BIN, install the editor to \$HOME/Applications/godot-4.7.2/bin/godot, or put 'godot' on PATH."
fi

if [ -z "${XDG_DATA_HOME:-}" ]; then
	export XDG_DATA_HOME="$HOME/Applications/godot-4.7.2/data"
fi

VERSION="$("$GODOT" --headless --version 2>&1 | tail -n 1)"
case "$VERSION" in
	4.7.*) ;;
	*) fail "'$GODOT' reports '$VERSION'; Godot 4.7 is required" ;;
esac
echo "godot: $VERSION ($GODOT)"

has_importable_assets() {
	local pattern='\.(png|jpe?g|svg|webp|bmp|tga|hdr|exr|psd|dds|wav|ogg|mp3|ttf|otf|woff2?|glb|gltf|obj|fbx|escn)$'
	if git -C "$ROOT" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
		git -C "$ROOT" ls-files --cached --others --exclude-standard | grep -Ei "$pattern" >/dev/null
	else
		(cd "$ROOT" && find . -path ./.godot -prune -o -type f -print) | grep -Ei "$pattern" >/dev/null
	fi
}

# Import is an asset pipeline, not a script check. Skipping it when nothing
# needs importing keeps the gate fast; the parse loop and the tests still
# validate every script and load `main.tscn`.
if [ "$MODE" != "check" ]; then
	if has_importable_assets; then
		run_step import --import || fail "import failed (a broken .tscn or missing resource)"
	else
		echo "==> import skipped (no importable assets)"
	fi
fi

SCRIPTS=()
if git -C "$ROOT" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
	while IFS= read -r line; do
		SCRIPTS+=("$line")
	done < <(git -C "$ROOT" ls-files --cached --others --exclude-standard '*.gd')
else
	while IFS= read -r line; do
		SCRIPTS+=("$line")
	done < <(cd "$ROOT" && find . -name '*.gd' -not -path './.godot/*' | sed 's|^\./||' | sort)
fi
[ "${#SCRIPTS[@]}" -gt 0 ] || fail "no .gd files found under $ROOT"
for script in "${SCRIPTS[@]}"; do
	run_step "check $script" --check-only --script "res://$script" || fail "parse check failed: $script"
done

if [ "$MODE" != "check" ]; then
	run_step tests --script res://tests/run_tests.gd --seed=1234 || fail "tests failed"
fi

if [ "$MODE" = "export" ]; then
	mkdir -p "$ROOT/build/linux"
	run_step export --export-release "Linux" "$ROOT/build/linux/{{slug}}.x86_64" \
		|| fail "export failed (are the 4.7.2 export templates installed?)"
	[ -x "$ROOT/build/linux/{{slug}}.x86_64" ] \
		|| fail "export finished but build/linux/{{slug}}.x86_64 is missing"
	echo "export: build/linux/{{slug}}.x86_64"
fi

echo "verify: ok in ${SECONDS}s (mode=$MODE)"
