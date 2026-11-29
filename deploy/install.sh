#!/usr/bin/env bash
#
# Install or upgrade the MemoryLink server on a systemd Linux host.
#
# Run as root from a checkout of https://github.com/rsnel/memorylink-server:
#   sudo deploy/install.sh
#
# On a fresh install the data goes to /var/lib/memorylink and the server
# listens on 127.0.0.1:8000 (override with DATA_DIR=... PORT=... HOST=...).
# On an upgrade the data directory, host and port of the installed service
# are kept, /etc/memorylink.env is never touched, and the data is preserved.
# The service is enabled but not started on a fresh install, so you can edit
# /etc/memorylink.env first.
set -euo pipefail

if [ "$(id -u)" -ne 0 ]; then
    echo "Run this script as root." >&2
    exit 1
fi

REPO_ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
INSTALL_DIR=${INSTALL_DIR:-/opt/memorylink}
UNIT=${UNIT:-/etc/systemd/system/memorylink.service}
ENV_FILE=${ENV_FILE:-/etc/memorylink.env}
DEFAULT_DATA_DIR=/var/lib/memorylink
SERVICE_USER=memorylink
SERVICE_GROUP=memorylink
PYTHON=${PYTHON:-python3}

if ! command -v "$PYTHON" >/dev/null 2>&1; then
    echo "Python 3 not found; install python3 and python3-venv." >&2
    exit 1
fi
if ! "$PYTHON" -c 'import venv' >/dev/null 2>&1; then
    echo "The Python venv module is missing; install python3-venv." >&2
    exit 1
fi

# ---- settings of an existing installation -------------------------------

# Value of KEY=... in a systemd Environment= line (last one wins).
unit_env() {
    sed -n -E "s/^[[:space:]]*Environment=\"?$1=([^\" ]*)\"?.*/\1/p" "$2" | tail -n 1
}
# Value of KEY=... in an env file (last one wins).
env_file_value() {
    sed -n -E "s/^[[:space:]]*(export[[:space:]]+)?$1=[\"']?([^\"' #]*)[\"']?.*/\2/p" "$2" | tail -n 1
}

UPGRADE=0
OLD_DATA_DIR=""
OLD_HOST=""
OLD_PORT=""
OLD_RW=""
if [ -f "$UNIT" ]; then
    UPGRADE=1
    OLD_DATA_DIR=$(unit_env MEMORYLINK_DATA_DIR "$UNIT")
    exec_line=$(grep -E '^[[:space:]]*ExecStart=' "$UNIT" | tail -n 1 || true)
    OLD_HOST=$(printf '%s\n' "$exec_line" | sed -n -E 's/.*--host[ =]([^ ]+).*/\1/p')
    OLD_PORT=$(printf '%s\n' "$exec_line" | sed -n -E 's/.*--port[ =]([0-9]+).*/\1/p')
    OLD_RW=$(sed -n -E 's/^[[:space:]]*ReadWritePaths=(.*)$/\1/p' "$UNIT" | tail -n 1)
fi
ENV_DATA_DIR=""
if [ -f "$ENV_FILE" ]; then
    ENV_DATA_DIR=$(env_file_value MEMORYLINK_DATA_DIR "$ENV_FILE")
fi

# Explicit DATA_DIR/HOST/PORT win; then the installed service; then defaults.
# The data directory in the unit is only its default: /etc/memorylink.env
# overrides it, so that is the directory the server really uses.
UNIT_DATA_DIR=${DATA_DIR:-${OLD_DATA_DIR:-$DEFAULT_DATA_DIR}}
DATA_DIR=${DATA_DIR:-${ENV_DATA_DIR:-$UNIT_DATA_DIR}}
HOST=${HOST:-${OLD_HOST:-127.0.0.1}}
PORT=${PORT:-${OLD_PORT:-8000}}
case "$PORT" in
    ''|*[!0-9]*) echo "Invalid port: $PORT" >&2; exit 1 ;;
esac
case "$DATA_DIR" in
    /*) ;;
    *) echo "The data directory must be an absolute path: $DATA_DIR" >&2; exit 1 ;;
esac

# Writable paths: keep what the installed unit had, and make sure the data
# directory (and the unit's default one) are in it.
RW_PATHS=${OLD_RW:-$UNIT_DATA_DIR}
for dir in "$UNIT_DATA_DIR" "$DATA_DIR"; do
    case " $RW_PATHS " in
        *" $dir "*|*" -$dir "*) ;;
        *) RW_PATHS="$RW_PATHS $dir" ;;
    esac
done

if [ "$UPGRADE" -eq 1 ]; then
    echo "Upgrading: data in $DATA_DIR, listening on $HOST:$PORT (kept from the installed service)."
else
    echo "Installing: data in $DATA_DIR, listening on $HOST:$PORT."
fi

if ! getent group "$SERVICE_GROUP" >/dev/null; then
    groupadd --system "$SERVICE_GROUP"
fi
if ! id -u "$SERVICE_USER" >/dev/null 2>&1; then
    useradd --system --gid "$SERVICE_GROUP" \
        --home-dir "$INSTALL_DIR" --no-create-home \
        --shell /usr/sbin/nologin "$SERVICE_USER"
fi

install -d -m 0755 "$INSTALL_DIR"
install -d -m 0750 -o "$SERVICE_USER" -g "$SERVICE_GROUP" "$DATA_DIR"

# Replace the application code but never the data directory.
rm -rf "$INSTALL_DIR/server"
install -d -m 0755 "$INSTALL_DIR/server"
tar -C "$REPO_ROOT" \
    --exclude='./data' --exclude='./.venv' --exclude='./.git' \
    --exclude='__pycache__' \
    -cf - . | tar -C "$INSTALL_DIR/server" -xf -

"$PYTHON" -m venv "$INSTALL_DIR/server/.venv"
"$INSTALL_DIR/server/.venv/bin/pip" install --upgrade pip
"$INSTALL_DIR/server/.venv/bin/pip" install -r "$INSTALL_DIR/server/requirements.txt"

chown -R root:root "$INSTALL_DIR"
chown -R "$SERVICE_USER:$SERVICE_GROUP" "$DATA_DIR"
chmod 0750 "$DATA_DIR"

if [ ! -e "$ENV_FILE" ]; then
    install -m 0640 -g "$SERVICE_GROUP" \
        "$REPO_ROOT/deploy/memorylink.env.example" "$ENV_FILE"
    if [ "$DATA_DIR" != "$DEFAULT_DATA_DIR" ]; then
        sed -i -E "s|^MEMORYLINK_DATA_DIR=.*|MEMORYLINK_DATA_DIR=$DATA_DIR|" "$ENV_FILE"
    fi
fi

# The unit from the repository, with this installation's data directory,
# host, port and writable paths. If that changes the installed unit, the old
# one is kept as a backup.
new_unit=$(mktemp)
trap 'rm -f "$new_unit"' EXIT
sed -E \
    -e "s|^Environment=MEMORYLINK_DATA_DIR=.*|Environment=MEMORYLINK_DATA_DIR=$UNIT_DATA_DIR|" \
    -e "s|--host [^ ]+|--host $HOST|" \
    -e "s|--port [0-9]+|--port $PORT|" \
    -e "s|^ReadWritePaths=.*|ReadWritePaths=$RW_PATHS|" \
    "$REPO_ROOT/deploy/memorylink.service" >"$new_unit"
if [ "$UNIT_DATA_DIR" != "$DEFAULT_DATA_DIR" ] || [ "$DATA_DIR" != "$DEFAULT_DATA_DIR" ]; then
    # StateDirectory= would create an unused /var/lib/memorylink.
    sed -i -E '/^StateDirectory(Mode)?=/d' "$new_unit"
fi
if [ -f "$UNIT" ] && ! cmp -s "$new_unit" "$UNIT"; then
    cp -p "$UNIT" "$UNIT.bak"
    echo "Updated $UNIT (previous version saved as $UNIT.bak)."
fi
install -m 0644 "$new_unit" "$UNIT"
systemctl daemon-reload
systemctl enable memorylink.service

cat <<EOF

MemoryLink server installed.

  Code:  $INSTALL_DIR/server
  Data:  $DATA_DIR
  Env:   $ENV_FILE
  Unit:  $UNIT
EOF

if [ "$UPGRADE" -eq 1 ]; then
    cat <<EOF

Restart the service to run the new code:
  systemctl restart memorylink
EOF
    exit 0
fi

cat <<EOF

Next steps:
  1. Review /etc/memorylink.env (data path, optional MEMORYLINK_GITHUB_REPO).
  2. Install the Apache site from deploy/apache2-memorylink.conf and obtain a
     TLS certificate for your domain.
  3. Start the service:  systemctl start memorylink
  4. Check logs:         journalctl -u memorylink -f
  5. Health check:       curl http://$HOST:$PORT/api/health

The service listens on $HOST:$PORT; expose it through Apache.
EOF
