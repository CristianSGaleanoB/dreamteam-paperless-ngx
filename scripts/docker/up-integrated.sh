#!/bin/sh
set -eu
export PYTHONDONTWRITEBYTECODE=1
exec python3 "$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)/deployment.py" up-integrated "$@"
