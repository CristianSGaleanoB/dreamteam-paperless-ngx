#!/bin/sh
# Runs inside a container, in the git-ignored .local folder. Local development
# only: the files are world-readable so every container user can read them.
set -eu

# env/paperless.env is written last, so it marks a complete set.
[ -f env/paperless.env ] && exit 0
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
subjectAltName=DNS:keycloak,DNS:search,DNS:acl
authorityKeyIdentifier=keyid
EOF
openssl x509 -req -days 365 -in server.csr -CA certs/ca.crt -CAkey ca.key \
  -CAcreateserial -extfile server.ext -out certs/server.crt 2>/dev/null
rm ca.key server.csr server.ext certs/ca.srl

random() { openssl rand -base64 32 | tr -d '\n'; }
for name in keycloak-admin-password django-search-secret acl-search-secret paperless-admin-password; do
  random > "secrets/$name"
done

echo "KC_BOOTSTRAP_ADMIN_PASSWORD=$(cat secrets/keycloak-admin-password)" > env/keycloak.env
echo "CandidatePagination__Key=$(random)" > env/search.env
echo "Acl__Search__Authentication__ClientSecret=$(cat secrets/acl-search-secret)" > env/acl.env
chmod 644 certs/* secrets/* env/*
{
  echo "PAPERLESS_SECRET_KEY=$(random)"
  echo "PAPERLESS_ADMIN_PASSWORD=$(cat secrets/paperless-admin-password)"
} > env/paperless.env

echo "Generated a local CA, a server certificate and secrets in .local/."
