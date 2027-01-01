# Boiler Modbus Logging

Logs and displays data from an iSMA-B-MIX18 I/O module and iEM3150 energy meter.

Written for the LMWS's 'new' boiler.

# How it fits together

The Pi runs one container, `poll`, which reads the sensors every second or so, queues the readings in `queue/` and sends them to
the server. Copy `env-example` to `.env`, fill it in, and run `docker compose up -d --build`.

The database, dashboards and data entry are on the server, in `server/`. See [PLAN.md](PLAN.md) for the design and
[RUNBOOK.md](RUNBOOK.md) for how it was set up and how to look after it.

# Authors

Ben Hussey <ben@blip2.net>
