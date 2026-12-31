# Moving the boiler data to the server

Covers stages 1 to 3 of [PLAN.md](PLAN.md). Nothing here changes the current dashboards.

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
      python manage.py import_influx --url http://influx-restore:8086 --org check

It can safely be repeated. Readings over a week old are thinned as they are loaded, and the Pi and the backup keep
the full detail. When finished: `docker rm -fv influx-restore`.

## 5. Send from the Pi

In the Pi's `.env`:

    INGEST_URL=https://boiler.blip2.net/ops/api/ingest/
    INGEST_TOKEN=token from step 3

    docker compose up -d --build poll
    docker compose logs -f poll

"Can't send readings" means it is queueing and will retry. The Pi still writes to InfluxDB as before. To go
back, empty `INGEST_URL` and run `docker compose up -d poll`.

Readings taken between the backup and this step are only in InfluxDB. Repeat steps 1 and 4 to fill the gap.

## 6. Load the spreadsheet

Do this after step 4, so that handwritten electricity readings are used only where the Pi has none.

Save the Google Sheet with File > Download > Microsoft Excel, and copy it to `server/` as `sheet.xlsx`, along with the older
"Steam plant operation logs data" workbook as `logs.xlsx`. Then:

    docker compose cp sheet.xlsx app:/tmp/ && docker compose cp logs.xlsx app:/tmp/
    docker compose exec app python manage.py import_history /tmp/sheet.xlsx --workbook /tmp/logs.xlsx

This does not change either file. Repeat it with a fresh download to add new days. Days already loaded are never
changed; differences are listed instead. Corrections to known mistakes are in `server/data/corrections.csv`.

## 7. Add a paper sheet

Claude reads the scan and writes it as JSON. Load it as a draft, using your file in place of `day.json`:

    docker compose exec -T app python manage.py add_sheet - < day.json

It lists anything that doesn't fit the days around it. Open the draft in the admin site under "Sheets", compare it with
the scan, correct it if needed and save. Then select it in the list and choose "Approve and add to the records". This
replaces what the spreadsheet had for the same meters on that date.

Do not commit these files, because comments can name people. Every field except `date` is optional:

    {
      "date": "2026-10-24", "end_date": null, "day_number": 131, "event_type": "Steam up",
      "title": "", "form_version": "V1.7",
      "readings": {
        "gas": {"start": 303286.8, "stop": 303812.8},
        "feed": {"start": 3966.632, "post_circulating": null, "pre_blowdown": 3972.959, "post_blowdown": 3973.586},
        "softened": {"start": 465.068, "pre_blowdown": 469.776, "post_blowdown": 470.377}
      },
      "engine_runs": [{"engine": "Bull", "start": "14:00", "end": "14:30", "kind": "run"}],
      "log": [
        {"time": "09:20", "text": "Burner on"},
        {"time": "09:50", "text": "Crown opened full", "boiler_psi": 100, "line_psi": 38}
      ],
      "treatment_70ml": 3, "treatment_1000ml": null, "comments": "",
      "unclear": ["Anything hard to read, for the approver to check"]
    }

`treatment_70ml` and `treatment_1000ml` are the tallies on the form. An engine run's `kind` is `run` or `test`. Times before
04:00 mean after midnight. Leave out checks, crew and signatures. Add new event types and engines in the admin site.

## Backups of the new database

Readings are thinned nightly by the `tasks` container; `docker compose logs tasks` shows how many were removed. Set the
number of days kept in full with `FULL_DETAIL_DAYS` in `.env`.

Dumps are written nightly to `server/backup/`. Copy that folder off the server. To restore one, start the stack
with an empty database folder and the app stopped, create the login with `CREATE ROLE grafana;`, load the dump,
then start the app.

## Tests

    python -m unittest test_outbox
    cd server && SECRET_KEY=test DEBUG=1 python manage.py test   # needs PostgreSQL; see POSTGRES_* in settings
