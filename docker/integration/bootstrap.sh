#!/usr/bin/env bash
# Start the integration profile (Label Studio + INCEpTION, pinned by digest) and wait until
# both remote APIs answer.  Reads secrets from docker/.env (see docker/.env.example).
set -euo pipefail
cd "$(dirname "$0")/.."
[ -f .env ] || { echo "docker/.env missing: cp docker/.env.example docker/.env and edit it" >&2; exit 2; }
set -a; . ./.env; set +a

# 1. INCEpTION admin password as a bcrypt hash
HASH=$(docker run --rm -e PW="$INCEPTION_PASSWORD" python:3.12-slim sh -c \
  'pip -q install --disable-pip-version-check bcrypt >/dev/null 2>&1 && python -c "import bcrypt,os;print(bcrypt.hashpw(os.environ[\"PW\"].encode(),bcrypt.gensalt(10)).decode())"')
sed "s|__BCRYPT_HASH__|${HASH}|" integration/inception/settings.properties.template > integration/inception/settings.properties

# 2. start the tools
docker compose -f compose.yaml --profile integration up -d labelstudio inception

# 3. wait for the APIs
LS="http://127.0.0.1:${LS_PORT:-8080}"; INC="http://127.0.0.1:${INCEPTION_PORT:-8081}"
for i in $(seq 1 120); do
  curl -fs "$LS/health" >/dev/null 2>&1 && \
  curl -fs -u "$INCEPTION_USER:$INCEPTION_PASSWORD" "$INC/api/aero/v1/projects" 2>/dev/null | grep -q '"messages"' && break
  sleep 3
done
echo "Label Studio : $LS"
echo "INCEpTION    : $INC"
echo "export LS_URL=$LS LS_TOKEN=\$LS_TOKEN INCEPTION_URL=$INC INCEPTION_USER=$INCEPTION_USER INCEPTION_PASSWORD=\$INCEPTION_PASSWORD"
