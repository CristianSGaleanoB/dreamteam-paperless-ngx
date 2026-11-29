#!/bin/sh
# Runs inside a container, in the git-ignored .local folder. Local development
# only: the files are world-readable so every container user can read them.
set -eu

# env/paperless.env is written last, so it marks a complete set.
# A set from an earlier version lacks the broker files and is generated again.
[ -f env/paperless.env ] && [ -f secrets/search-broker.acl ] && exit 0
mkdir -p certs secrets env

openssl req -x509 -newkey rsa:2048 -nodes -days 365 -subj "/CN=search-local CA" \
	-addext "basicConstraints=critical,CA:TRUE" \
	-addext "keyUsage=critical,keyCertSign,cRLSign" \
	-keyout ca.key -out certs/ca.crt 2>/dev/null
openssl req -newkey rsa:2048 -nodes -subj "/CN=search-local" \
	-keyout certs/server.key -out server.csr 2>/dev/null
cat > server.ext <<'EOF'
basicConstraints=CA:FALSE
keyUsage=critical,digitalSignature,keyEncipherment
extendedKeyUsage=serverAuth
subjectAltName=DNS:keycloak,DNS:search,DNS:acl,DNS:search-broker,DNS:localhost,IP:127.0.0.1
authorityKeyIdentifier=keyid
EOF
openssl x509 -req -days 365 -in server.csr -CA certs/ca.crt -CAkey ca.key \
	-CAcreateserial -extfile server.ext -out certs/server.crt 2>/dev/null
rm ca.key server.csr server.ext certs/ca.srl

random() { openssl rand -base64 32 | tr -d '\n'; }
for name in keycloak-admin-password django-search-secret acl-search-secret paperless-admin-password \
	paperless-db-password search-publisher-password search-consumer-password search-snapshot-key; do
	random > "secrets/$name"
done

digest() { sha256sum "secrets/$1" | cut -d' ' -f1; }
# The publisher may only append to the indexing stream.
cat > secrets/search-broker.acl <<EOF
user default reset on nopass +ping
user search-publisher reset on #$(digest search-publisher-password) ~search.indexing.v1 -@all +xadd
user search-consumer reset on #$(digest search-consumer-password) ~search.indexing.v1* +@all
EOF

echo "KC_BOOTSTRAP_ADMIN_PASSWORD=$(cat secrets/keycloak-admin-password)" > env/keycloak.env
{
	echo "CandidatePagination__Key=$(random)"
	echo "IndexingConsumer__Password=$(cat secrets/search-consumer-password)"
} > env/search.env
echo "POSTGRES_PASSWORD=$(cat secrets/paperless-db-password)" > env/paperless-db.env
echo "Acl__Search__Authentication__ClientSecret=$(cat secrets/acl-search-secret)" > env/acl.env
chmod 644 certs/* secrets/* env/*
{
	echo "PAPERLESS_SECRET_KEY=$(random)"
	echo "PAPERLESS_ADMIN_PASSWORD=$(cat secrets/paperless-admin-password)"
	echo "PAPERLESS_DBPASS=$(cat secrets/paperless-db-password)"
} > env/paperless.env

echo "Generated a local CA, a server certificate and secrets in .local/."
