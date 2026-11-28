#!/usr/bin/env bash
# Local Search stack: bash stack.sh {up|smoke|ranking|routing PREFIX|seed [args]|down}
set -euo pipefail
export MSYS_NO_PATHCONV=1 # Git Bash must not rewrite container paths.
cd "$(dirname "${BASH_SOURCE[0]}")"

compose() { docker compose -f compose.yaml "$@"; }

# Runs a script from dev/ inside Paperless, with its settings and database.
in_paperless() {
	compose exec -T -u paperless -e PYTHONPATH=/usr/src/paperless/src webserver \
		python3 "/opt/search-local/$1" "${@:2}"
}

# PaperlessAcl/Dockerfile expects the workspace root as context. Only the paths it
# copies are streamed to Docker, without host build output.
build_acl() {
	tar -C ../../.. --exclude=bin --exclude=obj -cf - \
		paperless-ngx/PaperlessAcl/Dockerfile \
		paperless-ngx/PaperlessAcl/src \
		paperless-ngx/contracts/ocr \
		ocr-service/src/OcrService.Infrastructure/Trust/EventTrust.cs |
	docker build -t claude-search-local/acl:dev -f paperless-ngx/PaperlessAcl/Dockerfile -
}

up() {
	mkdir -p .local
	compose run --rm secrets
	build_acl
	compose build search-api webserver
	compose run --rm provision
	compose up -d --wait --wait-timeout 600
	echo "Paperless: http://127.0.0.1:${SEARCH_LOCAL_PORT:-28000} (user admin," \
		"password in docker/search-local/.local/secrets/paperless-admin-password)"
}

smoke() {
	in_paperless smoke_test.py search
	echo "Stopping Search Service..."
	compose stop search-api
	local result=0
	in_paperless smoke_test.py unavailable || result=$?
	# --no-recreate keeps the options (time zone) that "up" was run with.
	compose up -d --no-deps --no-recreate --wait search-api
	return "$result"
}

case "${1:-}" in
	up) up ;;
	smoke) smoke ;;
	ranking) in_paperless smoke_test.py ranking ;;
	routing) in_paperless smoke_test.py routing "${2:?Supply the prefix created by the ranking phase}" ;;
	seed) in_paperless seed_search_events.py "${@:2}" ;;
	down) compose --profile tools down -v --remove-orphans ;;
	*)
		echo "Usage: bash stack.sh {up|smoke|ranking|routing PREFIX|seed [--delete ID...]|down}" >&2
		exit 2
		;;
esac
