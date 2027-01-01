# Moving the boiler data to the server

Covers stages 1 to 5 of [PLAN.md](PLAN.md), and removing InfluxDB and Grafana from the Pi. Steps 1 to 9 are done. They describe the
Pi as it was before step 10.

## 1. Back up InfluxDB

On the Pi, in this repo's folder, with enough free disk space for a copy of `influxdb/`:

    git pull
    ./scripts/backup-influx.sh

Copy the `.tar.gz` to the server and test it there. This compares the number of readings per sensor:

    ./scripts/check-influx-backup.sh influx-DATE.tar.gz --keep

`--keep` leaves the restored copy running for step 4. The backup contains access tokens, so keep it private.
Also run `./export-grafana.py` on the Pi and review the result.

If the restored counts are **higher**, nothing is missing. InfluxDB's restore brings back readings that were deleted from the original.
In the 31 December 2026 backup these were electricity readings from 15 February 2024, which step 4 removes. For anything else, count
each day in both copies to find the days that differ.
If they are **lower**, stop: the backup is incomplete.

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
the app goes to the new stack:

    RequestHeader set X-Forwarded-Proto "https"
    ProxyPreserveHost On
    ProxyPass /ops/ http://127.0.0.1:9231/ops/
    ProxyPassReverse /ops/ http://127.0.0.1:9231/ops/
    ProxyPass /.well-known/oauth- http://127.0.0.1:9231/.well-known/oauth-

This needs `mod_headers`. Reload Apache, then sign in at <https://boiler.blip2.net/ops/>. Tariffs are entered
under Admin, one entry per date range.

To see the new Grafana before the switch: `ssh -L 9231:127.0.0.1:9231 SERVER`, then <http://localhost:9231/>.

## 4. Load the history

With the restored copy from step 1 running on the server, and TOKEN as printed by the check script:

    docker network connect server_default influx-restore
    docker compose exec -e INFLUX_TOKEN=TOKEN app \
      python manage.py import_influx --url http://influx-restore:8086 --org check

Then remove the electricity readings from 15 February 2024, before the meter was in regular use. Do this again after any repeat import:

    docker compose exec app python manage.py shell -c "
    from plant.models import Reading
    print(Reading.objects.filter(series__asset__name='Electricity meter', ts__date='2024-02-15').delete())"

The import can safely be repeated. Readings over a week old are thinned as they are loaded, and the Pi and the backup keep
the full detail. When finished: `docker rm -fv influx-restore`.

## 5. Send from the Pi

In the Pi's `.env`:

    INGEST_URL=https://boiler.blip2.net/ops/api/ingest/
    INGEST_TOKEN=token from step 3

    docker compose up -d --build poll
    docker compose logs -f poll

"Can't send readings" means it is queueing and will retry. Until step 10 the Pi also writes to InfluxDB.

Readings taken between the backup and this step are only in InfluxDB. Repeat steps 1 and 4 to fill the gap.

## 6. Load the spreadsheet

Do this after step 4, so that handwritten electricity readings are used only where the Pi has none.

Save the Google Sheet with File > Download > Microsoft Excel, and copy it to `server/` as `sheet.xlsx`. Then:

    docker compose cp sheet.xlsx app:/tmp/
    docker compose exec app python manage.py import_history /tmp/sheet.xlsx

This does not change the file. Repeat it with a fresh download to add new days. Days already loaded are never
changed; differences are listed instead. Corrections to known mistakes are in `server/data/corrections.csv`.

The older "Steam plant operation logs data" workbook is derived data, so it is not loaded. It has 10 days that the sheet lacks,
listed in [PLAN.md](PLAN.md). Until they are entered from the paper sheets, their gas counts as heating and kitchen use.

## 7. Connect Claude

In Claude, open Settings > Connectors, add a custom connector with the address `https://boiler.blip2.net/ops/mcp`, and sign in
with your account for this site when asked. The account needs the "add sheet" and "change sheet" permissions, or
superuser status.

Claude can then upload and look at scans, submit drafts and query the public data. It cannot approve anything. Only Claude can
connect, because the server accepts no other client. To disconnect it, delete its access and refresh tokens in the admin site.

If it won't connect, check that <https://boiler.blip2.net/.well-known/oauth-protected-resource/ops/mcp> shows JSON. If not, the
`/.well-known/oauth-` line is missing from Apache. If Claude reports an invalid `client_id`, `docker compose logs app`
has the reason on a line starting with "CIMD". Wait a minute after a failure before trying again.

## 8. Add paper sheets

1. Upload the scan at <https://boiler.blip2.net/ops/>. One PDF can hold several days.
   Or give the photos or PDF to Claude and ask it to add them. It uploads with a link that lasts 15 minutes, so it must be
   able to run commands and reach `boiler.blip2.net`: allow that address in Claude's network settings for code execution,
   or in the environment's network access for Claude Code on the web.
2. Ask Claude: "Read the new operations sheets in LMWS boiler data." Or tick the pages for a day and enter it by hand.
3. Open each draft, compare it with the scan, correct it and press Approve. This replaces what the spreadsheet had for the
   same meters on that date.

"Days without a sheet" on the same page lists past days that are in the records, or when the burner ran, and have no sheet or draft.

Always check the engine times by eye. An approved sheet can be corrected later: "Correct this sheet" starts a new draft.

Checks, crew and signatures are not recorded. Add new event types and engines in the admin site.

## 9. Switch the dashboards over

Compare the new dashboards with the old ones first, using the `ssh -L` tunnel from step 3. Then, in the Apache site, replace the
target of the existing `ProxyPass /` and `ProxyPassReverse /` lines with `http://127.0.0.1:9231/` and reload. To go back, restore the
old target. Links to individual old dashboards will stop working.

Dashboards are the files in `server/grafana/dashboards/`, so changes made in the browser are not kept. To change one, edit it in Grafana,
export the JSON and replace the file. Add a new one to `server/grafana/plugins/boiler-app/plugin.json` to show it in the sidebar. Anyone can query whatever Grafana can read, so never give its login more than `public_data`.

## 10. Remove InfluxDB and Grafana from the Pi

Before pulling, while the old containers are still running:

1. Make sure a final InfluxDB backup is stored off the Pi (step 1).
2. Check the old Grafana for alert rules: `./export-grafana.py` saves them in `grafana-config/alerting/`. The new poller
   only alerts on boiler lockout, so any others stop at this step.

Add this to `.env`, which turns on the lockout alerts:

    NTFY_URL=https://ntfy.blip2.net/lmws
    NTFY_TOKEN=token from `ntfy token add boiler-pi` on the ntfy server

Then:

    git pull
    docker compose up -d --build --remove-orphans
    docker compose logs -f poll

`--remove-orphans` removes the old `influxdb`, `grafana` and `grafana-ntfy` containers. Check that new readings reach the live
dashboard, then delete the `DOCKER_INFLUXDB_*` lines from `.env`.

The old data stays in `influxdb/` and `grafana/`. Delete those folders by hand once the final backup has been tested.

## Lockout alerts

The Pi sends an ntfy alert each time the lockout signal comes on:

- **High priority** if the burner was on in the 5 seconds before, so the lockout has stopped the boiler.
- **Low priority** (silent) otherwise. Lockouts are normal when starting, testing and shutting down.

It sends at most one every 3 minutes, except that a high priority alert goes straight away if the last one was low. Otherwise a
lockout within 3 minutes of the last alert is sent when the time is up. The code is in `lockout.py`.

## Daily tasks

Ofelia runs `python manage.py dailytasks` once a day: it thins old readings, clears expired sign-ins and
rebuilds the page below. Set the number of days
kept in full with `FULL_DETAIL_DAYS` in `.env`.

Ofelia finds jobs in every container on the host that has its labels, so only one should run. **If saor's is already running
on this server, set `COMPOSE_PROFILES=` to nothing in `.env`** before starting the stack. If a second one runs, jobs run twice. After
adding or changing a job, restart Ofelia and check that its log lists `server-dailytasks`.

## Engines and gas use

<https://boiler.blip2.net/analysis/> is a static page in `server/analysis/`, rebuilt by the daily tasks. To set it up, or to rebuild it straight
after approving sheets:

    cd server
    docker compose up -d --build
    docker compose restart nginx grafana     # the first time only, for the new address and links
    docker compose exec app python manage.py build_analysis

The server must be able to reach `archive-api.open-meteo.com` for daily temperatures. They are saved in `server/analysis/weather.json`, so the page
is still rebuilt when that site is down. If there is too little data, the command says so and leaves the last page in place.

The steam charts use the meter readings from 28 and 29 November 2025, already in the database. What the engines were doing is in
`server/plant/steam_trials.json`, which is public, so never put names or comments from the log sheets in it.
"Do they fit the other days?" uses those rates to predict the gas on every other day. Its assumptions, such as 2 hours to warm Bull, are in `server/plant/steam.py`.
The feed water, stroke rates and water meter figures in "Do the steam figures make sense?" are typed into the page, as they describe those two days only.

It uses days from 23 November 2024 with both gas and engine times, and lists the days that lack engine times. The method is described in
`server/plant/analysis.py`. Grafana's sidebar can't link to it, because Grafana looks for the address among its own pages.

## Backups of the new database

Dumps are written nightly to `server/backup/`. Copy that folder and `server/media/`, which holds the scans, off the server. To
restore a dump, start the stack with an empty database folder and the app stopped, create the login with `CREATE ROLE grafana;`,
load the dump, then start the app.

## Tests

    python -m unittest test_outbox test_lockout
    cd server && SECRET_KEY=test DEBUG=1 python manage.py test   # needs PostgreSQL; see POSTGRES_* in settings
