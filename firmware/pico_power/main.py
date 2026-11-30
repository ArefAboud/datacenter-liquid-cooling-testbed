"""Raspberry Pi Pico firmware (MicroPython): read every INA3221 and INA260 on both I2C buses.

Copy this file to the Pico as main.py (for example with Thonny or mpremote). Send "read" followed by a newline over USB
serial and the Pico replies with one JSON line:

    {"i2c0": {"found": ["0x40", "0x41"],
              "ina3221_0x40": {"ok": true, "data": {"1": {...}, "2": {...}, "3": {...}}},
              "ina260_0x41":  {"ok": true, "data": {...}}},
     "i2c1": {...}}

Every bus is rescanned on each "read", so sensors can be added or removed
without changing this file. Each device is identified by its die ID register,
not by its address, so any address works for either type.
"""

import json
import sys

from machine import I2C, Pin

# I2C bus number and GPIO pins for each bus. Change these to match the wiring.
BUSES = {
    "i2c0": {"id": 0, "sda": 4, "scl": 5},
    "i2c1": {"id": 1, "sda": 2, "scl": 3},
}
I2C_FREQ = 400_000

MANUFACTURER_ID_REG = 0xFE
DIE_ID_REG = 0xFF
TI_MANUFACTURER_ID = 0x5449
INA3221_DIE_ID = 0x322  # die ID register bits 15-4
INA260_DIE_ID = 0x227
INA_ADDRESSES = range(0x40, 0x50)


def read_u16(i2c, address, register):
    data = i2c.readfrom_mem(address, register, 2)
    return (data[0] << 8) | data[1]


def to_signed(value):
    return value - 0x10000 if value & 0x8000 else value


def identify(i2c, address):
    """Return "ina3221", "ina260" or None for anything else."""
    try:
        if read_u16(i2c, address, MANUFACTURER_ID_REG) != TI_MANUFACTURER_ID:
            return None
        die_id = read_u16(i2c, address, DIE_ID_REG) >> 4
    except OSError:
        return None
    if die_id == INA3221_DIE_ID:
        return "ina3221"
    if die_id == INA260_DIE_ID:
        return "ina260"
    return None


def read_ina3221(i2c, address):
    data = {}
    for channel in (1, 2, 3):
        shunt_reg = 0x01 + 2 * (channel - 1)
        # Both registers hold a signed value in bits 15-3.
        shunt = to_signed(read_u16(i2c, address, shunt_reg)) >> 3
        bus = to_signed(read_u16(i2c, address, shunt_reg + 1)) >> 3
        data[str(channel)] = {
            "shunt_voltage_mV": shunt * 0.04,  # 40 uV per bit
            "bus_voltage_V": bus * 0.008,  # 8 mV per bit
        }
    return data


def read_ina260(i2c, address):
    return {
        "current_mA": to_signed(read_u16(i2c, address, 0x01)) * 1.25,
        "bus_voltage_V": read_u16(i2c, address, 0x02) * 0.00125,
        "power_mW": read_u16(i2c, address, 0x03) * 10,
    }


READERS = {"ina3221": read_ina3221, "ina260": read_ina260}


def open_buses():
    buses = {}
    for name, pins in BUSES.items():
        try:
            buses[name] = I2C(
                pins["id"], sda=Pin(pins["sda"]), scl=Pin(pins["scl"]), freq=I2C_FREQ
            )
        except Exception as error:
            buses[name] = "could not open bus: %s" % error
    return buses


def read_bus(i2c):
    try:
        found = i2c.scan()
    except OSError as error:
        return {"found": [], "error": "scan failed: %s" % error}

    result = {"found": ["0x%02x" % address for address in found]}
    for address in found:
        if address not in INA_ADDRESSES:
            continue
        kind = identify(i2c, address)
        if kind is None:
            continue
        key = "%s_0x%02x" % (kind, address)
        try:
            result[key] = {"ok": True, "data": READERS[kind](i2c, address)}
        except OSError as error:
            result[key] = {"ok": False, "error": "I2C error: %s" % error}
    return result


def read_all(buses):
    reply = {}
    for name, i2c in buses.items():
        if isinstance(i2c, str):
            reply[name] = {"found": [], "error": i2c}
        else:
            reply[name] = read_bus(i2c)
    return reply


def main():
    buses = open_buses()
    while True:
        line = sys.stdin.readline()
        if not line:
            continue
        command = line.strip().lower()
        if command == "read":
            print(json.dumps(read_all(buses)))
        elif command:
            print(json.dumps({"error": "unknown command: %s" % command}))


main()
