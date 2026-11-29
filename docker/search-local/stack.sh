#!/usr/bin/env bash
# Local Search stack: bash stack.sh {up|smoke|ranking|routing PREFIX|rebuild|qualify|down}
set -euo pipefail
export MSYS_NO_PATHCONV=1 # Git Bash must not rewrite container paths.
cd "$(dirname "${BASH_SOURCE[0]}")"

compose() { docker compose -f compose.yaml "$@"; }

# Runs a script from dev/ inside Paperless, with its settings and database.
in_paperless() {
	compose exec -T -u paperless -e PYTHONPATH=/usr/src/paperless/src webserver \
		python3 "/opt/search-local/$1" "${@:2}"
}

manage() {
	compose exec -T -u paperless webserver python3 /usr/src/paperless/src/manage.py "$@"
}

# A Search administrative command, with the same engine and broker as the API.
search_admin() {
	compose run --rm --no-deps -T search-api "$@"
}

# The snapshot holds document content: no copy outlives the rebuild.
discard_snapshot() {
	rm -f .local/rebuild/snapshot.ndjson
	compose exec -T -u paperless webserver rm -f /tmp/search-snapshot.ndjson
}

# Rebuilds the index from Paperless data. Optional arguments name a command to
# run while publication is paused.
rebuild() {
	local run export_output digest signature
	run=$(compose exec -T webserver python3 -c 'import uuid; print(uuid.uuid4().hex)' | tr -d '\r')
	mkdir -p .local/rebuild

	# Fails, and leaves it alone, if another or unresolved rebuild holds the pause.
	manage search_publication_barrier engage
	# Until the switch starts, a failure only needs publication to resume.
	trap 'discard_snapshot; manage search_publication_barrier release' EXIT
	discard_snapshot
	export_output=$(manage search_projection_export \
		--output /tmp/search-snapshot.ndjson --key-file /run/search-local/snapshot-key | tr -d '\r')
	echo "$export_output"
	digest=$(sed -n 's/^sha256=//p' <<<"$export_output")
	signature=$(sed -n 's/^signature=//p' <<<"$export_output")
	compose exec -T webserver cat /tmp/search-snapshot.ndjson > .local/rebuild/snapshot.ndjson
	chmod 644 .local/rebuild/snapshot.ndjson

	search_admin --reconstruct "$run" "paperless-rebuild-$run" \
		/rebuild/snapshot.ndjson "$digest" --signature "$signature"
	[ $# -eq 0 ] || "$@"

	# An uncertain switch keeps the barrier engaged until it is recovered.
	trap - EXIT
	search_admin --activate-reconstruction "$run" /rebuild/snapshot.ndjson "$digest" \
		--mode authoritative --confirm-publication-paused --confirm-integrity-reviewed ||
		{
			discard_snapshot
			echo "Activation failed. Publication stays paused: check --activation-status $run" >&2
			exit 1
		}
	manage search_publication_barrier release
	discard_snapshot
	echo "REBUILD_RUN=$run"
	REBUILD_RUN=$run
}

# Backfill, reconstruction with writes in progress, and a broker outage.
qualify() {
	local word alias
	word="qual$(date +%s)"
	# Written with capture off, like a document that predates US-047.
	compose exec -T -u paperless -e PYTHONPATH=/usr/src/paperless/src \
		-e PAPERLESS_SEARCH_PROJECTION_ENABLED=false webserver \
		python3 /opt/search-local/smoke_test.py preexisting "$word"
	in_paperless smoke_test.py before_rebuild "$word"
	rebuild in_paperless smoke_test.py during_rebuild "$word"
	alias=$(compose exec -T elasticsearch curl -fsS http://localhost:9200/_alias/paperless-search-read)
	if [[ "$alias" != *"paperless-rebuild-$REBUILD_RUN"* ]]; then
		echo "FAIL the read alias does not point to the rebuilt index: $alias" >&2
		return 1
	fi
	echo "PASS the read alias points to the rebuilt index"
	in_paperless smoke_test.py after_rebuild "$word"

	echo "Stopping the Search broker..."
	compose stop search-broker
	local result=0
	in_paperless smoke_test.py broker_down "$word" || result=$?
	compose up -d --no-deps --no-recreate --wait search-broker
	[ "$result" -eq 0 ] || return "$result"
	in_paperless smoke_test.py broker_restored "$word"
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
	mkdir -p .local/rebuild
	compose run --rm secrets
	build_acl
	compose build search-api webserver
	compose run --rm provision
	compose up -d --wait --wait-timeout 600 elasticsearch
	compose exec -T elasticsearch curl -fsS -o /dev/null \
		http://localhost:9200/_alias/paperless-search-read 2>/dev/null ||
		compose run --rm search-init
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
	rebuild) rebuild ;;
	qualify) qualify ;;
	down) compose --profile tools down -v --remove-orphans ;;
	*)
		echo "Usage: bash stack.sh {up|smoke|ranking|routing PREFIX|rebuild|qualify|down}" >&2
		exit 2
		;;
esac
