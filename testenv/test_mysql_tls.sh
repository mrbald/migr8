#!/usr/bin/env bash
# Exercise TLS on the pinned MySQL and MariaDB images used by dbctl.sh.
set -euo pipefail

repo="$(cd "$(dirname "$0")/.." && pwd)"
python="$repo/.venv/bin/python"
work="$(mktemp -d)"
container=""
cleanup() {
    if [[ -n "$container" ]]; then docker rm -fv "$container" >/dev/null; fi
    rm -rf "$work"
}
trap cleanup EXIT
cd "$work"

cat > ca.ext <<'EOF'
basicConstraints=critical,CA:TRUE
keyUsage=critical,keyCertSign,cRLSign
subjectKeyIdentifier=hash
EOF
cat > server.ext <<'EOF'
basicConstraints=critical,CA:FALSE
keyUsage=critical,digitalSignature,keyEncipherment
extendedKeyUsage=serverAuth
subjectKeyIdentifier=hash
authorityKeyIdentifier=keyid,issuer
subjectAltName=DNS:localhost
EOF
for ca in trusted unrelated; do
    openssl req -new -newkey rsa:2048 -nodes -keyout "$ca.key" -out "$ca.csr" \
        -subj "/CN=migr8 test $ca CA" 2>/dev/null
    openssl x509 -req -in "$ca.csr" -signkey "$ca.key" -days 2 -extfile ca.ext -out "$ca.pem"
done
openssl req -new -newkey rsa:2048 -nodes -keyout server.key -out server.csr \
    -subj '/CN=localhost' 2>/dev/null
openssl x509 -req -in server.csr -CA trusted.pem -CAkey trusted.key -CAcreateserial \
    -days 2 -extfile server.ext -out server.pem
# The database uid must be able to read its temporary key inside the container.
chmod 644 server.key

for fixture in mysql mariadb mariadb-plaintext; do
    engine="${fixture%-plaintext}"
    if [[ "$engine" == mysql ]]; then
        prefix=MYSQL
        socket_option=--ssl-mode=DISABLED
    else
        prefix=MARIADB
        socket_option=--skip-ssl
    fi
    options=(--ssl-ca=/tmp/migr8-ca.pem --ssl-cert=/tmp/migr8-server.pem
        --ssl-key=/tmp/migr8-server.key --require-secure-transport=ON)
    if [[ "$fixture" == mariadb-plaintext ]]; then options=(--skip-ssl); fi
    image="$(docker inspect --format '{{.Image}}' "migr8-$engine")"
    container="$(docker create --tmpfs /var/lib/mysql --publish 127.0.0.1::3306 \
        -e "${prefix}_ROOT_PASSWORD=migr8_tls_root_test" -e "${prefix}_DATABASE=migr8_test" \
        -e "${prefix}_USER=migr8_test" -e "${prefix}_PASSWORD=migr8_tls_test" \
        "$image" "${options[@]}" --sync-binlog=1)"
    docker cp trusted.pem "$container:/tmp/migr8-ca.pem"
    docker cp server.pem "$container:/tmp/migr8-server.pem"
    docker cp server.key "$container:/tmp/migr8-server.key"
    docker start "$container" >/dev/null
    ready=""
    for ((attempt=0; attempt<120; attempt++)); do
        if [[ "$(docker exec -e MYSQL_PWD=migr8_tls_root_test "$container" "$engine" \
            --protocol=socket "$socket_option" -uroot -Nse 'SELECT @@skip_networking' 2>/dev/null)" == 0 ]]; then
            ready=yes
            break
        fi
        sleep 1
    done
    if [[ -z "$ready" ]]; then echo "$engine TLS fixture failed to start" >&2; exit 1; fi
    address="$(docker port "$container" 3306/tcp)"
    port="${address##*:}"
    cat > migr8.toml <<EOF
[database]
adapter = "$engine"
dsn = "localhost:$port"
user = "migr8_test"
target_schema = "migr8_test"
[$engine]
tls_ca = "trusted.pem"
[lock]
provider = "named"
timeout_seconds = 10
EOF
    export MIGR8_PASSWORD=migr8_tls_test
    if [[ "$fixture" == mariadb-plaintext ]]; then
        "$python" - <<'PY'
from pathlib import Path
from pymysql.err import OperationalError
from migr8.adapters import create
from migr8.config import load
from migr8.errors import ConnectionSetupError

try:
    create(load(Path("migr8.toml"))).connect()
except ConnectionSetupError as exc:
    cause = exc.__cause__
    if not isinstance(cause, OperationalError) or cause.args[0] != 2026:
        raise
    print("required TLS rejected a server configured without TLS")
else:
    raise SystemExit("required TLS connected to a plaintext server")
PY
        docker rm -fv "$container" >/dev/null
        container=""
        continue
    fi
    "$python" "$repo/migr8" migrate --manifest "$repo/examples/mysql/manifest.toml"
    "$python" "$repo/migr8" validate --manifest "$repo/examples/mysql/manifest.toml"
    "$python" - <<'PY'
import ssl
from pathlib import Path
from migr8.adapters import create
from migr8.config import load
from migr8.errors import ConnectionSetupError

original = Path("migr8.toml").read_text()
for changed, label in (("127.0.0.1", "hostname"), ("unrelated.pem", "CA")):
    path = Path("bad.toml")
    old = "localhost" if label == "hostname" else "trusted.pem"
    path.write_text(original.replace(old, changed))
    try:
        create(load(path)).connect()
    except ConnectionSetupError as exc:
        cause = exc
        while cause is not None and not isinstance(cause, ssl.SSLCertVerificationError):
            cause = cause.__cause__ or cause.__context__
        if cause is None:
            raise
        print(f"rejected invalid TLS {label}")
    else:
        raise SystemExit(f"accepted invalid TLS {label}")
PY
    docker rm -fv "$container" >/dev/null
    container=""
done
