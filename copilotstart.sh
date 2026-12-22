#!/usr/bin/env bash
# Interactive Copilot CLI session using our own provider configuration.
# Provider settings live in copilot.env (chmod 600, gitignored) so they are
# never duplicated in scripts or passed on a command line.
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if [[ -f "$here/copilot.env" ]]; then
  set -a
  # shellcheck disable=SC1091
  . "$here/copilot.env"
  set +a
else
  echo "warning: $here/copilot.env not found; falling back to ambient environment" >&2
fi

# Fresh session by default: sessions created before effortLevel=none carry thinking
# blocks the provider refuses to replay. Pass --resume (or --continue) to opt in.
exec copilot "$@"
