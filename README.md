# Boiler Modbus Logging

A script and Influx/Grafana stack for logging and displaying data from a iSMA-B-MIX18 I/O module and iEM3150 energy meter.

Written for the LMWS's 'new' boiler.

# Backing up the Grafana config

`./export-grafana.py` saves the dashboards, data sources and alerting config from the running Grafana into `grafana-config/`, ready to review and commit. It asks for the Grafana admin password, or set `GRAFANA_TOKEN` to an Admin service account token.

Passwords and tokens are not exported, so the InfluxDB token has to be re-entered after a restore. The measurements in InfluxDB are not backed up by this.

# Authors

Ben Hussey <ben@blip2.net>

# Moving to the server

The data is moving off the Pi to a server. See [PLAN.md](PLAN.md) for the design and [RUNBOOK.md](RUNBOOK.md) for the steps.
