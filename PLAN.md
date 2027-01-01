# Plan: one home for LMWS boiler data

Status: platform agreed 30 December 2026. Stages 1 to 5 are deployed; see [RUNBOOK.md](RUNBOOK.md).

## Target

```
 Museum                              Server (Docker Compose, behind Apache)
 ┌──────────────────────┐            ┌────────────────────────────────────────┐
 │ Modbus I/O + meter   │            │ app      Django: forms, review,        │
 │   ↓                  │  HTTPS     │          Pi ingest API, MCP endpoint   │
 │ poll.py → SQLite     │ ─────────→ │ db       PostgreSQL 18: everything     │
 │ (queue + 90 days)    │  outbound  │ grafana  public dashboards, alerts     │
 └──────────────────────┘  only      │ backup   nightly dump, copied off-site │
 Paper sheet → scan → Claude via MCP └────────────────────────────────────────┘
                       or web form → draft → a person approves → live
```

The Pi stops hosting InfluxDB and Grafana. PostgreSQL replaces InfluxDB, the Google Sheet and
the Looker Studio report's data source.

## What exists today

| Source | Covers | Notes |
|---|---|---|
| InfluxDB on the Pi | 23 Dec 2023 to now | One measurement, 25 fields. Electricity from 19 Feb 2024. No data in Aug 2024. Steam flow only for 20-29 Nov 2025 |
| Google Sheet, Raw Data | 28 Dec 2023 to 30 Dec 2026, still in use | Electricity and burner columns stop in Nov 2025 |
| Google Sheet, Historic Data | 2015 to Apr 2024 | Lancashire, Stone Vapor and Beel boilers, daily totals |
| Steam plant operation logs workbook | Dec 2023 to Jul 2025 | Has steaming start/end times, and 10 days missing from the sheet (8, 9, 26, 27, 28 Jul and 18 Oct 2024; 24-27 Jan 2025) |
| Scanned operations sheets | Zip from Aug 2025, then batches named 2025-12, 2026-02, 2026-06 and 2026-10 | Only the 2026-10 batch (days 130-138) has been read for this plan |
| Other | | Nov 2025 steam metering notes (kg/h per engine), water testing reports, half-hourly electricity file |

**There is no spreadsheet data in InfluxDB to de-duplicate.** The earlier merge was probably done in pandas.
The overlap is the other way round: burner hours, pump hours
and starts in the sheet are quantities the Pi data can produce. They should be recalculated, not imported.

**Volume is modest.** In 2026 the Pi logged on 46 days, about every 1.3 seconds. That is about 34 million values a
year, or 2.7 GB. After thinning (see below) it is about 4 million values and 330 MB.

## Platform

| | Recommended | Alternative | Why not the alternative |
|---|---|---|---|
| Database | PostgreSQL 18 | TimescaleDB | Smaller still (about 180 MB a year), but its compression is not open source, and it complicates restores and upgrades |
| | | Keep InfluxDB 2, add Postgres | Smallest change, with built-in Pi replication, but leaves two databases and awkward joins |
| Data entry | Django | NocoDB, Baserow or Directus | Quick for tables; poor fit for the engine grid, meter continuity checks and draft approval |
| Dashboards | Grafana | Metabase | Better for ad hoc tables, weaker for live data and alerts. Can be added later on the same database |
| Pi link | `poll.py` + SQLite queue | Telegraf or MQTT | More parts, and the pulse-counter reset logic would still need custom code |

Django, Postgres and the backup container match the existing repos. Follow the same shape: bind
mounts, web port on `127.0.0.1`, Apache for TLS.

## Data model

Every number is a timestamped row in one key-value table, whether it came from the Pi, a paper sheet or the spreadsheet.
Adding a sensor, meter or engine needs a row in the admin site, not a code change.

- **reading**: `series, ts, value, quality`. The key is `(series, ts)`, with one partition a year. Quality is 0 for measured,
  1 if the time is estimated and 2 if the value was corrected. On and off are 1 and 0.
- **asset**: a boiler, engine or meter.
- **series**: one quantity of an asset, with its unit, whether it is public, and the name the Pi sends it under. Its
  kind says how to add it up:

  | Kind | Meaning | Examples |
  |---|---|---|
  | gauge | The value at a moment | Pressure, temperature, kW |
  | counter | A running total | Gas, water and electricity meters |
  | state | On or off | Burner, feed pump, engine running |
  | amount | A quantity to add up | Water treatment, circulated water, the older boilers' daily totals |

- **log_entry**: time and text. Burner times, valve changes, test runs, comments and corrections. Always private.
- **event_type**, **operating_day**: what a day was for. Readings are matched to it by time, from 04:00 to 04:00.
- **sheet**: a paper sheet as read, waiting for approval or approved.
- **tariff**: unit rates, levy and VAT for a range of dates, entered from bills. Overlapping ranges are refused,
  and costs use the rate in force on the day.

Checks, crew and the inspector's name are not recorded.

**Full detail for a week, then changes only.** Each night, readings older than `FULL_DETAIL_DAYS` are reduced to those that
moved by more than the series' tolerance, at least one a minute, and the last before any gap. On 24 October 2026
this kept 12% of the values. Burner time, pump time and energy use were unchanged. Because the kept readings are unevenly
spaced, work out energy from the meter reading, not from an average of kW.

**Engine strokes later.** Add an `amount` series called "Strokes" to the engine, and send 1 for each stroke (or 10 for a
batch of ten). Strokes and sheet times can cover the same day. A view that works out running time from strokes should
be added when there is a sensor. Repeated doses of water treatment already work the same way.

**Meter reading times.** Sheets do not say when meters were read. The first and last times on the sheet are used, or 09:00
and 16:30, and the readings are marked as estimated. Handwritten electricity readings are kept only for
days when the Pi has none.

Usage, cost and efficiency are calculated in views and never typed in. Circulating water is separated from
steaming feed: a warm-up can put 30-70 m³ through the feed meter without making steam. Dashboards show only
the steaming feed (`feed_steamed_m3`), and leave it blank when the amount circulated is not known.

## Getting sheets in

1. Upload the scan to the app, or give it to Claude to upload, and ask Claude to read the new sheets.
2. Claude calls the MCP server for the page images, the form definition and previous readings.
3. Claude submits a **draft**. The server validates it and returns any queries.
4. A person compares the draft with the scan and approves it. MCP has no approve tool.

The same form works by hand, on a phone, without Claude. Unattended extraction through the Claude API can
be added later and would produce the same drafts.

MCP tools: `get_form`, `upload_scan`, `list_scans`, `get_scan_page`, `get_previous_readings`, `submit_draft`, `list_drafts`, `query_data`.
Sign-in uses OAuth, and only Claude is accepted as a client. Claude cannot replace a draft that a person has edited.

Checks, chosen from problems in the sample sheets and sheet data:

- Start matches the previous stop, and meters never run backwards. On 23 October one feed-water digit is
  unclear, and the next day's start settles it as 3966.632.
- Usage is in the normal range for the day type.
- Burner times and pressures agree with the Pi's data (100 psi is 6.9 bar).
- Engine periods are compared with the usual timetable. The grid is often photographed at an angle, so
  shading can appear beside the wrong engine name. **Always confirm this section by eye.**
- Tannin tally against softened water used (70 ml per 1,000 litres).

The importer must also accept freeform pages (days 133 and 134), two dates on one day number (133), and
engines not on the form (Allen, 29 December). A form V1.8 could add a diesel engine row and a burner on/off table.

The paper sheets remain the formal record. This database is a working copy.

## Pi

- Write each reading to SQLite first, then send batches over HTTPS. Delete only after the server
  confirms, and keep 90 days anyway. Resending a batch is harmless.
- Commit every few seconds, because power may be cut when the plant is switched off.
- Send unsent data on the next start-up.
- Mark readings taken before the clock is synchronised. A Pi without a clock battery that starts offline will
  record the wrong time; a small RTC module fixes this.
- Discard the 3276.7 values from the disconnected `temp2` and `temp3` inputs.
- Alert through ntfy on lockout, and when data stops while the plant should be running.

## Dashboards

| Dashboard | Replaces |
|---|---|
| Live boiler | Boiler Data |
| Operating day, or several days together: pressure, burner, pump and engine periods, with a list of days to choose from | New. The log is private, so it is on the review page and in the admin instead |
| Usage and cost: date range picker, cost of each day coloured by type, gas used by the boiler against gas used between operating days, gas per burner hour, and totals | Looker Studio report and the Usage tab |
| Engines: hours and runs | New. Estimated steam can be added from the November 2025 metering |
| Lockouts: each one that happened with the burner on | New |
| Engines and gas use, at `/analysis/`: a static page, because it fits a model to the data | New |
| Boiler Controls Debugging: the last hour in full detail | Existing equivalents |

Dashboards are kept as files in this repo. `server/grafana/plugins/boiler-app` lists them in Grafana's sidebar.

Anonymous Grafana visitors can query anything its database login can read, not just what is on a panel. So
Grafana's login gets read access **only** to the `public_data` views, with no names, signatures, scans or
free-text comments.

Fix while porting: "Total Runtime" divides by 3660 instead of 3600, so it reads 1.6% low. Hours
copied from it into the sheet are low too.

## Clean-up during import

Only the Google Sheet is loaded. The logs workbook is derived data, so it is left out, and the 10 days found only there will be
reviewed when the paper records have been scanned again. The workbook rows below matter only if it is loaded with `--workbook`.

The importer applies the corrections in `server/data/corrections.csv` and notes the original value in the log.
Burner and pump figures are not imported, because the Pi's data gives them.

| Where | Problem |
|---|---|
| Historic, 2026-04-03 | Almost certainly 2016 |
| Raw, 30 Mar 2024 end | Electricity 258; the next reading suggests 311 |
| Raw, 23 Nov 2024 | Feed pump hours and both start counts repeat the previous day |
| Raw, 18-19 Sep 2025 | Softened water starts on the 19th below the previous day's end |
| Raw, from Oct 2024 | Electricity readings rounded to 10 kWh. The daily use typed beside them is precise, so it sets the end reading |
| Logs workbook, 19 Jun 2024 | Holds the readings for 14 Jun 2024 |
| Logs workbook, 24 Jun 2024 | Holds the gas reading for 24 May 2024 |
| Logs workbook, 20 Mar 2024 | Holds the readings for 20 Oct 2024 |
| Logs workbook, 24 Feb 2024 end | Gas 239340; the sheet has 239240, which fits the next reading |
| Raw against Usage | Costs differ for the same day, and Raw applies one tariff to every date |
| Raw, before Nov 2024 | Gas costed at 6.054p/kWh, but bills show 4.052p. Costs are recalculated from the tariffs |

## Gas volume to energy

Bills use m³ × 1.02264 × calorific value ÷ 3.6. The calorific value changes daily: bills seen so far range from
39.0 to 39.6, or 11.08 to 11.25 kWh per m³. The spreadsheet uses a fixed 11.1868. Store the value by date
from bills, using 39.2 where there is none.

## Electricity costs

Tariffs hold separate day and night rates. On the contract to November 2025, night was midnight to 06:00. Check the
hours for the contract from December 2025. Its capacity charge has already risen once, so check fixed charges each April.
Cost electricity by time of use from the Pi's meter readings, and use the day rate where only sheet readings exist.
Fixed charges are recorded but not added to the cost of a steaming day.

## Shared gas meter

One gas meter supplies the boiler, the heating and the café kitchen.
A coil with steam from the main 40 psi line heats the feed tank, usually to 60-70°C. The tank is open and uninsulated,
in the main steam hall, and holds about 1,000 litres (1.54 x 0.63 m, 1.05 m deep, from the draft operations manual). Only Triple and Waddon return condensate to it; the other engines' is contaminated and goes to
the drain, as does what some of the steam traps on the pipes let out.

- Gas between operating days is reported as "other site use", never as steaming.
- Gas on an operating day is an upper limit for the boiler, since heating and kitchen use is included.
  Comparing it with burner hours, summer against winter, allows an estimate of the difference.
- Recent bills list smart meter readings for almost every day. Import them as supplier readings, for two uses:
  checking the handwritten sheets, and measuring heating and kitchen use on days without steam.
- In October 2026 the sheets matched the supplier's end-of-day readings to within 0.5 m³ on all three operating
  days. Other days averaged about 10 m³, against 490-530 m³ on a steam day.
- Winter needs its own comparison, because heating use is higher. A separate boiler gas meter is only worth
  considering if that proves too uncertain.
- Bills and sheets together suggest these averages for other gas use per day: December 2024 about 42 m³, January
  2025 68 m³, February 58 m³, March 30 m³; December 2025 24 m³. Daily readings for 1-18 December 2025
  show almost none on Mondays and Wednesdays and 27-51 m³ on other days, so compare by month and weekday.
- Do not import supplier readings from 26 February to 29 November 2024. They fell up to 8,300 m³ behind the meter, then
  caught up by 30 November.

The Looker Studio totals do not make this split. They add up both the start and end rows, so gas cost
(£55,615) includes heating and kitchen gas used between operating days. "Gas (m3)" (70.6 million) is the
sum of the meter readings themselves, and "Record Count" (259) counts rows, not days. The new totals will
therefore be lower, and that is expected.

## Stages

1. **Protect.** Back up InfluxDB and copy it off the Pi. Export the Grafana configuration. Rotate credentials.
   *Done when the backup has been restored elsewhere and row counts match.*
2. **Server and Pi.** Bring up the stack, load the InfluxDB history, and send to both old and new.
   *Done when a steaming weekend matches in both, including with the network unplugged and after a power cut.*
3. **History.** Import the sheet and workbook, and apply corrections.
   *Done when daily totals match the sheet, apart from listed corrections.*
4. **Data entry.** Build the forms, review page and MCP. Use days 130-138 as the test set.
   *Done when all nine are approved. The sheet then becomes read-only.*
5. **Dashboards.** Build, compare with the originals, then point `boiler.blip2.net` at the new Grafana. The app
   is at `boiler.blip2.net/ops/`.
   *Done when both old dashboards can be switched off.*
6. **Backlog and retirement.** Enter the remaining scans, newest first. Remove InfluxDB and Grafana from the Pi,
   and keep the final backup.

Until stage 5 the existing dashboards keep working, and the Pi can go back to the old setup.

## Backups

Nightly database dump, copied off the server with the scans. Test a restore before stage 6.
