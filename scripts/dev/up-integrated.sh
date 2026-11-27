#!/bin/sh
# Compatibility entry point; use scripts/docker/ for new automation.
set -eu
exec "$(CDPATH='' cd -- "$(dirname -- "$0")/../docker" && pwd)/up-integrated.sh" "$@"
