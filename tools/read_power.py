#!/usr/bin/env python3
"""Read power from every INA3221 and INA260 the Pico finds, on every I2C bus.

The Pico must be running firmware/pico_power/main.py as main.py. This script runs on
the computer connected to it over USB and uses the firmware's "read" command.
Any number of sensors at any address on any bus are picked up automatically.

Examples:
    python3 read_power.py --once
    python3 read_power.py --shunt 0.1
    python3 read_power.py --channel-shunt i2c0.2=0.01
    python3 read_power.py --channel-shunt i2c0.0x41.2=0.01
    python3 read_power.py --interval 5 --csv power_log.csv
"""

import argparse
import csv
import json
import math
import re
import sys
import time
from datetime import datetime
from pathlib import Path

try:
    import serial
    from serial.tools import list_ports
except ImportError:
    sys.exit("pyserial is missing. Install it with: python3 -m pip install pyserial")

RASPBERRY_PI_USB_VID = 0x2E8A
CSV_FIELDS = [
    "timestamp", "bus", "sensor", "address", "channel", "voltage_V", "current_A", "power_W"
]
# Sensor entries in the Pico's reply look like "ina3221_0x40" or "ina260_0x45".
SENSOR_KEY = re.compile(r"^(ina3221|ina260)_0x([0-9a-fA-F]{1,2})$")


def parse_args():
    parser = argparse.ArgumentParser(description="Read power from all Pico sensor channels.")
    parser.add_argument("--port", help="Serial port, such as /dev/ttyACM0 (default: auto-detect)")
    parser.add_argument("--baud", type=int, default=115200, help="Serial baud rate")
    parser.add_argument(
        "--shunt",
        type=float,
        default=0.05,
        help="INA3221 shunt resistance in ohms (default: 0.05)",
    )
    parser.add_argument(
        "--channel-shunt",
        action="append",
        default=[],
        metavar="BUS[.ADDR].CH=OHMS",
        help=(
            "Override one INA3221 channel. i2c0.2=0.01 sets channel 2 of every INA3221 "
            "on i2c0; i2c0.0x41.2=0.01 sets only the one at 0x41. Can be repeated."
        ),
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=3.0,
        help="Seconds between readings (default: 3)",
    )
    parser.add_argument("--once", action="store_true", help="Take one reading and exit")
    parser.add_argument("--csv", type=Path, help="Append readings to this CSV file")
    parser.add_argument("--timeout", type=float, default=5.0, help="Seconds to wait for the Pico")
    args = parser.parse_args()

    if args.shunt <= 0:
        parser.error("--shunt must be greater than 0")
    if args.interval <= 0:
        parser.error("--interval must be greater than 0")

    # Keys are (bus, address or None, channel); None means every INA3221 on that bus.
    args.channel_shunts = {}
    for item in args.channel_shunt:
        try:
            key, value = item.split("=", 1)
            parts = key.split(".")
            if len(parts) == 2:
                bus_name, address, channel = parts[0], None, parts[1]
            elif len(parts) == 3:
                bus_name, address, channel = parts[0], int(parts[1], 16), parts[2]
            else:
                raise ValueError
            ohms = float(value)
        except ValueError:
            parser.error(f"Invalid --channel-shunt value: {item}")
        if ohms <= 0:
            parser.error(f"Shunt resistance must be greater than 0: {item}")
        args.channel_shunts[(bus_name, address, channel)] = ohms

    return args


def find_port():
    ports = list(list_ports.comports())
    picos = [port.device for port in ports if port.vid == RASPBERRY_PI_USB_VID]

    if len(picos) == 1:
        return picos[0]

    available = ", ".join(port.device for port in ports) or "none"
    if picos:
        sys.exit(f"Found more than one Pico: {', '.join(picos)}. Choose one with --port.")
    sys.exit(f"No Pico found. Available serial ports: {available}. Choose one with --port.")


def request_reading(connection, timeout):
    connection.reset_input_buffer()
    connection.write(b"read\n")
    connection.flush()

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        line = connection.readline().decode("utf-8", errors="replace").strip()
        if not line:
            continue

        try:
            reply = json.loads(line)
        except json.JSONDecodeError:
            continue

        if isinstance(reply, dict) and any(
            isinstance(value, dict) and "found" in value for value in reply.values()
        ):
            return reply

    raise TimeoutError("No valid reply from the Pico")


def find_sensors(bus_data):
    """Yield (sensor type, address, entry) for every sensor on a bus, by address."""
    sensors = []
    for key, entry in bus_data.items():
        match = SENSOR_KEY.match(key)
        if match and isinstance(entry, dict):
            sensors.append((match.group(1), int(match.group(2), 16), entry))
    return sorted(sensors, key=lambda sensor: (sensor[1], sensor[0]))


def shunt_for(channel_shunts, default_shunt, bus_name, address, channel):
    return channel_shunts.get(
        (bus_name, address, channel),
        channel_shunts.get((bus_name, None, channel), default_shunt),
    )


def extract_channels(reply, default_shunt, channel_shunts):
    rows = []
    problems = []

    for bus_name, bus_data in sorted(reply.items()):
        if not isinstance(bus_data, dict):
            continue
        if bus_data.get("error"):
            problems.append(f"{bus_name}: {bus_data['error']}")

        for kind, address, entry in find_sensors(bus_data):
            label = f"{bus_name} {kind.upper()} 0x{address:02x}"
            if not entry.get("ok"):
                # Some firmware versions list absent sensors as "not found".
                if entry.get("error") != "not found":
                    problems.append(f"{label}: {entry.get('error', 'unknown error')}")
                continue

            if kind == "ina3221":
                channels = sorted(entry["data"].items(), key=lambda item: int(item[0]))
                for channel, values in channels:
                    shunt_ohms = shunt_for(
                        channel_shunts, default_shunt, bus_name, address, channel
                    )
                    voltage_v = values["bus_voltage_V"]
                    current_a = values["shunt_voltage_mV"] / 1000 / shunt_ohms
                    rows.append(
                        {
                            "bus": bus_name,
                            "sensor": "INA3221",
                            "address": f"0x{address:02x}",
                            "channel": channel,
                            "voltage_V": voltage_v,
                            "current_A": current_a,
                            "power_W": voltage_v * current_a,
                        }
                    )
            else:
                values = entry["data"]
                current_a = values["current_mA"] / 1000
                # The INA260 power register is unsigned, so keep the current's direction.
                power_w = math.copysign(values["power_mW"] / 1000, current_a)
                rows.append(
                    {
                        "bus": bus_name,
                        "sensor": "INA260",
                        "address": f"0x{address:02x}",
                        "channel": "-",
                        "voltage_V": values["bus_voltage_V"],
                        "current_A": current_a,
                        "power_W": power_w,
                    }
                )

    return rows, problems


def print_rows(timestamp, rows, problems, reply):
    print(f"\n{timestamp}")
    print(
        f"{'Bus':<6} {'Sensor':<8} {'Addr':<5} {'Ch':<3} "
        f"{'Voltage (V)':>12} {'Current (A)':>12} {'Power (W)':>11}"
    )
    print("-" * 64)

    for row in rows:
        print(
            f"{row['bus']:<6} {row['sensor']:<8} {row['address']:<5} {row['channel']:<3} "
            f"{row['voltage_V']:>12.3f} {row['current_A']:>12.3f} {row['power_W']:>11.3f}"
        )

    if not rows:
        print("No sensors found.")
        for bus_name, bus_data in sorted(reply.items()):
            if isinstance(bus_data, dict):
                found = ", ".join(bus_data.get("found", [])) or "nothing"
                print(f"  {bus_name} I2C scan: {found}")

    for problem in problems:
        print(f"Read error: {problem}", file=sys.stderr)


def check_csv_header(path):
    """Stop before appending to a log whose columns don't match this script's."""
    if not path.exists() or path.stat().st_size == 0:
        return
    with path.open(newline="", encoding="utf-8") as existing:
        header = next(csv.reader(existing), [])
    if header != CSV_FIELDS:
        sys.exit(
            f"{path} has different columns ({', '.join(header)}). "
            "Log to a new CSV file."
        )


def append_csv(path, timestamp, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    needs_header = not path.exists() or path.stat().st_size == 0

    with path.open("a", newline="", encoding="utf-8") as output:
        writer = csv.DictWriter(output, fieldnames=CSV_FIELDS)
        if needs_header:
            writer.writeheader()
        for row in rows:
            writer.writerow({"timestamp": timestamp, **row})


def main():
    args = parse_args()
    if args.csv:
        check_csv_header(args.csv)
    port = args.port or find_port()

    try:
        with serial.Serial(port, args.baud, timeout=0.2, write_timeout=2) as connection:
            print(f"Connected to {port}. INA3221 default shunt: {args.shunt} ohm.")
            while True:
                reply = request_reading(connection, args.timeout)
                timestamp = datetime.now().isoformat(timespec="seconds")
                rows, problems = extract_channels(reply, args.shunt, args.channel_shunts)
                print_rows(timestamp, rows, problems, reply)

                if args.csv:
                    append_csv(args.csv, timestamp, rows)
                if args.once:
                    return
                time.sleep(args.interval)
    except KeyboardInterrupt:
        print("\nStopped.")
    except (serial.SerialException, TimeoutError) as error:
        sys.exit(f"Could not read from {port}: {error}")


if __name__ == "__main__":
    main()
