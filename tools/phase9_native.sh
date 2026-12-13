#!/usr/bin/env bash
# Run each checkout against its own Unix-socket database within its private directory.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
umask 077
phase9_python="${P9_PYTHON:-.venv-p9/bin/python}"
phase9_postgres="${P9_PG_BIN:-$PWD/private/pg16/bin}"
phase9_home="$PWD/private/native-v5"
export P9_ACCOUNTS_FILE="$phase9_home/accounts.json"
if [[ ! -x "$phase9_postgres/pg_ctl" ]]; then
    printf '%s\n' 'Set P9_PG_BIN to the PostgreSQL 16 bin directory.' >&2
    exit 2
fi
phase9_port="${P9_PORT:-8839}"
mkdir -p "$phase9_home" "$PWD/private/inbox"
chmod 700 "$PWD/private" "$phase9_home" "$PWD/private/inbox"
case "${1:-}" in
    stop)
        if [[ -s "$phase9_home/db/postmaster.pid" ]]; then
            "$phase9_postgres/pg_ctl" -D "$phase9_home/db" -m fast -w stop
        fi
        exit 0 ;;
    start|init) ;;
    *) printf '%s\n' 'Usage: tools/phase9_native.sh {init|start|stop}' >&2; exit 2 ;;
esac
if [[ ! -f "$phase9_home/db/PG_VERSION" ]]; then
    "$phase9_postgres/initdb" -D "$phase9_home/db" --no-locale -E UTF8 --auth-local=trust --auth-host=reject --username=p9admin
fi
if [[ ! -s "$phase9_home/socket.path" ]]; then
    mktemp -d /private/tmp/telecom-p9.socket.XXXXXXXX > "$phase9_home/socket.path"
fi
read -r phase9_socket < "$phase9_home/socket.path"
if [[ ! "$phase9_socket" =~ ^/private/tmp/telecom-p9[.]socket[.][a-zA-Z0-9]{8}$ || -L "$phase9_socket" ]]; then
    printf '%s\n' 'Invalid Phase 9 socket directory' >&2
    exit 2
fi
# macOS can purge the socket directory during a restart. Only recreate a missing entry.
if [[ ! -e "$phase9_socket" ]]; then
    mkdir -m 700 "$phase9_socket"
fi
if [[ ! -d "$phase9_socket" || ! -O "$phase9_socket" || "$(stat -f '%Lp' "$phase9_socket")" != 700 ]]; then
    printf '%s\n' 'Private socket ownership or mode is invalid.' >&2
    exit 2
fi
if ! "$phase9_postgres/pg_ctl" -D "$phase9_home/db" status >/dev/null; then
    "$phase9_postgres/pg_ctl" -D "$phase9_home/db" -l "$phase9_home/postgres.log" \
        -o "-c listen_addresses='' -c unix_socket_directories='$phase9_socket' -c unix_socket_permissions=0700 -p 55439" -w start
fi
P9_DB_SOCKET="$phase9_socket" P9_RUNTIME_DIR="$phase9_home" "$phase9_python" -B -m app.provision
if [[ "$1" == init ]]; then
    exit 0
fi
export P9_DATABASE_URL_FILE="$phase9_home/runtime.dsn"
export P9_TOKEN_KEY_FILE="$phase9_home/token.key"
exec "$phase9_python" -B -m uvicorn app.main:create_app --factory --host 127.0.0.1 --port "$phase9_port" --no-access-log
