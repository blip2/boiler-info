# Moving the boiler data to the server

Covers stages 1 and 2 of [PLAN.md](PLAN.md). Nothing here changes the current dashboards.

## 1. Back up InfluxDB

On the Pi, in this repo's folder, with enough free disk space for a copy of `influxdb/`:

    git pull
    ./scripts/backup-influx.sh

Copy the `.tar.gz` to the server and test it there. This compares the number of readings per sensor:

    ./scripts/check-influx-backup.sh influx-DATE.tar.gz --keep

`--keep` leaves the restored copy running for step 4. The backup contains access tokens, so keep it private.
Also run `./export-grafana.py` on the Pi and review the result.

## 2. Replace the InfluxDB token

Do this after the backup. On the Pi:

    docker exec -it influxdb influx auth list -t CURRENT_TOKEN
    docker exec -it influxdb influx auth create --all-access --org pi -t CURRENT_TOKEN

1. Put the new token in `.env` as `DOCKER_INFLUXDB_INIT_ADMIN_TOKEN`, then run `docker compose up -d poll`.
2. Put it in Grafana's InfluxDB data source too.
3. Check that the dashboards still update.
4. Delete the old token: `influx auth delete --id OLD_ID -t NEW_TOKEN`.

## 3. Start the server stack

    cd server
    cp example.env .env      # set every "changeme"; use different passwords
    docker compose up -d --build
    docker compose exec app python manage.py createsuperuser
    docker compose exec app python manage.py load_tariffs
    docker compose exec app python manage.py device_token boiler-pi   # shown once

In the Apache site for `boiler.blip2.net`, add these **above** the existing `ProxyPass /` line, so only
`/ops/` goes to the new stack:

    RequestHeader set X-Forwarded-Proto "https"
    ProxyPreserveHost On
    ProxyPass /ops/ http://127.0.0.1:9231/ops/
    ProxyPassReverse /ops/ http://127.0.0.1:9231/ops/

This needs `mod_headers`. Reload Apache, then sign in at <https://boiler.blip2.net/ops/>. Tariffs are entered
there, one entry per date range.

To see the new Grafana before the switch: `ssh -L 9231:127.0.0.1:9231 SERVER`, then <http://localhost:9231/>.

## 4. Load the history

With the restored copy from step 1 running on the server, and TOKEN as printed by the check script:

    docker network connect server_default influx-restore
    docker compose exec -e INFLUX_TOKEN=TOKEN app \
      python manage.py import_influx boiler-pi --url http://influx-restore:8086 --org check

It can safely be repeated. When finished: `docker rm -fv influx-restore`.

## 5. Send from the Pi

In the Pi's `.env`:

    INGEST_URL=https://boiler.blip2.net/ops/api/ingest/
    INGEST_TOKEN=token from step 3

    docker compose up -d --build poll
    docker compose logs -f poll

"Can't send readings" means it is queueing and will retry. The Pi still writes to InfluxDB as before. To go
back, empty `INGEST_URL` and run `docker compose up -d poll`.

Readings taken between the backup and this step are only in InfluxDB. Repeat steps 1 and 4 to fill the gap.

## Backups of the new database

Dumps are written nightly to `server/backup/`. Copy that folder off the server. To restore one, start the stack
with an empty database folder and the app stopped, create the login with `CREATE ROLE grafana;`, load the dump,
then start the app.

## Tests

    python -m unittest test_outbox
    cd server && SECRET_KEY=test DEBUG=1 python manage.py test   # needs PostgreSQL; see POSTGRES_* in settings
