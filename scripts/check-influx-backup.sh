#!/bin/bash
# Restore a backup into a throwaway InfluxDB and compare its counts with the original's.
# Run on the server or a laptop, not the Pi:
#   ./scripts/check-influx-backup.sh influx-20270101-1200.tar.gz [--keep]
# --keep leaves the restored copy running, ready for import_influx, or to look into a difference.
set -euo pipefail

file=$(realpath "$1")
box=influx-restore
if docker container inspect "$box" >/dev/null 2>&1; then
  echo "A container called $box already exists. Remove it first: docker rm -fv $box"
  exit 1
fi
work=$(mktemp -d)
cleanup() { rm -rf "$work"; [ "${keep:-}" ] || docker rm -fv "$box" >/dev/null 2>&1 || true; }
trap cleanup EXIT

tar xzf "$file" -C "$work"
backup=$(ls -d "$work"/influx-*)
stop=$(cat "$backup/count-stop.txt")

docker run -d --name "$box" -p 127.0.0.1:8087:8086 influxdb:2 >/dev/null
for _ in $(seq 60); do docker exec "$box" influx ping >/dev/null 2>&1 && break; sleep 1; done
docker cp "$backup" "$box:/tmp/backup"
token=$(openssl rand -hex 24)
docker exec "$box" influx setup --force --username check --password "$token" --org check \
  --bucket check --token "$token" >/dev/null
docker exec "$box" influx restore /tmp/backup --bucket data --org pi --new-org check -t "$token"

# InfluxDB's CSV to "field count" lines, finding the columns from the header.
count() {
  tr -d '\r' | awk -F, '
    /^#/ || NF < 3 { next }
    /_field/ { for (i = 1; i <= NF; i++) { if ($i == "_field") f = i; if ($i == "_value") v = i }; next }
    f && v { print $f, $v }' | sort
}
docker exec "$box" influx query --raw -o check -t "$token" \
  "from(bucket:\"data\") |> range(start:2020-01-01T00:00:00Z, stop:$stop) |> count() |> keep(columns:[\"_field\",\"_value\"])" \
  > "$work/restored.csv"
if [ "${2:-}" = "--keep" ]; then
  keep=1
  echo "InfluxDB is at http://127.0.0.1:8087, organisation 'check', token: $token"
  echo "It holds all the data without encryption. When finished: docker rm -fv $box"
fi
count < "$backup/counts.csv" > "$work/a"
count < "$work/restored.csv" > "$work/b"
if [ ! -s "$work/a" ] || ! diff "$work/a" "$work/b"; then
  echo "FAILED: the restored counts differ from the original (<)"
  echo "If the restored counts are higher, readings deleted from the original have probably come back."
  echo "See step 1 of RUNBOOK.md."
  exit 1
fi
cat "$work/b"
echo "OK: every count matches"
