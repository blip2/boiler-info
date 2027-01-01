import os
import time
import minimalmodbus

from lockout import LockoutAlert
from outbox import Outbox

IO_ADDRESS = 1
METER_ADDRESS = 2
INTERVAL = 1  # seconds between readings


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


# Readings are queued on disk and sent to the server. See outbox.py.
outbox = Outbox("/queue/outbox.db", os.environ["INGEST_URL"], os.environ["INGEST_TOKEN"])
outbox.start()

# Lockout alerts are sent from here, not the server, so they don't depend on it. See lockout.py.
alert = None
if os.environ.get("NTFY_URL"):
    alert = LockoutAlert(os.environ["NTFY_URL"], os.environ.get("NTFY_TOKEN"))
    alert.start()
else:
    print("NTFY_URL is not set, so lockout alerts are off")

while True:
    started = time.monotonic()
    try:
        data = get_io_data()
        # Before reading the meter, so a meter fault can't stop an alert.
        if alert:
            alert.update(data["lockout"], data["running"], data["pressure"])
        data.update(get_meter_data())
    except minimalmodbus.ModbusException:
        time.sleep(1)
        continue

    outbox.add(time.time_ns(), data)
    # Once a second, or as fast as the devices answer if that is slower.
    time.sleep(max(0, INTERVAL - (time.monotonic() - started)))
