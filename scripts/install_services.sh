#!/usr/bin/env bash
set -euo pipefail

: "${PREFIX:?Run this script in Termux}"
: "${PALAZZO_PYTHON:?Set this to your Python virtual environment inside PRoot}"
distro=${PALAZZO_DISTRO:-ubuntu}
project=$(cd -- "$(dirname -- "$0")/.." && pwd -P)
export SVDIR="$PREFIX/var/service"
bash_path=$(command -v bash)

[[ -f "$project/.env" ]] || { echo 'Create and fill in .env first.' >&2; exit 1; }
proot-distro login --bind "$project:/app" "$distro" -- "$PALAZZO_PYTHON" -B -c 'import scrapling.fetchers'

install_worker() {
    local service="$SVDIR/$1" module=$2
    mkdir -p -- "$service" "$project/runtime"
    {
        printf '#!%s\n' "$bash_path"
        printf 'exec proot-distro login --bind %q %q -- /bin/sh -c %q sh %q %q\n' \
            "$project:/app" "$distro" 'cd /app && exec "$1" -B -u "$2"' "$PALAZZO_PYTHON" "$module"
    } > "$service/run.new"
    chmod 700 "$service/run.new"
    mv -- "$service/run.new" "$service/run"
    sv-enable "$1"
    sv -w 15 up "$service"
    sv status "$service"
}

install_worker palazzo-district district_alerts.py
install_worker palazzo-district-seats district_seats.py
install_worker palazzo-seat-delivery seat_delivery.py
install_worker palazzo-bms-listings bms_palazzo_listings.py
install_worker palazzo-bms-seats bms_palazzo_seats.py
