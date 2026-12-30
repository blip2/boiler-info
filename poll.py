import os
import time
import minimalmodbus
import influxdb_client

from outbox import Outbox

bucket = os.environ["DOCKER_INFLUXDB_INIT_BUCKET"]
org = os.environ["DOCKER_INFLUXDB_INIT_ORG"]
client = influxdb_client.InfluxDBClient(
    url=f"http://{os.environ['DOCKER_INFLUXDB_INIT_HOST']}:{os.environ['DOCKER_INFLUXDB_INIT_PORT']}",
    token=os.environ["DOCKER_INFLUXDB_INIT_ADMIN_TOKEN"],
    org=org,
)
write_api = client.write_api(write_options=influxdb_client.client.write_api.SYNCHRONOUS)

IO_ADDRESS = 1
METER_ADDRESS = 2


def expandRegister(value):
    return [x == "1" for x in "{0:05b}".format(value)[::-1]]


def buildRegister(value):
    return int("".join([str(int(x)) for x in value]), 2)


io_device = minimalmodbus.Instrument(os.environ["SERIAL_DEVICE"], IO_ADDRESS)

meter_device = minimalmodbus.Instrument(os.environ["SERIAL_DEVICE"], METER_ADDRESS)


def get_io_data():
    di = io_device.read_register(15)
    dis = expandRegister(di)

    pulse5 = io_device.read_long(30, functioncode=4)
    if not dis[2] and pulse5:
        io_device.write_long(30, 0)
        pulse5 = io_device.read_long(30, functioncode=4)

    ui1 = io_device.read_register(70, number_of_decimals=3)  # mV
    pressure = (float(ui1)-0.7)/0.325  # convert from 4-20mA signal across ~190 Ohm
    ui2 = io_device.read_register(73, number_of_decimals=1)  # C
    temp1 = float(ui2)
    ui3 = io_device.read_register(75, number_of_decimals=1)  # C
    temp2 = float(ui3)
    ui4 = io_device.read_register(77, number_of_decimals=1)  # C
    temp3 = float(ui4)
    ui5 = io_device.read_register(78, number_of_decimals=1)  # mV
    damper = float(ui5)

    data = {
        "running": dis[0],
        "lockout": dis[1],
        "feedpump": dis[2],
        "pressure": pressure,
        "temp1": temp1,
        "temp2": temp2,
        "temp3": temp3,
    }

    return data


def get_meter_data():
    meter_longs = {
        "i1": 2999,
        "i2": 3001,
        "i3": 3003,
        "v12": 3019,
        "v23": 3021,
        "v31": 3023,
        "v1": 3027,
        "v2": 3029,
        "v3": 3031,
        "kw1": 3053,
        "kw2": 3055,
        "kw3": 3057,
        "kw": 3059,
        "hz": 3109,
        "kWh": 45099,
    }

    meter_output = {}

    for key in meter_longs:
        meter_output[key] = meter_device.read_float(meter_longs[key])

    return meter_output

def push_data(data, ts):
    p = influxdb_client.Point.from_dict(
        {
            "measurement": "boiler",
            "fields": data,
            "time": ts,
        },
        influxdb_client.WritePrecision.NS,
    )
    write_api.write(bucket=bucket, org=org, record=p)


# Readings also go to the server when INGEST_URL is set. See outbox.py.
outbox = None
if os.environ.get("INGEST_URL"):
    outbox = Outbox("/queue/outbox.db", os.environ["INGEST_URL"], os.environ["INGEST_TOKEN"])
    outbox.start()

count = 0
influx_ok = True
while True:
    try:
        data = {}
        if count > 4:
            data.update(get_io_data())
            count = 0
        data.update(get_meter_data())
    except minimalmodbus.ModbusException:
        time.sleep(1)
        continue

    ts = time.time_ns()
    if outbox:
        outbox.add(ts, data)
    try:
        push_data(data, ts)
        influx_ok = True
    except Exception as e:
        # Without the queue, exit and let Docker restart us, as before.
        if not outbox:
            raise
        if influx_ok:
            print(f"Can't write to InfluxDB: {e}")
        influx_ok = False
    count += 1
    time.sleep(1)
