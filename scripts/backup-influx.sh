#!/bin/bash
# Back up the Pi's InfluxDB. Run on the Pi, from this repo's folder:
#   ./scripts/backup-influx.sh
# Then copy the .tar.gz to another machine and test it with check-influx-backup.sh.
set -euo pipefail
umask 077 # the backup contains the database's access tokens

name="influx-$(date +%Y%m%d-%H%M)"
trap 'docker exec influxdb rm -rf "/tmp/$name"; rm -rf "$name"' EXIT

# Fixed end time, so the counts match although new readings keep arriving.
stop=$(date -u +%Y-%m-%dT%H:%M:%SZ)

docker exec influxdb sh -c \
  'influx backup "/tmp/$1" -t "$DOCKER_INFLUXDB_INIT_ADMIN_TOKEN"' sh "$name"
docker cp "influxdb:/tmp/$name" "$name"

echo "Counting readings..."
echo "$stop" > "$name/count-stop.txt"
docker exec influxdb sh -c \
  'influx query --raw -o "$DOCKER_INFLUXDB_INIT_ORG" -t "$DOCKER_INFLUXDB_INIT_ADMIN_TOKEN" "$1"' sh \
  "from(bucket:\"data\") |> range(start:2020-01-01T00:00:00Z, stop:$stop) |> count() |> keep(columns:[\"_field\",\"_value\"])" \
  > "$name/counts.csv"
grep -q pressure "$name/counts.csv" || { echo "The count failed"; exit 1; }

tar czf "$name.tar.gz" "$name"
ls -lh "$name.tar.gz"
