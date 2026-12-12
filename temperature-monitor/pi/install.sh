#!/usr/bin/env bash
set -euo pipefail

if [[ $EUID -ne 0 ]]; then
    echo 'Run this installer with sudo on the Raspberry Pi.' >&2
    exit 1
fi

source_dir=$(cd -- "$(dirname -- "$0")" && pwd)
destination=/opt/temperature-monitor
account=temperature-monitor
database=temperature_monitor

apt-get update
apt-get install -y bluez postgresql python3-venv libpq5
systemctl enable --now bluetooth.service postgresql.service

if ! id "$account" >/dev/null 2>&1; then
    useradd --system --no-create-home --shell /usr/sbin/nologin "$account"
fi
if [[ $(runuser -u postgres -- psql -XAtqc "SELECT 1 FROM pg_roles WHERE rolname = '$account'") != 1 ]]; then
    runuser -u postgres -- createuser --login "$account"
fi
if [[ $(runuser -u postgres -- psql -XAtqc "SELECT 1 FROM pg_database WHERE datname = '$database'") != 1 ]]; then
    runuser -u postgres -- createdb --owner="$account" "$database"
fi

install -d "$destination"
install -m 0644 "$source_dir"/{collector.py,schema.sql,requirements.txt} "$destination/"
python3 -m venv "$destination/.venv"
"$destination/.venv/bin/pip" install -r "$destination/requirements.txt"
runuser -u "$account" -- psql -X -v ON_ERROR_STOP=1 -d "$database" -f "$destination/schema.sql"

install -m 0644 "$source_dir/temperature-monitor.service" /etc/systemd/system/
systemctl daemon-reload
systemctl enable temperature-monitor.service
systemctl restart temperature-monitor.service
