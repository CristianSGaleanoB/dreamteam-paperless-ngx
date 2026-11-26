#!/bin/sh
set -eu
export PYTHONDONTWRITEBYTECODE=1
script_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
if [ "${1:-}" = test ]; then
    shift
    exec python3 "$script_dir/cloud_test.py" --cloud "$@"
fi
if [ "${1:-}" = integrate ]; then
    shift
    exec python3 "$script_dir/integrate.py" --cloud "$@"
fi
exec python3 "$script_dir/dev.py" "$@" --cloud
