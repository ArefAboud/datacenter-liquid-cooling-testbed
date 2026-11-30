import sys
import re
import csv
import math
import time
import json
import queue
from collections import deque
import shlex
import socket
import errno
import paramiko
import serial
import threading
import numpy as np
from datetime import datetime
from PyQt5 import QtWidgets, QtCore
import pyqtgraph as pg

# PWM protocol for the pump/fan signal generators: pwm_uart.py in the same
# folder as this file (pw_uart.py is also accepted).
import os
import importlib

PWM_MODULE_NAMES = ("pwm_uart", "pw_uart")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
PWMModule = None
PWMError = Exception
format_hz = str
PWM_IMPORT_ERROR = None
_pwm_errors = []
for _name in PWM_MODULE_NAMES:
    try:
        _pwm = importlib.import_module(_name)
        PWMModule, PWMError, format_hz = _pwm.PWMModule, _pwm.PWMError, _pwm.format_hz
        break
    except Exception as exc:
        _pwm_errors.append(f"{_name}.py: {exc}")
else:
    PWM_IMPORT_ERROR = "; ".join(_pwm_errors)

NAN = float("nan")

# ================= CONFIG =================
# Settings below describe the UC Davis test bench. Adapt the server count, COM
# ports, NI MAX task names, sensor lists, and scaling to your own hardware.

NUM_SERVERS = 6
CPUS_PER_SERVER = 2  # CPU sockets per server; CPU 1 = the lowest package/physical id

# SSH logins for the servers, server 1 first, read from servers.json next to this
# file (copy servers.example.json and fill it in; servers.json is excluded from
# version control). Each entry is passed directly to paramiko's
# SSHClient.connect(), so use only connect() arguments (hostname, username,
# password, port, key_filename, ...). The password is also used for sudo on the
# server, so the account needs sudo rights.
SERVERS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "servers.json")


def load_server_configs(path=SERVERS_FILE):
    """Read the server logins, or stop with a message saying how to create the file."""
    if not os.path.exists(path):
        sys.exit(f"Missing {path}. Copy servers.example.json to servers.json and "
                 f"enter each server's address, username, and password.")
    with open(path, encoding="utf-8") as f:
        configs = json.load(f)
    if not isinstance(configs, list) or len(configs) != NUM_SERVERS:
        sys.exit(f"{path} must list exactly {NUM_SERVERS} servers (NUM_SERVERS), server 1 first.")
    return configs


SERVER_CONFIGS = load_server_configs()

# ---------- BMC sensors (ipmitool sdr list, every 5 s) ----------
# Every numeric sensor server 1 reports, as (sensor name, unit). PS1/PS2 Input
# Power are logged as psu_1/psu_2 and are not repeated here. A listed sensor a
# server doesn't report logs nan; numeric sensors a server reports that aren't
# listed are named once in the status box. Delete lines to log fewer.
IPMI_SENSORS = [
    ("System Airflow", "CFM"),
    ("BB P0 VR Temp", "C"),
    ("Front Panel Temp", "C"),
    ("PCH Temp", "C"),
    ("BB P1 VR Temp", "C"),
    ("BB BMC Temp", "C"),
    ("BB M.2 Temp", "C"),
    ("BB OCP Temp", "C"),
    ("1U HSBP Temp", "C"),
    ("Riser 1 Temp", "C"),
    ("Riser 3 Temp", "C"),
    ("MTT CPU1", "%"),
    ("MTT CPU2", "%"),
    ("Exit Air Temp", "C"),
] + [(f"System Fan {n}{side}", "RPM") for n in range(1, 9) for side in "AB"] + [
    ("PS1 Curr Out %", "%"),
    ("PS2 Curr Out %", "%"),
    ("PS1 Temperature", "C"),
    ("PS2 Temperature", "C"),
    ("P0 D1 Thm Ctrl %", "%"),
    ("P1 D1 Thm Ctrl %", "%"),
    ("P0 D1 DTS Th Mgn", "C"),
    ("P0 D1 Abs Temp", "C"),
    ("P1 D1 DTS Th Mgn", "C"),
    ("P1 D1 Abs Temp", "C"),
    ("NVMe 1 Thr Mgn", "C"),
    ("NVMe 2 Thr Mgn", "C"),
    ("DIMM Thrm Mrgn 1", "C"),
    ("DIMM Thrm Mrgn 2", "C"),
    ("DIMM Thrm Mrgn 3", "C"),
    ("DIMM Thrm Mrgn 4", "C"),
    ("Agg Therm Mgn 1", "C"),
    ("Agg Therm Mgn 2", "C"),
    ("BB +12.0V_R", "V"),
    ("BB +3.3V Vbat", "V"),
    ("P0 VR Ctrl Temp", "C"),
    ("P1 VR Ctrl Temp", "C"),
    ("P0 VR Mgn", "C"),
    ("P1 VR Mgn", "C"),
    ("P0 DIMM VR Mgn 1", "C"),
    ("P0 DIMM VR Mgn 2", "C"),
    ("P1 DIMM VR Mgn 1", "C"),
    ("P1 DIMM VR Mgn 2", "C"),
    ("P0 D1 DTS Temp", "C"),
    ("P1 D1 DTS Temp", "C"),
    ("Vccio P0 VR Mgn", "C"),
    ("Vccio P1 VR Mgn", "C"),
]
IPMI_PSU_SENSORS = {"PS1 Input Power": "psu_1", "PS2 Input Power": "psu_2"}

# DIMM temperature = DIMM_MAX_TEMP_C + the BMC's DIMM thermal margin. The margin
# is negative while the DIMMs are below the limit (-39 -> 85 - 39 = 46 °C). The
# raw margins are logged as well, so a run can be recalculated later.
# 85 °C is the usual DDR4 RDIMM case limit (95 °C for extended-temperature
# parts). Confirm it from the DIMM part number (server_scripts/dimm_limit_check.sh).
DIMM_MAX_TEMP_C = 85.0
DIMM_MARGIN_SENSORS = [f"DIMM Thrm Mrgn {n}" for n in range(1, 5)]
IPMI_INTERVAL_S = 5.0

# ---------- SSH link recovery ----------
# A dropped server link is reconnected automatically: first try right away,
# then every 5 s, doubling up to 60 s. After 3 failed reads in a row on a link
# that still looks open, it is reconnected too. While a link is down its
# columns log nan, never the last value.
SSH_RECONNECT_MIN_S = 5
SSH_RECONNECT_MAX_S = 60
SSH_FAILS_BEFORE_RECONNECT = 3
# At the start of each stress step, an unreachable server is retried this many
# times, this far apart; if it still can't be reached it sits that step out and
# the test carries on with the others.
STRESS_CONNECT_TRIES = 3
STRESS_CONNECT_RETRY_S = 10
# Status box lines kept on screen (everything is also written to the events file).
STATUS_MAX_LINES = 2000

# Startup check on each server: load the IPMI driver, make it load at boot (if
# that file is missing), and report any missing tool with its apt package.
IPMI_MODULES_CONF = "/etc/modules-load.d/ipmi.conf"
REQUIRED_TOOLS = {"sensors": "lm-sensors", "stress-ng": "stress-ng", "ipmitool": "ipmitool"}


def preflight_command(password):
    """Shell command for the startup check. Root steps run in one sudo call."""
    as_root = (
        "modprobe -a ipmi_devintf ipmi_si || echo MODPROBE_FAILED; "
        f"if [ ! -f {IPMI_MODULES_CONF} ]; then "
        f"printf 'ipmi_devintf\\nipmi_si\\n' > {IPMI_MODULES_CONF} && echo CREATED_MODULES_CONF; fi"
    )
    tools = " ".join(REQUIRED_TOOLS)
    return (
        f"echo {shlex.quote(password)} | sudo -S sh -c {shlex.quote(as_root)}; "
        f"for t in {tools}; do command -v $t >/dev/null || echo MISSING:$t; done"
    )


def preflight_messages(server, stdout, stderr):
    """Turn the startup check's output into status-box messages."""
    messages = []
    if "incorrect password" in stderr or "Sorry, try again" in stderr:
        messages.append(f"Server {server}: sudo rejected the password in servers.json.")
    elif "MODPROBE_FAILED" in stdout:
        messages.append(f"Server {server}: couldn't load the IPMI driver (ipmi_si); PSU and BMC readings will be missing.")
    if "CREATED_MODULES_CONF" in stdout:
        messages.append(f"Server {server}: set the IPMI driver to load at boot ({IPMI_MODULES_CONF}).")
    missing = re.findall(r"MISSING:(\S+)", stdout)
    if missing:
        packages = " ".join(REQUIRED_TOOLS.get(tool, tool) for tool in missing)
        messages.append(
            f"Server {server}: missing {', '.join(missing)}. Install with: "
            f"sudo apt install -y {packages}"
        )
    if not messages:
        messages.append(f"Server {server}: startup check OK (IPMI driver loaded, tools installed).")
    return messages


def ipmi_key(name):
    """Column key for a BMC sensor, e.g. "PS1 Curr Out %" -> "ipmi_ps1_curr_out_pct"."""
    slug = name.lower().replace("%", " pct").replace("+", "p")
    return "ipmi_" + re.sub(r"[^a-z0-9]+", "_", slug).strip("_")

# ---------- Raspberry Pi Picos (power) ----------
# Each Pico runs firmware/pico_power/main.py. One Pico per server, keyed by
# server number, with the COM port Windows assigned it (Device Manager > Ports).
# A port of None skips that Pico.
PICO_PORTS = {
    1: "COM4",
    2: "COM3",
    3: "COM10",
    4: "COM13",
    5: "COM17",
    6: "COM12",
}

# Pico measuring the CDU pumps and RDHX fans. None skips this Pico.
CDU_PICO_PORT = "COM16"

# Number of power outputs logged per Pico. Outputs are numbered the way
# read_power.py prints them: bus i2c0 then i2c1, sensors by address, and
# INA3221 channels 1-3. The status box lists which sensor became which output.
PICO_OUTPUTS = 8

# Names for the CDU Pico's outputs, in order.
CDU_PICO_KEYS = ["pump1_pwr", "pump2_pwr", "rdhx_fan_pwr"] + [
    f"cdu_pico_pwr_{n}" for n in range(4, PICO_OUTPUTS + 1)
]
CDU_PICO_LABELS = {
    "pump1_pwr": "Pump 1",
    "pump2_pwr": "Pump 2",
    "rdhx_fan_pwr": "RDHX Fans",
}

PICO_BAUD = 115200
PICO_READ_TIMEOUT_S = 5.0
INA3221_SHUNT_OHM = 0.05  # INA3221 breakout shunt resistor, ohms (INA260s use their internal 2 mOhm shunt)

# ---------- PWM signal generators (pumps and RDHX fans) ----------
# (key, label, COM port). Nothing is sent until you press a Set button.
PWM_DEVICES = [
    ("pump1", "Pump 1", "COM11"),
    ("pump2", "Pump 2", "COM15"),
    ("rdhx_fan", "RDHX Fans", "COM9"),
]
PWM_DEFAULT_FREQ_HZ = 25000  # only fills the box until the module reports its setting

# PWM curves. In Curve mode a device's duty follows one reading through 5
# points: linear between points, held at the end duty outside them. Whole
# numbers only. These are starting values; edit them in the "PWM Curves" tab.
# Points are (reading, duty %).
PWM_CURVE_POINTS = 5
PWM_CURVES = {
    "pump1": {"source": "cdu1_t_outlet",
              "points": [(25, 20), (35, 30), (45, 45), (50, 60), (55, 80)]},
    "pump2": {"source": "cdu2_t_outlet",
              "points": [(25, 20), (35, 30), (45, 45), (50, 60), (55, 80)]},
    "rdhx_fan": {"source": "rdhx_liq_in",
                 "points": [(25, 20), (30, 35), (35, 55), (40, 80), (45, 100)]},
}
PWM_CURVE_RETRY_S = 5  # resend a curve duty the module hasn't confirmed after this long

# ---------- Cartridge heaters (digital outputs) ----------
# One NI MAX task with one digital output line per heater, in HEATERS order.
# In NI MAX, create one channel for each line.
HEATER_TASK_NAME = "Heater"
# (key, label, default control sensor), in the task's line order.
HEATERS = [
    ("cdu1_heater", "CDU 1 Heater", "cdu1_t_control"),
    ("cdu2_heater", "CDU 2 Heater", "cdu2_t_control"),
]
HEATER_DEFAULT_SETPOINT_C = 40.0
HEATER_DEFAULT_DEADBAND_C = 1.0
# Each heater is forced off at or above this temperature (on its own sensor) in
# both modes, and whenever its sensor has no fresh reading.
HEATER_HIGH_LIMIT_C = 60.0
HEATER_RETRY_S = 5

# ---------- Liquid outlet safety ----------
# If a loop's liquid outlet reaches its limit, that loop's servers are set to idle:
# stress-ng is stopped, re-stopped every SAFETY_REPEAT_S, and they're skipped when
# new stress steps start, until you press Reset (allowed once below the limit).
# A missing outlet reading also trips it while a stress test is running.
# (key, label, outlet sensor, servers, default limit in °C). The limit can also be
# changed on screen while running.
SAFETY_LOOPS = [
    ("cdu1", "Server 3/4 Liquid Outlet", "cdu1_t_outlet", [3, 4], 50.0),
    ("cdu2", "Server 5/6 Server Outlet", "cdu2_t_outlet", [5, 6], 50.0),
]
SAFETY_REPEAT_S = 10
# A missing outlet reading only trips the loop once it has been missing this long
# during a stress test, so a brief stall of the dashboard PC doesn't trip it.
# An over-limit reading still trips immediately.
SAFETY_MISSING_S = 60

# A reading older than this counts as missing (used by the heater and PWM curves).
STALE_AFTER_S = 10

# ---------- NI-DAQ ----------
# Each persisted NI MAX task, the kind of signal it reads, and its channels in
# NI MAX order as (key, label). Keys become CSV column names.
#   "rtd"     = temperature in deg C, used as read
#   "voltage" = read in V
#   "current" = read in A, converted to mA
DAQ_TASKS = [
    ("RTD", "rtd", [
        ("ambient_temp", "Ambient In"),                                # 1
        ("s1_air_1", "Server 1 Air Outlet 1"),                         # 2
        ("s1_air_2", "Server 1 Air Outlet 2"),                         # 3
        ("s1_air_3", "Server 1 Air Outlet 3"),                         # 4
        ("s2_air_1", "Server 2 Air Outlet 1"),                         # 5
        ("s2_air_2", "Server 2 Air Outlet 2"),                         # 6
        ("s2_air_3", "Server 2 Air Outlet 3"),                         # 7
        ("s3_air_out", "Server 3 Air Outlet"),                         # 8
        ("s3_liq_cpu1", "Server 3 CPU 1 Liquid Outlet"),               # 9
        ("s3_liq_cpu2", "Server 3 CPU 2 Liquid Outlet"),               # 10
        ("s4_air_out", "Server 4 Air Outlet"),                         # 11
        ("s4_liq_cpu1", "Server 4 CPU 1 Liquid Outlet"),               # 12
        ("s4_liq_cpu2", "Server 4 CPU 2 Liquid Outlet"),               # 13
        ("cdu1_t_inlet", "Server 3/4 Liquid Inlet"),                   # 14
        ("cdu1_t_outlet", "Server 3/4 Liquid Outlet"),                 # 15
        ("cdu1_t_control", "Server 3/4 Control Temperature"),          # 16
        ("s5_liq_cpu1", "Server 5 CPU 1 Liquid Outlet"),               # 17
        ("s5_liq_cpu2", "Server 5 CPU 2 Liquid Outlet"),               # 18
        ("s6_liq_cpu1", "Server 6 CPU 1 Liquid Outlet"),               # 19
        ("s6_liq_cpu2", "Server 6 CPU 2 Liquid Outlet"),               # 20
        ("rdhx_liq_in", "RDHX Liquid Inlet"),                          # 21
        ("cdu2_t_inlet", "Server 5/6 Liquid Inlet / RDHX Outlet"),     # 22
        ("cdu2_t_outlet", "Server 5/6 Server Outlet"),                 # 23
        ("cdu2_t_control", "Server 5/6 Control Temperature"),          # 24
        ("rdhx_air_in", "RDHX Air Inlet"),                             # 25
        ("rdhx_air_out", "RDHX Air Outlet"),                           # 26
    ]),
    ("Pressure", "voltage", [
        ("cdu1_pressure", "Server 3/4 Inlet Pressure"),                # 1
        ("cdu2_pressure", "Server 5/6 Inlet Pressure"),                # 2
    ]),
    ("Current", "current", [
        ("cdu1_dp", "CDU 1 DP"),                                       # 1
        ("cdu2_dp", "CDU 2 DP"),                                       # 2
        ("cdu1_flow", "CDU 1 Flow"),                                   # 3
        ("cdu2_flow", "CDU 2 Flow"),                                   # 4
    ]),
]

# Current-loop range in mA for the DP transmitters and flow meters (4-20 mA).
CURRENT_LOOP_MA = (4.0, 20.0)

# Linear scaling from the raw signal (V or mA) to engineering units. The raw
# signal is logged too, so a run can be rescaled afterward.
SIGNAL_SCALES = {
    "cdu1_pressure": {"unit": "PSI", "raw_min": 0.0, "raw_max": 10.0, "eng_min": 0.0, "eng_max": 15.0},  # 0-15 psi transmitter
    "cdu2_pressure": {"unit": "PSI", "raw_min": 0.0, "raw_max": 10.0, "eng_min": 0.0, "eng_max": 15.0},  # 0-15 psi transmitter
    "cdu1_dp":   {"unit": "PSI", "raw_min": CURRENT_LOOP_MA[0], "raw_max": CURRENT_LOOP_MA[1], "eng_min": 0.0, "eng_max": 1.0},
    "cdu2_dp":   {"unit": "PSI", "raw_min": CURRENT_LOOP_MA[0], "raw_max": CURRENT_LOOP_MA[1], "eng_min": 0.0, "eng_max": 1.0},
    "cdu1_flow": {"unit": "LPM", "raw_min": CURRENT_LOOP_MA[0], "raw_max": CURRENT_LOOP_MA[1], "eng_min": 0.0, "eng_max": 5.0},
    "cdu2_flow": {"unit": "LPM", "raw_min": CURRENT_LOOP_MA[0], "raw_max": CURRENT_LOOP_MA[1], "eng_min": 0.0, "eng_max": 5.0},
}
RAW_UNITS = {"current": "mA", "voltage": "V"}

# A current channel reading above this (in A) means NI MAX is probably already
# scaling it, so the x1000 conversion to mA would be wrong.
CURRENT_SANITY_LIMIT_A = 0.05

# ---------- Derived lookups (no need to edit) ----------
LABELS = {key: label for _, _, channels in DAQ_TASKS for key, label in channels}
LABELS.update(CDU_PICO_LABELS)
DAQ_KINDS = {key: kind for _, kind, channels in DAQ_TASKS for key, _ in channels}
RTD_KEYS = [key for key, kind in DAQ_KINDS.items() if kind == "rtd"]
SIGNAL_KEYS = [key for key, kind in DAQ_KINDS.items() if kind != "rtd"]
SERVER_RTDS = {
    s: [key for key in RTD_KEYS if key.startswith(f"s{s}_")]
    for s in range(1, NUM_SERVERS + 1)
}
# Readings a PWM curve can follow, as (key, label, unit).
CONTROL_SOURCES = (
    [(key, LABELS[key], "°C") for key in RTD_KEYS]
    + [(f"s{s}_cpu_avg", f"Server {s} CPU Avg", "°C") for s in range(1, NUM_SERVERS + 1)]
    + [(f"s{s}_cpu{c}_temp", f"Server {s} CPU {c} Temp", "°C")
       for s in range(1, NUM_SERVERS + 1) for c in range(1, CPUS_PER_SERVER + 1)]
    + [(f"s{s}_{ipmi_key(name)}", f"Server {s} {name} (BMC)", "°C")
       for s in range(1, NUM_SERVERS + 1) for name in ("Front Panel Temp", "Exit Air Temp")]
    + [(f"s{s}_dimm{n}_temp", f"Server {s} DIMM {n} Temp", "°C")
       for s in range(1, NUM_SERVERS + 1) for n in range(1, len(DIMM_MARGIN_SENSORS) + 1)]
    + [(key, LABELS[key], SIGNAL_SCALES[key]["unit"]) for key in SIGNAL_KEYS]
)
SOURCE_LABELS = {key: label for key, label, _ in CONTROL_SOURCES}
SOURCE_UNITS = {key: unit for key, _, unit in CONTROL_SOURCES}

# ---------- Plot layout ----------
SERVER_GROUPS = [
    ("S1-S2 (Air)", [1, 2]),
    ("S3-S4 (CDU 1)", [3, 4]),
    ("S5-S6 (CDU 2 + RDHX)", [5, 6]),
]
CDU_TEMP_PLOTS = [
    ("CDU 1 (Servers 3/4) Liquid", ["cdu1_t_inlet", "cdu1_t_outlet", "cdu1_t_control"]),
    ("CDU 2 (Servers 5/6) Liquid + RDHX", ["rdhx_liq_in", "cdu2_t_inlet", "cdu2_t_outlet", "cdu2_t_control"]),
    ("RDHX Air", ["ambient_temp", "rdhx_air_in", "rdhx_air_out"]),
]
HYDRAULIC_PLOTS = [
    ("Inlet Pressure", "Pressure", "PSI", ["cdu1_pressure", "cdu2_pressure"]),
    ("Differential Pressure", "DP", "PSI", ["cdu1_dp", "cdu2_dp"]),
    ("Flow", "Flow", "LPM", ["cdu1_flow", "cdu2_flow"]),
]

# Plot history length.
BUFFER_SIZE = 600

# ---------- Data log ----------
# Files are named <LOG_NAME>_<YYYY-MM-DD>.csv, and a new file starts at midnight
# on this PC's clock. Override the name when starting:
#   python six_server_dashboard.py test005
# If that day's file already exists (e.g. after a restart), _2, _3, ... is added.
LOG_NAME = "test001"
LOG_FOLDER = "."  # "." = the folder the dashboard is started from
# Seconds between CSV rows. Each row is a snapshot of the latest readings at that
# moment. Plots and control (PWM curves, heaters, safety) still update every
# second. 0 logs every second.
LOG_INTERVAL_S = 5


def scale_signal(key, raw):
    """Convert a raw mA or V reading to engineering units, or NaN if not configured."""
    cfg = SIGNAL_SCALES[key]
    if None in (cfg["raw_min"], cfg["raw_max"], cfg["eng_min"], cfg["eng_max"]):
        return NAN
    fraction = (raw - cfg["raw_min"]) / (cfg["raw_max"] - cfg["raw_min"])
    return cfg["eng_min"] + fraction * (cfg["eng_max"] - cfg["eng_min"])


def validate_curve(points):
    """Return None if the curve is usable, otherwise the reason it isn't."""
    if len(points) != PWM_CURVE_POINTS:
        return f"it needs exactly {PWM_CURVE_POINTS} points"
    for x, duty in points:
        if int(x) != x or int(duty) != duty:
            return "only whole numbers are allowed"
        if not 1 <= duty <= 100:
            return f"duty {duty}% is outside 1-100%"
    xs = [x for x, _ in points]
    if any(b <= a for a, b in zip(xs, xs[1:])):
        return "the input values must increase from point 1 to point 5"
    return None


def curve_duty(points, x):
    """Duty (whole %) for reading x: linear between points, end duty outside them."""
    if x <= points[0][0]:
        return int(points[0][1])
    if x >= points[-1][0]:
        return int(points[-1][1])
    for (x0, y0), (x1, y1) in zip(points, points[1:]):
        if x0 <= x <= x1:
            duty = y0 + (x - x0) * (y1 - y0) / (x1 - x0)
            return int(math.floor(duty + 0.5))  # round half up
    raise ValueError(f"no curve segment for {x}")


def heater_decision(temp, mode, manual_on, was_on, setpoint, deadband, high_limit):
    """
    Return (on, reason) for the heater. temp is NaN when its sensor has no fresh
    reading. reason is "manual" or "auto" in normal control; anything else
    explains why the heater is being forced off.

    Auto: ON below setpoint - deadband/2, OFF above setpoint + deadband/2, and
    in between it stays as it was.
    """
    if math.isnan(temp):
        return False, "has no fresh reading"
    if temp >= high_limit:
        return False, f"is at or above the {high_limit:g} °C high limit"
    if mode == "manual":
        return bool(manual_on), "manual"
    if temp < setpoint - deadband / 2:
        return True, "auto"
    if temp > setpoint + deadband / 2:
        return False, "auto"
    return bool(was_on), "auto"


# ================= LOGGER =================
def log_path(name, date, folder=None):
    """<folder>/<name>_<date>.csv, or _2, _3, ... if that file already exists."""
    folder = LOG_FOLDER if folder is None else folder
    safe = re.sub(r"[^\w\-]+", "_", str(name)).strip("_") or "test"
    base = os.path.join(folder, f"{safe}_{date}")
    path, n = f"{base}.csv", 2
    while os.path.exists(path):
        path, n = f"{base}_{n}.csv", n + 1
    return path


class LoggerWorker(QtCore.QThread):
    """Writes queued rows, starting a new file whenever a row's date changes."""

    status = QtCore.pyqtSignal(str)

    def __init__(self, name, header):
        super().__init__()
        self.name = name
        self.header = header
        self.queue = []
        self.running = True
        self.date = None
        self.filename = None
        self.open_for(datetime.now().strftime('%Y-%m-%d'))

    def open_for(self, date):
        self.filename = log_path(self.name, date)
        with open(self.filename, 'w', newline='') as f:
            csv.writer(f).writerow(self.header)
        self.date = date

    def add(self, row):
        self.queue.append(row)

    def run(self):
        blocked_since = None  # time the file became unwritable (e.g. open in Excel)
        while self.running or self.queue:
            if self.queue:
                row = self.queue[0]
                try:
                    date = str(row[0])[:10]  # rows start with "YYYY-MM-DD HH:MM:SS"
                    if date != self.date:
                        previous = self.filename
                        self.open_for(date)
                        self.status.emit(
                            f"New day: logging to {os.path.abspath(self.filename)} "
                            f"(previous file {os.path.basename(previous)})"
                        )
                    with open(self.filename, 'a', newline='') as f:
                        csv.writer(f).writerow(row)
                    self.queue.pop(0)
                    if blocked_since is not None:
                        blocked_since = None
                        self.status.emit(
                            f"Logging resumed: {os.path.basename(self.filename)} is writable again; "
                            f"held rows are being written."
                        )
                except OSError as exc:
                    # Windows locks a CSV while Excel has it open. Keep the row and
                    # retry, so no data are lost while the file is busy.
                    if blocked_since is None:
                        blocked_since = time.time()
                        msg = (f"Logger can't write to {os.path.abspath(self.filename)} ({exc}). "
                               f"Is it open in Excel? Close it (or open a copy); rows are held "
                               f"in memory and written once the file is free.")
                        print(msg)
                        self.status.emit(msg)
                    if not self.running:
                        break  # closing: give up on the held rows
                    self.msleep(1000)
                    continue
                except Exception as exc:
                    self.queue.pop(0)
                    print(f"Logger error: {exc}")
                    self.status.emit(f"Logger error: {exc}")
            self.msleep(50)


# ================= CPU/NVME WORKER =================
CPUINFO_MARKER = "@@CPUINFO@@"
# One SSH command per second: lm-sensors temperatures, then the average clock of
# each CPU package from /proc/cpuinfo (no sudo needed). The averaging runs on the
# server, so each poll sends about 100 bytes instead of one line per CPU thread;
# its output uses the same field names, so parse_cpu_mhz() reads either form.
CPU_MHZ_AWK = (
    r"""awk -F: '/^processor/{if(m!=""){s[p]+=m;n[p]++};m="";p=0} """
    r"""/^physical id/{p=$2+0} /^cpu MHz/{m=$2+0} """
    r"""END{if(m!=""){s[p]+=m;n[p]++}; for(k in s) """
    r"""printf "processor : %d\ncpu MHz : %.3f\nphysical id : %d\n", k, s[k]/n[k], k}' /proc/cpuinfo"""
)
# Processor package and memory (DRAM) power from the Intel RAPL energy counters, read
# through the Linux powercap interface: one line per zone with its directory, name,
# energy counter (microjoules) and wrap-around range. Power = change in energy / change
# in the server's own clock between polls. Recent kernels let only root read the
# counters, so each time the CPU/NVMe link connects the dashboard makes them readable
# (rapl_enable_command); that lasts until the server reboots, and a reconnect after a
# reboot repeats it.
RAPL_MARKER = "@@RAPL@@"
RAPL_DIR = "/sys/class/powercap"
RAPL_COMMAND = (
    f"echo {RAPL_MARKER}; date +%s.%N; "
    f"for d in {RAPL_DIR}/intel-rapl:*; do "
    'printf "%s %s %s %s\\n" "${d##*/}" "$(cat $d/name 2>/dev/null)" '
    '"$(cat $d/energy_uj 2>/dev/null || echo X)" "$(cat $d/max_energy_range_uj 2>/dev/null)"; done'
)
RAPL_MAX_GAP_S = 10  # don't average power over a longer gap (e.g. after a dropped link)
# Busy % of each CPU package: /proc/stat time counters summed over the package's logical
# CPUs on the server (no sudo needed), one line per package: "<id> <total> <idle>".
# Busy = 1 - change in idle / change in total between polls.
STAT_MARKER = "@@STAT@@"
CPU_BUSY_AWK = (
    r"""awk 'FILENAME != "/proc/stat" {split(FILENAME, a, "/"); pkg[substr(a[6], 4)] = $1; next} """
    r"""/^cpu[0-9]/ {c = substr($1, 4); t = 0; for (i = 2; i <= 9; i++) t += $i; """
    r"""tot[pkg[c]] += t; idl[pkg[c]] += $5 + $6} """
    r"""END {for (p in tot) printf "%s %.0f %.0f\n", p, tot[p], idl[p]}' """
    r"""/sys/devices/system/cpu/cpu[0-9]*/topology/physical_package_id /proc/stat"""
)
CPU_COMMAND = f"sensors; echo {CPUINFO_MARKER}; {CPU_MHZ_AWK}; echo {STAT_MARKER}; {CPU_BUSY_AWK}; {RAPL_COMMAND}"


def parse_sensors(out):
    """Return ({package id: average core temp}, [NVMe composite temps]) from `sensors`."""
    cpu_temps = {}
    for order, section in enumerate(out.split('coretemp-isa-')[1:]):
        cores = [float(t) for t in re.findall(r'Core \d+:\s+\+([\d\.]+)°C', section)]
        if not cores:
            continue
        package = re.search(r'Package id (\d+):', section)
        cpu_temps[int(package.group(1)) if package else order] = float(np.mean(cores))
    nvme = [float(t) for t in re.findall(r'Composite:\s+\+([\d\.]+)°C', out)]
    return cpu_temps, nvme


def parse_cpu_mhz(text):
    """Return {package id: average 'cpu MHz' of its logical CPUs} from /proc/cpuinfo lines."""
    per_package = {}
    block = {}

    def finish(block):
        if "mhz" in block:
            per_package.setdefault(block.get("package", 0), []).append(block["mhz"])

    for line in text.splitlines():
        key, _, value = line.partition(":")
        key, value = key.strip(), value.strip()
        try:
            if key == "processor":
                finish(block)
                block = {}
            elif key == "physical id":
                block["package"] = int(value)
            elif key == "cpu MHz":
                block["mhz"] = float(value)
        except ValueError:
            continue
    finish(block)
    return {package: float(np.mean(values)) for package, values in per_package.items()}


def cpu_readings(out):
    """Turn the output of CPU_COMMAND into the values logged for one server."""
    sensors_out, _, cpuinfo = out.partition(CPUINFO_MARKER)
    temps, nvme = parse_sensors(sensors_out)
    mhz = parse_cpu_mhz(cpuinfo)

    data = {
        'cpu_avg': round(float(np.mean(list(temps.values()))), 2) if temps else NAN,
        'nvme_1': nvme[0] if len(nvme) > 0 else NAN,
        'nvme_2': nvme[1] if len(nvme) > 1 else NAN,
    }
    # Packages in id order become CPU 1, CPU 2, ...
    temp_ids, mhz_ids = sorted(temps), sorted(mhz)
    for c in range(1, CPUS_PER_SERVER + 1):
        data[f'cpu{c}_temp'] = round(temps[temp_ids[c - 1]], 2) if c <= len(temp_ids) else NAN
        data[f'cpu{c}_mhz'] = round(mhz[mhz_ids[c - 1]], 1) if c <= len(mhz_ids) else NAN
    return data


def rapl_enable_command(password):
    """Make the RAPL energy counters readable without sudo (until the next reboot)."""
    as_root = f"chmod a+r {RAPL_DIR}/intel-rapl:*/energy_uj {RAPL_DIR}/intel-rapl:*:*/energy_uj"
    return f"echo {shlex.quote(password)} | sudo -S sh -c {shlex.quote(as_root)} && echo RAPL_OK"


def parse_rapl(text):
    """Return (server time in s, {zone dir: (name, energy_uj or None, range_uj)}) from RAPL_COMMAND output."""
    lines = [line.split() for line in text.strip().splitlines() if line.strip()]
    try:
        server_time = float(lines[0][0])
    except (IndexError, ValueError):
        return None, {}
    zones = {}
    for parts in lines[1:]:
        if len(parts) != 4 or not parts[0].startswith("intel-rapl:"):
            continue
        zone, name, energy, energy_range = parts
        try:
            energy_range = int(energy_range)
        except ValueError:
            continue
        zones[zone] = (name, int(energy) if energy.isdigit() else None, energy_range)
    return server_time, zones


RAPL_KEYS = [f"cpu{c}_{kind}_pwr" for c in range(1, CPUS_PER_SERVER + 1) for kind in ("pkg", "dram")]
BUSY_KEYS = [f"cpu{c}_busy_pct" for c in range(1, CPUS_PER_SERVER + 1)]


def parse_cpu_stat(text):
    """Return {package id: (total, idle)} time counters from CPU_BUSY_AWK output."""
    counters = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) == 3:
            try:
                counters[int(parts[0])] = (float(parts[1]), float(parts[2]))
            except ValueError:
                continue
    return counters


def cpu_busy(previous, current):
    """{cpuN_busy_pct: %} between two parse_cpu_stat() results; package 0 is CPU 1."""
    data = {key: NAN for key in BUSY_KEYS}
    for package, (total, idle) in current.items():
        old = previous.get(package)
        if old is None or package >= CPUS_PER_SERVER:
            continue
        d_total, d_idle = total - old[0], idle - old[1]
        if d_total > 0 and 0 <= d_idle <= d_total:
            data[f"cpu{package + 1}_busy_pct"] = round(100.0 * (1.0 - d_idle / d_total), 2)
    return data


def rapl_power(previous, current):
    """
    {cpuN_pkg_pwr, cpuN_dram_pwr: W} averaged between two parse_rapl() results. Package
    "package-0" is CPU 1, as for the temperatures. nan when there is no earlier reading,
    the gap is too long, or a counter can't be read.
    """
    data = {key: NAN for key in RAPL_KEYS}
    t0, zones0 = previous
    t1, zones1 = current
    if t0 is None or t1 is None or not 0 < t1 - t0 <= RAPL_MAX_GAP_S:
        return data
    # Zone index -> package id, from the package zones' names ("package-1").
    packages = {}
    for zone, (name, _, _) in zones1.items():
        ids = zone.split(":")[1:]
        if len(ids) == 1 and name.startswith("package-"):
            packages[ids[0]] = int(name.split("-")[1])
    for zone, (name, e1, energy_range) in zones1.items():
        old = zones0.get(zone)
        if e1 is None or old is None or old[1] is None:
            continue
        ids = zone.split(":")[1:]
        kind = "pkg" if len(ids) == 1 else ("dram" if name == "dram" else None)
        package = packages.get(ids[0])
        if kind is None or package is None or package >= CPUS_PER_SERVER:
            continue
        delta = e1 - old[1]
        if delta < 0:
            delta += energy_range  # counter wrapped
        data[f"cpu{package + 1}_{kind}_pwr"] = round(delta / 1e6 / (t1 - t0), 2)
    return data


# ================= KEY METRICS =================
# The "Key Metrics" tab shows the report's performance metrics as live numbers for each
# cooling configuration, and the derived values are logged with the data.
#
# Coolant energy balance: Q = density * cp * flow * temperature rise, with density and
# specific heat of DOWFROST LC 25 (PG25) interpolated linearly from Dow's typical
# properties table (form 180-01627) at the mean temperature of each loop section.
# Outside the table the end values are used.
#   (temperature C, density kg/m3, specific heat kJ/kg K)
PG25_PROPERTIES = [
    (-5, 1041.9, 3.81), (0, 1040.5, 3.82), (5, 1038.8, 3.83), (10, 1036.9, 3.84),
    (15, 1034.9, 3.85), (20, 1032.7, 3.87), (25, 1030.3, 3.88), (30, 1027.8, 3.89),
    (35, 1025.2, 3.90), (40, 1022.5, 3.92), (45, 1019.7, 3.93), (50, 1016.8, 3.94),
    (55, 1013.7, 3.95), (60, 1010.6, 3.97), (65, 1007.3, 3.98), (70, 1003.9, 3.99),
    (75, 1000.4, 4.00), (80, 996.7, 4.01),
]
HOURS_PER_YEAR = 8760


def pg25_properties(temp_c):
    """(density kg/m3, specific heat J/kg K) of DOWFROST LC 25 at temp_c; nan if temp_c is nan."""
    if temp_c is None or math.isnan(temp_c):
        return NAN, NAN
    temps = [row[0] for row in PG25_PROPERTIES]
    density = float(np.interp(temp_c, temps, [row[1] for row in PG25_PROPERTIES]))
    cp = float(np.interp(temp_c, temps, [row[2] for row in PG25_PROPERTIES])) * 1000.0
    return density, cp

# Each configuration: its servers, its colour on the tab, and the cooling equipment whose
# measured power is shared equally by the servers on that loop (half each for two servers).
METRIC_CONFIGS = [
    {"key": "air", "name": "Air-cooled", "servers": [1, 2], "color": "#2a78d6", "equipment": []},
    {"key": "dlc", "name": "DLC (CDU 1)", "servers": [3, 4], "color": "#e0601f",
     "equipment": ["pump1_pwr"]},
    {"key": "rdhx", "name": "DLC + RDHX (CDU 2)", "servers": [5, 6], "color": "#14996a",
     "equipment": ["pump2_pwr", "rdhx_fan_pwr"]},
]
BASELINE_CONFIG = "air"


def _nan_sum(values, require_all=False):
    """Sum ignoring nan (nan if none, or if require_all and any is nan)."""
    good = [v for v in values if not math.isnan(v)]
    if not good or (require_all and len(good) != len(values)):
        return NAN
    return float(sum(good))


def _nan_mean(values):
    good = [v for v in values if not math.isnan(v)]
    return float(sum(good) / len(good)) if good else NAN


def _nan_max(values):
    good = [v for v in values if not math.isnan(v)]
    return float(max(good)) if good else NAN


def section_heat(flow_lpm, t_in, t_out):
    """
    Heat (W) picked up by coolant flowing at flow_lpm (L/min) from t_in to t_out (C), with
    PG25 properties at the mean temperature. Returns (heat, density, cp).
    """
    density, cp = pg25_properties((t_in + t_out) / 2.0)
    return density * cp * flow_lpm / 60000.0 * (t_out - t_in), density, cp


def loop_heat(value):
    """Heat (W) carried by each loop section, and the coolant properties used."""
    cdu1, rho1, cp1 = section_heat(value("cdu1_flow"), value("cdu1_t_inlet"), value("cdu1_t_outlet"))
    cold2, rho2, cp2 = section_heat(value("cdu2_flow"), value("cdu2_t_inlet"), value("cdu2_t_outlet"))
    rdhx, _, _ = section_heat(value("cdu2_flow"), value("rdhx_liq_in"), value("cdu2_t_inlet"))
    return {
        "cdu1_heat_liquid": cdu1,
        "cdu2_heat_coldplates": cold2,
        "rdhx_heat_liquid": rdhx,
        "cdu1_density": rho1, "cdu1_cp": cp1, "cdu2_density": rho2, "cdu2_cp": cp2,
    }


def compute_metrics(value, links=None):
    """
    Key Metrics totals from value(key) -> latest reading (nan if missing or stale).
    Per server:
      server power   = PSU 1 + PSU 2 input
      compute power  = CPU package + RAM power (RAPL), both CPUs
      fan power      = sum of the server's Pico outputs (server fans)
      loop share     = loop equipment power (pump, + RDHX fans on CDU 2) / servers on the loop
      cooling power  = fan power + loop share
      total power    = server power + loop share (fans are already inside server power)
    Returns {"servers", "configs", "savings", "loops", "log"}.
    """
    heat = loop_heat(value)
    config_heat = {"air": 0.0, "dlc": heat["cdu1_heat_liquid"],
                   "rdhx": heat["cdu2_heat_coldplates"] + heat["rdhx_heat_liquid"]}
    servers, configs = {}, {}
    log = {key: heat[key] for key in ("cdu1_heat_liquid", "cdu2_heat_coldplates", "rdhx_heat_liquid")}
    cpus = range(1, CPUS_PER_SERVER + 1)

    for cfg in METRIC_CONFIGS:
        n_servers = len(cfg["servers"])
        equipment = _nan_sum([value(k) for k in cfg["equipment"]], require_all=True) if cfg["equipment"] else 0.0
        share = equipment / n_servers
        for n in cfg["servers"]:
            v = lambda key: value(f"s{n}_{key}")
            server = _nan_sum([v("psu_1"), v("psu_2")])
            compute = (_nan_sum([v(f"cpu{c}_pkg_pwr") for c in cpus], require_all=True)
                       + _nan_sum([v(f"cpu{c}_dram_pwr") for c in cpus], require_all=True))
            fans = _nan_sum([v(f"pico_pwr_{p}") for p in range(1, PICO_OUTPUTS + 1)])
            cooling = fans + share
            heat_liquid = config_heat[cfg["key"]] / n_servers
            servers[n] = {
                "server_pwr": server,
                "compute_pwr": compute,
                "fan_pwr": fans,
                "loop_pwr": share,
                "cooling_pwr": cooling,
                "cooling_per_compute": cooling / compute if compute > 0 else NAN,
                "total_pwr": server + share,
                "heat_liquid": heat_liquid,
                "capture": 100.0 * heat_liquid / server if server > 0 else NAN,
            }
            log.update({
                f"s{n}_compute_pwr": compute,
                f"s{n}_fan_pwr": fans,
                f"s{n}_loop_equip_pwr": share,
                f"s{n}_cooling_pwr": cooling,
                f"s{n}_total_pwr": server + share,
                f"s{n}_heat_to_liquid": heat_liquid,
                f"s{n}_cooling_per_compute": servers[n]["cooling_per_compute"],
            })
        configs[cfg["key"]] = {
            key: _nan_mean([servers[n][key] for n in cfg["servers"]]) for key in servers[cfg["servers"][0]]
        }

    savings = {}
    base = configs[BASELINE_CONFIG]
    for cfg in METRIC_CONFIGS:
        if cfg["key"] == BASELINE_CONFIG:
            continue
        now_w = base["total_pwr"] - configs[cfg["key"]]["total_pwr"]
        savings[cfg["key"]] = {"now_w": now_w, "kwh_24h": NAN, "kwh_year": NAN, "hours": 0.0}
        log[f"{cfg['key']}_net_savings_per_server"] = now_w

    loops = {
        "cdu1": {"supply": value("cdu1_t_inlet"), "return": value("cdu1_t_outlet"), "flow": value("cdu1_flow"),
                 "heat": heat["cdu1_heat_liquid"], "pump": value("pump1_pwr")},
        "cdu2": {"supply": value("cdu2_t_inlet"), "return": value("cdu2_t_outlet"), "flow": value("cdu2_flow"),
                 "heat": heat["cdu2_heat_coldplates"], "rdhx_heat": heat["rdhx_heat_liquid"],
                 "pump": value("pump2_pwr"), "fans": value("rdhx_fan_pwr")},
    }
    return {"servers": servers, "configs": configs, "savings": savings, "loops": loops, "log": log}


class SavingsTracker:
    """
    Energy saved per server relative to the air-cooled servers over the last 24 hours,
    from the net power saving (total power incl. loop equipment) integrated in 1-minute
    buckets. The annual projection scales the window's energy to a year:
    kWh in window x 8760 h / hours of data in the window (= x 365 once 24 h are logged).
    Starts empty each time the dashboard starts.
    """
    WINDOW_S = 24 * 3600
    BUCKET_S = 60
    MAX_STEP_S = 10  # don't integrate across a longer gap

    def __init__(self):
        self.buckets = deque()  # (bucket start, {config: [Wh saved, seconds of data]})

    def add(self, now, dt, saving_w):
        if 0 < dt <= self.MAX_STEP_S:
            start = now - now % self.BUCKET_S
            if not self.buckets or self.buckets[-1][0] != start:
                self.buckets.append((start, {}))
            for key, watts in saving_w.items():
                if watts is None or math.isnan(watts):
                    continue
                cell = self.buckets[-1][1].setdefault(key, [0.0, 0.0])
                cell[0] += watts * dt / 3600.0
                cell[1] += dt
        while self.buckets and self.buckets[0][0] <= now - self.WINDOW_S:
            self.buckets.popleft()

    def totals(self, key):
        """(kWh saved in the window, annual projection kWh/yr, hours of data)."""
        wh = sum(b[1][key][0] for b in self.buckets if key in b[1])
        seconds = sum(b[1][key][1] for b in self.buckets if key in b[1])
        hours = seconds / 3600.0
        if hours <= 0:
            return NAN, NAN, 0.0
        return wh / 1000.0, wh / 1000.0 * HOURS_PER_YEAR / hours, hours


def fmt_metric(value, decimals=0, unit=""):
    """Number for the Key Metrics tab: thousands separators, '--' when missing."""
    if value is None or (isinstance(value, float) and math.isnan(value)):
        return "--"
    text = f"{value:,.{decimals}f}"
    return f"{text} {unit}".strip() if unit else text


# Rows on each configuration card: section, colour, and (metric, label, unit, decimals).
METRIC_SECTIONS = [
    ("Power", "#b5650d", [
        ("server_pwr", "Server input (PSU)", "W", 0),
        ("compute_pwr", "Compute (CPU + RAM)", "W", 0),
        ("cooling_pwr", "Cooling (server fans + loop share)", "W", 1),
        ("cooling_per_compute", "Cooling ÷ compute", "", 3),
        ("total_pwr", "Total incl. loop equipment", "W", 0),
    ]),
    ("Heat", "#c2185b", [
        ("heat_liquid", "Heat to liquid", "W", 0),
        ("capture", "Captured by liquid", "%", 0),
    ]),
]
SAVINGS_ROWS = [
    ("kwh_24h", "Energy saved, past 24 h", "kWh/server", 2),
    ("kwh_year", "Annual projection", "kWh/yr per server", 0),
    ("hours", "Data in the 24 h window", "h", 1),
    ("now_w", "Saving right now", "W/server", 1),
]
LOOP_ROWS = {
    "cdu1": [("supply", "Server supply", "°C", 2), ("return", "Server return", "°C", 2), ("flow", "Flow", "L/min", 2),
             ("heat", "Heat to liquid", "W", 0), ("pump", "Pump power", "W", 2)],
    "cdu2": [("supply", "Server supply (RDHX out)", "°C", 2), ("return", "Server return", "°C", 2),
             ("flow", "Flow", "L/min", 2), ("heat", "Heat from cold plates", "W", 0),
             ("rdhx_heat", "Heat from RDHX", "W", 0), ("pump", "Pump power", "W", 2), ("fans", "RDHX fan power", "W", 2)],
}
METRIC_LOG_KEYS = (
    [("cdu1_heat_liquid", "cdu1_heat_liquid (W)"), ("cdu2_heat_coldplates", "cdu2_heat_coldplates (W)"),
     ("rdhx_heat_liquid", "rdhx_heat_liquid (W)")]
    + [(f"s{n}_{k}", f"s{n}_{k} (W)") for n in range(1, NUM_SERVERS + 1)
       for k in ("compute_pwr", "fan_pwr", "loop_equip_pwr", "cooling_pwr", "total_pwr", "heat_to_liquid")]
    + [(f"s{n}_cooling_per_compute", f"s{n}_cooling_per_compute (-)") for n in range(1, NUM_SERVERS + 1)]
    + [(f"{c['key']}_{k}", f"{c['key']}_{k} ({u})") for c in METRIC_CONFIGS if c["key"] != BASELINE_CONFIG
       for k, u in (("net_savings_per_server", "W"), ("kwh_saved_24h", "kWh"), ("kwh_saved_annual", "kWh/yr"))]
)


# ================= SERVER SSH LINKS =================
UNREACHABLE_ERRNOS = {errno.EHOSTUNREACH, errno.ENETUNREACH, 10051, 10065}


def describe_ssh_error(exc):
    """A plain-language reason for an SSH failure, for the status box."""
    text = str(exc) or exc.__class__.__name__
    if isinstance(exc, paramiko.AuthenticationException):
        return f"login rejected; check the username/password in servers.json ({text})"
    if isinstance(exc, paramiko.ssh_exception.NoValidConnectionsError):
        return f"nothing answered on port 22; server off, rebooting or SSH not running ({text})"
    if isinstance(exc, ConnectionRefusedError):
        return f"connection refused; SSH not running or the server is rebooting ({text})"
    if isinstance(exc, ConnectionResetError):
        return f"connection reset by the server or the network ({text})"
    if isinstance(exc, (socket.timeout, TimeoutError)):
        return f"timed out; the server or network isn't responding ({text})"
    if isinstance(exc, EOFError):
        return "the server closed the connection"
    if isinstance(exc, OSError) and getattr(exc, "errno", None) in UNREACHABLE_ERRNOS:
        return f"unreachable; check the network cable, switch and server power ({text})"
    if isinstance(exc, paramiko.SSHException) and "not active" in text:
        return "connection dropped (the SSH session closed underneath the dashboard)"
    return f"{exc.__class__.__name__}: {text}"


def diagnose_command(password, minutes):
    """After a reconnect: uptime, recent out-of-memory kills, and SSH server errors."""
    as_root = (
        f"journalctl -k --since '{minutes} min ago' --no-pager -q "
        "| grep -iE 'out of memory|oom-kill|killed process' | tail -n 3; "
        "echo @@SSHD@@; "
        f"journalctl _COMM=sshd _COMM=sshd-session --since '{minutes} min ago' --no-pager -q "
        "| grep -iE 'error|fatal|timeout|timed out|reset|corrupt|incorrect|kex|invalid|disconnect|closed' "
        "| tail -n 5"
    )
    return (
        "cat /proc/uptime; echo @@OOM@@; "
        f"echo {shlex.quote(password)} | sudo -S sh -c {shlex.quote(as_root)}"
    )


def diagnose_messages(server, out, down_s):
    """Turn the output of diagnose_command() into status-box messages."""
    uptime_part, _, rest = out.partition("@@OOM@@")
    oom_part, _, sshd_part = rest.partition("@@SSHD@@")
    messages = []
    try:
        uptime = float(uptime_part.split()[0])
    except (ValueError, IndexError):
        uptime = None
    if uptime is not None and uptime < down_s + 120:
        messages.append(f"Server {server}: it restarted about {uptime / 60:.0f} min ago, which explains the drop.")
    oom = [line.strip() for line in oom_part.splitlines() if line.strip()]
    if oom:
        messages.append(f"Server {server}: the kernel ran out of memory and killed processes: " + " | ".join(oom))
    sshd = [line.strip() for line in sshd_part.splitlines() if line.strip()]
    if sshd:
        messages.append(f"Server {server}: SSH server log around the drop: " + " | ".join(sshd))
    if not messages:
        messages.append(
            f"Server {server}: no restart, out-of-memory kill or SSH server error found, so the "
            "connection most likely dropped in the network or on the dashboard side."
        )
    return messages


class ServerLinkWorker(QtCore.QThread):
    """
    One SSH connection to one server, polled every INTERVAL_S. If it drops, the
    status box says why, the readings log nan, and it reconnects on its own (first
    try straight away, then every 5 s doubling to 60 s). Once back, it checks the
    server for a cause. The rest of the dashboard and the stress test carry on.
    """

    status = QtCore.pyqtSignal(str)
    link = QtCore.pyqtSignal(int, str, bool, str)  # server, link name, up, detail
    LINK = "ssh"
    LABEL = "SSH link"
    INTERVAL_S = 1.0
    COMMAND_TIMEOUT_S = 8

    def __init__(self, idx, conf):
        super().__init__()
        self.idx = idx
        self.server = idx + 1
        self.conf = conf
        self.password = conf.get("password", "")
        self.running = True
        self.client = None
        self.reconnect_requested = False
        self.connected_once = False
        self.connected_at = None
        self.down_since = None
        self.down_by_request = False
        self.backoff = SSH_RECONNECT_MIN_S
        self.failures = 0
        self.bytes_received = 0
        self.last_connect_error = None

    def request_reconnect(self):
        self.reconnect_requested = True

    # ----- connection -----
    def transport_active(self):
        transport = self.client.get_transport() if self.client is not None else None
        return transport is not None and transport.is_active()

    def open_client(self):
        client = paramiko.SSHClient()
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        try:
            client.connect(**self.conf, timeout=10, banner_timeout=30, auth_timeout=30)
        except Exception:
            client.close()
            raise
        transport = client.get_transport()
        if transport is not None:
            transport.set_keepalive(30)
        return client

    def close_client(self):
        if self.client is not None:
            try:
                self.client.close()
            except Exception:
                pass
            self.client = None

    def run_remote(self, command, timeout=None):
        if not self.transport_active():
            raise paramiko.SSHException("SSH session not active")
        _, stdout, stderr = self.client.exec_command(command, timeout=timeout or self.COMMAND_TIMEOUT_S)
        try:
            out = stdout.read().decode(errors="replace")
            err = stderr.read().decode(errors="replace")
        finally:
            try:
                stdout.channel.close()
            except Exception:
                pass
        self.bytes_received += len(out) + len(err)
        return out, err

    def connect(self):
        try:
            self.client = self.open_client()
        except Exception as exc:
            self.client = None
            reason = describe_ssh_error(exc)
            if reason != self.last_connect_error:
                self.last_connect_error = reason
                verb = "can't reconnect" if self.connected_once else "can't connect"
                self.status.emit(
                    f"Server {self.server} {self.LABEL}: {verb}: {reason}. Will keep trying "
                    f"(at most every {SSH_RECONNECT_MAX_S} s)."
                )
            self.link.emit(self.server, self.LINK, False, reason)
            return False

        now = time.time()
        first = not self.connected_once
        self.connected_once = True
        self.connected_at = now
        self.bytes_received = 0
        self.backoff = SSH_RECONNECT_MIN_S
        self.failures = 0
        self.last_connect_error = None
        self.link.emit(self.server, self.LINK, True, "")
        if self.down_since is not None:
            down_s = now - self.down_since
            self.down_since = None
            self.status.emit(f"Server {self.server} {self.LABEL}: reconnected after {down_s:.0f} s; readings resumed.")
            if not self.down_by_request:
                self.diagnose(down_s)
            self.down_by_request = False
        self.on_connected(first)
        return True

    def mark_down(self, reason, requested=False):
        up_h = (time.time() - self.connected_at) / 3600 if self.connected_at else 0.0
        if requested:
            self.status.emit(f"Server {self.server} {self.LABEL}: reconnecting (requested from the dashboard).")
        else:
            self.status.emit(
                f"Server {self.server} {self.LABEL}: connection lost after {up_h:.1f} h "
                f"({self.bytes_received / 1e6:.0f} MB received): {reason}. Logging blanks and "
                "reconnecting automatically; the stress test carries on."
            )
        self.down_since = time.time()
        self.down_by_request = requested
        self.close_client()
        self.backoff = SSH_RECONNECT_MIN_S
        self.link.emit(self.server, self.LINK, False, reason)
        self.on_down()

    def diagnose(self, down_s):
        minutes = int(down_s / 60) + 5
        try:
            out, _ = self.run_remote(diagnose_command(self.password, minutes), timeout=30)
            for message in diagnose_messages(self.server, out, down_s):
                self.status.emit(message)
        except Exception as exc:
            self.status.emit(
                f"Server {self.server}: couldn't check why the connection dropped: {describe_ssh_error(exc)}"
            )

    def pause(self, seconds):
        end = time.time() + seconds
        while self.running and not self.reconnect_requested and time.time() < end:
            time.sleep(0.1)

    # ----- for subclasses -----
    def on_connected(self, first):
        pass

    def on_down(self):
        pass

    def poll(self):
        raise NotImplementedError

    def run(self):
        try:
            while self.running:
                if self.reconnect_requested:
                    self.reconnect_requested = False
                    if self.client is not None:
                        self.mark_down("reconnect requested from the dashboard", requested=True)
                    self.backoff = SSH_RECONNECT_MIN_S
                    self.last_connect_error = None
                if self.client is None:
                    if not self.connect():
                        self.pause(self.backoff)
                        self.backoff = min(self.backoff * 2, SSH_RECONNECT_MAX_S)
                        continue

                started = time.time()
                try:
                    self.poll()
                    self.failures = 0
                except Exception as exc:
                    self.failures += 1
                    reason = describe_ssh_error(exc)
                    if not self.transport_active() or self.failures >= SSH_FAILS_BEFORE_RECONNECT:
                        self.mark_down(reason)
                        continue
                    if self.failures == 1:
                        self.status.emit(f"Server {self.server} {self.LABEL}: read failed ({reason}); retrying.")
                self.pause(max(0.0, self.INTERVAL_S - (time.time() - started)))
        finally:
            self.close_client()


class CPUWorker(ServerLinkWorker):
    """CPU temperatures and clocks, and NVMe temperatures, from `sensors` and /proc/cpuinfo."""

    data_ready = QtCore.pyqtSignal(int, dict)
    LINK = "sensors"
    LABEL = "CPU/NVMe link"
    INTERVAL_S = 1.0
    COMMAND_TIMEOUT_S = 8

    def __init__(self, idx, conf):
        super().__init__(idx, conf)
        self.rapl_previous = (None, {})
        self.stat_previous = {}
        self.rapl_reported = None  # last RAPL state reported: "ok", "denied" or "missing"

    def on_connected(self, first):
        """Make the RAPL counters readable; repeated on every connect, since a reboot resets it."""
        self.rapl_previous = (None, {})
        self.stat_previous = {}
        try:
            self.run_remote(rapl_enable_command(self.password), timeout=15)
        except Exception:
            pass  # the next poll reports whether the counters can be read

    def report_rapl(self, zones):
        if not zones:
            state, text = "missing", "no RAPL power counters found (processor and memory power will be blank)"
        elif any(energy is None for _, energy, _ in zones.values()):
            state, text = "denied", ("can't read the RAPL power counters; check the sudo password in "
                                     "servers.json (processor and memory power will be blank)")
        else:
            state, text = "ok", "processor and memory power (RAPL) readings OK"
        if state != self.rapl_reported:
            if state != "ok" or self.rapl_reported is not None:
                self.status.emit(f"Server {self.server}: {text}.")
            self.rapl_reported = state

    def poll(self):
        out, _ = self.run_remote(CPU_COMMAND)
        cpu_part, _, rapl_part = out.partition(RAPL_MARKER)
        cpu_part, _, stat_part = cpu_part.partition(STAT_MARKER)
        data = cpu_readings(cpu_part)
        stat = parse_cpu_stat(stat_part)
        data.update(cpu_busy(self.stat_previous, stat))
        self.stat_previous = stat
        current = parse_rapl(rapl_part)
        if current[0] is not None:
            self.report_rapl(current[1])
        data.update(rapl_power(self.rapl_previous, current))
        self.rapl_previous = current
        self.data_ready.emit(self.idx, data)

    def on_down(self):
        self.rapl_previous = (None, {})
        self.stat_previous = {}
        data = cpu_readings("")  # all nan
        data.update({key: NAN for key in RAPL_KEYS + BUSY_KEYS})
        self.data_ready.emit(self.idx, data)


# ================= BMC (IPMI) WORKER =================
def parse_ipmi(out):
    """
    Return {sensor name: value} for every numeric line of `ipmitool sdr list`
    ("Exit Air Temp | 40 degrees C | ok"). "no reading" gives NaN; discrete
    status sensors ("0x00") are skipped.
    """
    readings = {}
    for line in out.splitlines():
        parts = [p.strip() for p in line.split('|')]
        if len(parts) < 2 or not parts[0]:
            continue
        name, reading = parts[0], parts[1]
        if reading.lower() == "no reading":
            readings[name] = NAN
            continue
        match = re.match(r'(-?\d+(?:\.\d+)?)\s+\S', reading)
        if match:
            readings[name] = float(match.group(1))
    return readings


class IPMIWorker(ServerLinkWorker):
    """PSU input power and the IPMI_SENSORS from one server's BMC."""

    data_ready = QtCore.pyqtSignal(int, dict)
    LINK = "bmc"
    LABEL = "BMC link"
    INTERVAL_S = IPMI_INTERVAL_S
    COMMAND_TIMEOUT_S = 15

    def __init__(self, idx, conf, sudo_password):
        super().__init__(idx, conf)
        self.sudo_password = sudo_password
        self.reported_unlisted = False
        self.empty_reported = False
        self.command = f"echo {shlex.quote(sudo_password)} | sudo -S ipmitool sdr list"

    def on_connected(self, first):
        if first:
            self.preflight()

    def preflight(self):
        """Load the IPMI driver and check the tools, once, before the first reading."""
        try:
            out, err = self.run_remote(preflight_command(self.sudo_password), timeout=30)
            for message in preflight_messages(self.server, out, err):
                self.status.emit(message)
        except Exception as exc:
            self.status.emit(f"Server {self.server} startup check failed: {describe_ssh_error(exc)}")

    def readings(self, out):
        values = parse_ipmi(out)
        data = {key: values.get(name, NAN) for name, key in IPMI_PSU_SENSORS.items()}
        data.update({ipmi_key(name): values.get(name, NAN) for name, _ in IPMI_SENSORS})
        for n, name in enumerate(DIMM_MARGIN_SENSORS, start=1):
            data[f"dimm{n}_temp"] = DIMM_MAX_TEMP_C + values.get(name, NAN)

        if values and not self.reported_unlisted:
            self.reported_unlisted = True
            known = set(IPMI_PSU_SENSORS) | {name for name, _ in IPMI_SENSORS}
            unlisted = [name for name in values if name not in known]
            if unlisted:
                self.status.emit(
                    f"Server {self.server} BMC also reports (not logged; add to "
                    f"IPMI_SENSORS to log): {', '.join(unlisted)}"
                )
        return data

    def poll(self):
        out, _ = self.run_remote(self.command)
        empty = not parse_ipmi(out)
        if empty and not self.empty_reported:
            self.status.emit(
                f"Server {self.server}: ipmitool returned no sensor readings (is the IPMI driver loaded?)"
            )
        elif not empty and self.empty_reported:
            self.status.emit(f"Server {self.server}: ipmitool readings are back.")
        self.empty_reported = empty
        self.data_ready.emit(self.idx, self.readings(out))

    def on_down(self):
        self.data_ready.emit(self.idx, self.readings(""))  # all nan


# ================= NI-DAQ WORKER =================
import nidaqmx

class DAQWorker(QtCore.QThread):
    """Reads every persisted task in DAQ_TASKS and maps channels to keys."""

    data_ready = QtCore.pyqtSignal(dict)
    status = QtCore.pyqtSignal(str)

    def __init__(self):
        super().__init__()
        self.running = True
        self.tasks = []
        self.last_errors = {}
        self.current_warned = set()

    def report_channel_map(self, task, task_name, kind, channels):
        """Log which NI MAX channel feeds which key, so the order can be verified."""
        names = list(task.channel_names)
        if len(names) != len(channels):
            self.status.emit(
                f"WARNING: DAQ task '{task_name}' has {len(names)} channels; "
                f"the dashboard expects {len(channels)}. Check DAQ_TASKS."
            )
        for i, (key, label) in enumerate(channels):
            ni_name = names[i] if i < len(names) else "MISSING"
            self.status.emit(f"{task_name} {i + 1}: {ni_name} -> {label} ({key})")

    def report_error(self, task_name, message):
        """Report a task's error once, rather than every second."""
        if self.last_errors.get(task_name) != message:
            self.last_errors[task_name] = message
            if message:
                self.status.emit(f"DAQ task '{task_name}' read error: {message}")
            else:
                self.status.emit(f"DAQ task '{task_name}' reading again.")

    def read_task(self, task, task_name, kind, channels, data):
        try:
            vals = np.atleast_1d(task.read())
            self.report_error(task_name, None)
        except Exception as exc:
            vals = []
            self.report_error(task_name, str(exc))

        for i, (key, label) in enumerate(channels):
            reading = float(vals[i]) if i < len(vals) else NAN
            if kind == "rtd":
                data[key] = reading
                continue

            if kind == "current":
                if abs(reading) > CURRENT_SANITY_LIMIT_A and key not in self.current_warned:
                    self.current_warned.add(key)
                    self.status.emit(
                        f"WARNING: {label} reads {reading:g}; expected amps. If NI MAX applies "
                        "a custom scale to this channel, the mA conversion here is wrong."
                    )
                raw = reading * 1000.0
            else:
                raw = reading
            data[f"{key}_raw"] = raw
            data[key] = scale_signal(key, raw)

    def run(self):
        for task_name, kind, channels in DAQ_TASKS:
            try:
                task = nidaqmx.system.storage.persisted_task.PersistedTask(task_name).load()
                self.report_channel_map(task, task_name, kind, channels)
                task.start()
                self.tasks.append((task, task_name, kind, channels))
            except Exception as exc:
                self.status.emit(f"DAQ task '{task_name}' startup error: {exc}")

        loaded = {task_name for _, task_name, _, _ in self.tasks}
        try:
            while self.running:
                data = {}
                for task, task_name, kind, channels in self.tasks:
                    self.read_task(task, task_name, kind, channels, data)
                # Tasks that failed to load log NaN rather than nothing.
                for task_name, kind, channels in DAQ_TASKS:
                    if task_name not in loaded:
                        for key, _ in channels:
                            data[key] = NAN
                            if kind != "rtd":
                                data[f"{key}_raw"] = NAN
                self.data_ready.emit(data)
                time.sleep(1.0)
        finally:
            for task, _, _, _ in self.tasks:
                try:
                    task.stop()
                    task.close()
                except Exception:
                    pass


# ================= PICO POWER WORKER =================
# Sensor entries in the Pico's reply look like "ina3221_0x40" or "ina260_0x45".
PICO_SENSOR_KEY = re.compile(r"^(ina3221|ina260)_0x([0-9a-fA-F]{1,2})$")


def pico_outputs(reply, shunt_ohm):
    """
    Turn one reply from the Pico firmware (main.py) into [(output name, watts)].

    The order matches read_power.py: buses by name, sensors by address, then
    INA3221 channels 1-3. A sensor that is listed but failed to read gives NaN,
    so the outputs after it keep their numbers. Also returns a list of problems.
    """
    outputs = []
    problems = []

    for bus_name, bus in sorted(reply.items()):
        if not isinstance(bus, dict):
            continue
        if bus.get("error"):
            problems.append(f"{bus_name}: {bus['error']}")

        sensors = []
        for key, entry in bus.items():
            match = PICO_SENSOR_KEY.match(key)
            if match and isinstance(entry, dict):
                sensors.append((int(match.group(2), 16), match.group(1), entry))

        for address, kind, entry in sorted(sensors, key=lambda s: (s[0], s[1])):
            ok = bool(entry.get("ok"))
            if not ok:
                problems.append(
                    f"{bus_name} {kind.upper()} 0x{address:02x}: {entry.get('error', 'unknown error')}"
                )
            data = entry.get("data", {}) if ok else {}

            if kind == "ina3221":
                for channel in ("1", "2", "3"):
                    name = f"{bus_name} INA3221 0x{address:02x} CH{channel}"
                    try:
                        values = data[channel]
                        amps = float(values["shunt_voltage_mV"]) / 1000 / shunt_ohm
                        watts = amps * float(values["bus_voltage_V"])
                    except (KeyError, TypeError, ValueError):
                        watts = NAN
                    outputs.append((name, watts))
            else:
                name = f"{bus_name} INA260 0x{address:02x}"
                try:
                    # The INA260 power register is unsigned, so keep the current's direction.
                    watts = math.copysign(
                        float(data["power_mW"]) / 1000, float(data["current_mA"])
                    )
                except (KeyError, TypeError, ValueError):
                    watts = NAN
                outputs.append((name, watts))

    return outputs, problems


class PicoPowerWorker(QtCore.QThread):
    data_ready = QtCore.pyqtSignal(dict)
    status = QtCore.pyqtSignal(str)

    def __init__(self, label, port, keys):
        """
        label: name used in status messages, e.g. "Server 3" or "CDU"
        port:  serial port
        keys:  column key for each output, in output order
        """
        super().__init__()
        self.label = label
        self.port = port
        self.keys = keys
        self.running = True
        self.ser = None
        self.slots = {}        # output name -> column key, fixed by the first reading
        self.ignored = set()
        self.last_problems = None
        self.last_error = None

    def request_reading(self):
        self.ser.reset_input_buffer()
        self.ser.write(b"read\n")
        self.ser.flush()

        deadline = time.monotonic() + PICO_READ_TIMEOUT_S
        while self.running and time.monotonic() < deadline:
            line = self.ser.readline().decode("utf-8", errors="replace").strip()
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
        raise TimeoutError("no valid reply from the Pico")

    def assign_outputs(self, outputs):
        """Give each newly seen output the next free column, and keep it there."""
        for name, _ in outputs:
            if name in self.slots or name in self.ignored:
                continue
            if len(self.slots) < len(self.keys):
                key = self.keys[len(self.slots)]
                self.slots[name] = key
                self.status.emit(
                    f"Pico {self.label}: output {len(self.slots)} = {name} -> "
                    f"{LABELS.get(key, key)}"
                )
            else:
                self.ignored.add(name)
                self.status.emit(
                    f"Pico {self.label}: {name} found, but all {len(self.keys)} "
                    "columns are in use, so it is not logged."
                )

    def report_error(self, message):
        if message != self.last_error:
            self.last_error = message
            if message:
                self.status.emit(f"Pico {self.label} read error: {message}")
            else:
                self.status.emit(f"Pico {self.label} reading again.")

    def run(self):
        try:
            self.ser = serial.Serial(self.port, PICO_BAUD, timeout=0.2, write_timeout=2)
            time.sleep(1)

            while self.running:
                data = {key: NAN for key in self.keys}
                try:
                    reply = self.request_reading()
                    outputs, problems = pico_outputs(reply, INA3221_SHUNT_OHM)
                    self.assign_outputs(outputs)
                    for name, watts in outputs:
                        if name in self.slots:
                            data[self.slots[name]] = watts

                    if problems != self.last_problems:
                        self.last_problems = problems
                        for problem in problems:
                            self.status.emit(f"Pico {self.label} sensor problem: {problem}")
                    self.report_error(None)
                except Exception as exc:
                    self.report_error(str(exc))
                self.data_ready.emit(data)
                time.sleep(1.0)
        except Exception as exc:
            self.status.emit(f"Pico {self.label} serial startup error on {self.port}: {exc}")
        finally:
            try:
                if self.ser is not None and self.ser.is_open:
                    self.ser.close()
            except Exception:
                pass


# ================= PWM WORKER =================
class PWMWorker(QtCore.QThread):
    """Owns one PWM module's serial port. The GUI queues commands with request()."""

    settings = QtCore.pyqtSignal(str, dict)
    status = QtCore.pyqtSignal(str)

    def __init__(self, key, label, port):
        super().__init__()
        self.key = key
        self.label = label
        self.port = port
        self.running = True
        self.pwm = None
        self.commands = queue.Queue()

    def request(self, action, value=None, quiet=False):
        """action is "duty" (percent), "freq" (Hz) or "read". quiet skips the status message."""
        self.commands.put((action, value, quiet))

    def close_port(self):
        if self.pwm is not None:
            try:
                self.pwm.close()
            except Exception:
                pass
            self.pwm = None

    def handle(self, action, value, quiet=False):
        if self.pwm is None:
            # Opened on demand, so a module plugged in later works on the next command.
            self.pwm = PWMModule(self.port)

        if action == "duty":
            self.pwm.set_duty(value)
            self.settings.emit(self.key, {"duty": int(value)})
            if not quiet:
                self.status.emit(f"{self.label}: duty set to {int(value)}%")
        elif action == "freq":
            actual = self.pwm.set_frequency(value)
            self.settings.emit(self.key, {"freq": actual})
            self.status.emit(f"{self.label}: frequency set to {format_hz(actual)}")
        elif action == "read":
            reading = self.pwm.read()
            values = {}
            if reading.duty_percent is not None:
                values["duty"] = reading.duty_percent
            if reading.frequency_hz is not None:
                values["freq"] = reading.frequency_hz
            if values:
                self.settings.emit(self.key, values)
            self.status.emit(f"{self.label} ({self.port}): {reading}")

    def run(self):
        self.request("read")  # report the module's current settings at startup
        try:
            while self.running:
                try:
                    action, value, quiet = self.commands.get(timeout=0.2)
                except queue.Empty:
                    continue
                try:
                    self.handle(action, value, quiet)
                except (PWMError, ValueError) as exc:
                    self.status.emit(f"{self.label} PWM {action} failed: {exc}")
                except Exception as exc:
                    # Port problem: close it, so the next command reopens it.
                    self.status.emit(f"{self.label} PWM {action} failed on {self.port}: {exc}")
                    self.close_port()
        finally:
            self.close_port()


# ================= HEATER WORKER =================
class HeaterWorker(QtCore.QThread):
    """
    Owns the heaters' digital-output task: one line per heater, in HEATERS order.
    Every write sets all lines at once, from the newest state requested for each.
    """

    output = QtCore.pyqtSignal(list)   # states confirmed written, one bool per heater
    status = QtCore.pyqtSignal(str)

    def __init__(self, task_name, count):
        super().__init__()
        self.task_name = task_name
        self.count = count
        self.running = True
        self.task = None
        self.wanted = [False] * count
        self.commands = queue.Queue()
        self.last_error = None

    def request(self, index, on):
        self.commands.put((index, bool(on)))

    def load_task(self):
        task = nidaqmx.system.storage.persisted_task.PersistedTask(self.task_name).load()
        channels = len(list(task.channel_names))
        if channels != self.count:
            try:
                task.close()
            except Exception:
                pass
            raise RuntimeError(
                f"the task has {channels} channel(s); it needs {self.count}, "
                "one line per heater with CDU 1 first"
            )
        return task

    def write(self):
        if self.task is None:
            # Loaded on demand, so a failed load is retried on the next request.
            self.task = self.load_task()
        states = list(self.wanted)
        self.task.write(states)
        self.output.emit(states)

    def close_task(self):
        if self.task is not None:
            try:
                self.task.stop()
                self.task.close()
            except Exception:
                pass
            self.task = None

    def run(self):
        self.commands.put(None)  # write every heater off at start
        try:
            while self.running:
                try:
                    item = self.commands.get(timeout=0.2)
                except queue.Empty:
                    continue
                while True:  # apply everything queued, then write once
                    if item is not None:
                        index, on = item
                        self.wanted[index] = on
                    try:
                        item = self.commands.get_nowait()
                    except queue.Empty:
                        break
                try:
                    self.write()
                    if self.last_error:
                        self.status.emit("Heater outputs working again.")
                    self.last_error = None
                except Exception as exc:
                    if str(exc) != self.last_error:
                        self.status.emit(f"Heater task '{self.task_name}' write failed: {exc}")
                    self.last_error = str(exc)
                    self.close_task()
        finally:
            self.wanted = [False] * self.count
            try:
                self.write()
                self.status.emit("Heaters switched off (dashboard closing).")
            except Exception as exc:
                self.status.emit(f"Could not switch the heaters off on exit: {exc}")
            self.close_task()


# ================= LIQUID SAFETY WORKER =================
class StressStopWorker(QtCore.QThread):
    """Keeps stress-ng stopped on the servers of any tripped loop."""

    status = QtCore.pyqtSignal(str)

    def __init__(self):
        super().__init__()
        self.running = True
        self.lock = threading.Lock()
        self.servers = set()
        self.last_stop = {}
        self.wake = threading.Event()

    def set_servers(self, servers):
        with self.lock:
            self.servers = set(servers)
        self.wake.set()  # stop newly tripped servers straight away

    def stop(self, server):
        conf = SERVER_CONFIGS[server - 1]
        try:
            client = paramiko.SSHClient()
            client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
            client.connect(**conf, timeout=5)
            _, stdout, _ = client.exec_command("pkill -f stress-ng")
            stdout.channel.recv_exit_status()
            client.close()
        except Exception as exc:
            self.status.emit(f"SAFETY: could not stop stress-ng on server {server}: {exc}")

    def run(self):
        while self.running:
            self.wake.wait(0.5)
            self.wake.clear()
            with self.lock:
                servers = sorted(self.servers)
            now = time.time()
            for server in servers:
                if now - self.last_stop.get(server, float("-inf")) >= SAFETY_REPEAT_S:
                    self.last_stop[server] = now
                    self.stop(server)
            # Forget reset servers, so a new trip stops them immediately.
            for server in list(self.last_stop):
                if server not in servers:
                    del self.last_stop[server]


# ================= MAIN DASHBOARD =================
class Dashboard(QtWidgets.QWidget):
    # The stress sequence runs on a plain Python thread, so it must reach the GUI through signals.
    stress_log = QtCore.pyqtSignal(str)
    stress_state_changed = QtCore.pyqtSignal()

    def __init__(self):
        super().__init__()
        self.start_time = time.time()
        self.savings_tracker = SavingsTracker()  # energy saved over the last 24 h
        self.last_metrics_time = None
        self.running = True
        self._pending_events = []   # status messages waiting for the events file
        self.events_path = None
        self.link_state = {}        # (server, "sensors"/"bmc") -> True/False
        self.server_links = []      # CPU/NVMe and BMC link workers
        self.last_log_slot = None   # which LOG_INTERVAL_S slot was last written

        self.setWindowTitle("6-Server Thermal + CDU + Pico Power + PWM + Stress Dashboard")
        self.resize(1500, 1000)

        self.stress_log.connect(self.log_status)
        self.stress_state_changed.connect(self.update_stress_controls)

        main_layout = QtWidgets.QVBoxLayout(self)

        self.ambient_lbl = QtWidgets.QLabel("Ambient In: -- °C")
        self.ambient_lbl.setAlignment(QtCore.Qt.AlignCenter)
        self.ambient_lbl.setStyleSheet(
            "font-size: 28px; font-weight: bold; padding: 8px; "
            "background-color: #222; color: white; border-radius: 6px;"
        )
        main_layout.addWidget(self.ambient_lbl)

        link_row = QtWidgets.QHBoxLayout()
        self.link_lbl = QtWidgets.QLabel("Server links: connecting...")
        self.link_lbl.setWordWrap(True)
        self.reconnect_btn = QtWidgets.QPushButton("Reconnect SSH")
        self.reconnect_btn.setToolTip("Drop and reopen every server's CPU/NVMe and BMC connection. The stress test carries on.")
        self.reconnect_btn.clicked.connect(self.reconnect_all)
        link_row.addWidget(self.link_lbl, 1)
        link_row.addWidget(self.reconnect_btn)
        main_layout.addLayout(link_row)

        self.times = np.zeros(BUFFER_SIZE)
        self.curves = {}
        self.buffers = {}
        self.latest_data = {}
        self.workers = []
        self.plots = []
        self.pwm_workers = {}
        self.pwm_widgets = {}
        self.updated_at = {}

        # PWM curve state.
        self.pwm_modes = {key: "manual" for key, _, _ in PWM_DEVICES}
        self.pwm_curves = {}          # applied curves only
        self.pwm_requested = {}       # key -> (duty, time) last sent by curve control
        self.pwm_curve_faults = set()
        self.curve_widgets = {}

        # Heater state, one entry per heater.
        self.heater_worker = None
        self.heaters = {}
        for index, (key, label, sensor) in enumerate(HEATERS):
            self.heaters[key] = {
                "index": index,
                "label": label,
                "mode": "manual",
                "manual_on": False,
                "cmd": False,              # what control wants
                "confirmed": None,         # what was last written to the line
                "last_request": (None, 0.0),
                "reason": None,
                "cfg": {
                    "sensor": sensor,
                    "setpoint": HEATER_DEFAULT_SETPOINT_C,
                    "deadband": HEATER_DEFAULT_DEADBAND_C,
                },
                "widgets": {},
            }

        self.tabs = QtWidgets.QTabWidget()
        main_layout.addWidget(self.tabs, stretch=1)
        self._build_tabs()

        # Stress-control state. Manual mode is the default.
        self.stress_mode = "manual"
        self.stress_active = False
        self.stress_stop_event = threading.Event()
        self.stress_lock = threading.Lock()
        self.selected_stress_csv = None
        self.current_stress = {
            "stress_active": 0,
            "stress_mode": "idle",
            "stress_step": 0,
            "stress_duration_s": 0,
            "stress_cpu_load": 0,
            "stress_memory_workers": 0,
            "stress_memory_GB_per_worker": 0,
        }

        stress_box = QtWidgets.QGroupBox("Stress Control")
        stress_layout = QtWidgets.QGridLayout()

        self.manual_radio = QtWidgets.QRadioButton("Manual")
        self.auto_radio = QtWidgets.QRadioButton("Automatic CSV")
        self.manual_radio.setChecked(True)
        self.manual_radio.toggled.connect(self.on_stress_mode_changed)
        self.auto_radio.toggled.connect(self.on_stress_mode_changed)

        self.manual_duration = QtWidgets.QSpinBox()
        self.manual_duration.setRange(1, 86400)
        self.manual_duration.setValue(60)
        self.manual_duration.setSuffix(" s")

        self.manual_cpu = QtWidgets.QSpinBox()
        self.manual_cpu.setRange(1, 100)
        self.manual_cpu.setValue(50)
        self.manual_cpu.setSuffix(" %")

        self.manual_vm = QtWidgets.QSpinBox()
        self.manual_vm.setRange(0, 64)
        self.manual_vm.setValue(2)

        self.manual_mem = QtWidgets.QDoubleSpinBox()
        self.manual_mem.setRange(0.0, 1024.0)
        self.manual_mem.setValue(4.0)
        self.manual_mem.setDecimals(2)
        self.manual_mem.setSuffix(" GB")

        self.select_csv_btn = QtWidgets.QPushButton("Select Stress CSV")
        self.select_csv_btn.clicked.connect(self.select_stress_csv)
        self.csv_path_lbl = QtWidgets.QLabel("No CSV selected")

        self.start_stress_btn = QtWidgets.QPushButton("Start Stress")
        self.start_stress_btn.clicked.connect(self.start_selected_stress)

        self.stop_stress_btn = QtWidgets.QPushButton("Stop Stress")
        self.stop_stress_btn.clicked.connect(self.stop_active_stress)
        self.stop_stress_btn.setEnabled(False)

        row = 0
        stress_layout.addWidget(self.manual_radio, row, 0)
        stress_layout.addWidget(self.auto_radio, row, 1)
        row += 1
        stress_layout.addWidget(QtWidgets.QLabel("Manual Duration"), row, 0)
        stress_layout.addWidget(self.manual_duration, row, 1)
        stress_layout.addWidget(QtWidgets.QLabel("CPU Load"), row, 2)
        stress_layout.addWidget(self.manual_cpu, row, 3)
        row += 1
        stress_layout.addWidget(QtWidgets.QLabel("Memory Workers"), row, 0)
        stress_layout.addWidget(self.manual_vm, row, 1)
        stress_layout.addWidget(QtWidgets.QLabel("Memory / Worker"), row, 2)
        stress_layout.addWidget(self.manual_mem, row, 3)
        row += 1
        stress_layout.addWidget(self.select_csv_btn, row, 0)
        stress_layout.addWidget(self.csv_path_lbl, row, 1, 1, 3)
        row += 1
        self.start_step = QtWidgets.QSpinBox()
        self.start_step.setRange(1, 100000)
        self.start_step.setValue(1)
        self.start_step.setPrefix("Start at step ")
        self.start_step.setToolTip("Resume an automatic CSV part-way through, e.g. after restarting the dashboard.")
        stress_layout.addWidget(self.start_step, row, 0, 1, 2)
        row += 1
        stress_layout.addWidget(self.start_stress_btn, row, 0, 1, 2)
        stress_layout.addWidget(self.stop_stress_btn, row, 2, 1, 2)

        # Liquid outlet safety: limit, Apply, Reset and status for each loop.
        self.safety = {}
        for key, label, sensor, servers, limit in SAFETY_LOOPS:
            servers_text = "/".join(f"S{s}" for s in servers)
            spin = QtWidgets.QDoubleSpinBox()
            spin.setRange(0.0, 150.0)
            spin.setDecimals(1)
            spin.setSingleStep(0.5)
            spin.setSuffix(" °C")
            spin.setValue(limit)
            apply_btn = QtWidgets.QPushButton("Apply")
            apply_btn.clicked.connect(lambda _=False, k=key: self.apply_safety_limit(k))
            reset_btn = QtWidgets.QPushButton("Reset")
            reset_btn.clicked.connect(lambda _=False, k=key: self.reset_safety(k))
            state = QtWidgets.QLabel()
            state.setWordWrap(True)

            row += 1
            stress_layout.addWidget(QtWidgets.QLabel(f"{servers_text} outlet limit"), row, 0)
            stress_layout.addWidget(spin, row, 1)
            stress_layout.addWidget(apply_btn, row, 2)
            stress_layout.addWidget(reset_btn, row, 3)
            row += 1
            stress_layout.addWidget(state, row, 0, 1, 4)

            self.safety[key] = {
                "label": label, "sensor": sensor, "servers": list(servers), "limit": limit,
                "tripped": False, "reason": None, "missing_since": None,
                "widgets": {"limit": spin, "apply": apply_btn, "reset": reset_btn, "state": state},
            }
            self.update_safety_display(key, NAN)

        stress_box.setLayout(stress_layout)

        control_row = QtWidgets.QHBoxLayout()
        control_row.addWidget(stress_box)
        control_row.addWidget(self._build_pwm_box())
        control_row.addWidget(self._build_heater_box())
        main_layout.addLayout(control_row)

        self.update_stress_controls()

        controls = QtWidgets.QHBoxLayout()
        self.stop_btn = QtWidgets.QPushButton("STOP MONITORING & EXIT")
        self.stop_btn.clicked.connect(self.stop_monitoring)
        controls.addWidget(self.stop_btn)
        main_layout.addLayout(controls)

        self.status_box = QtWidgets.QTextEdit()
        self.status_box.setReadOnly(True)
        self.status_box.setMaximumHeight(120)
        # Keep the on-screen log short: a huge one slows the whole window down.
        self.status_box.document().setMaximumBlockCount(STATUS_MAX_LINES)
        main_layout.addWidget(self.status_box)

        for key, _, _ in PWM_DEVICES:
            self.apply_pwm_curve(key)
        for key in self.heaters:
            self.update_heater_display(key, NAN)

        self._build_logger()
        self._start_workers()

        self.timer = QtCore.QTimer()
        self.timer.timeout.connect(self.tick)
        self.timer.start(1000)

    # ---------- plots ----------
    def _add_plot(self, layout, title, y_label, units=None, legend_columns=1, colspan=1):
        plot = layout.addPlot(title=title, colspan=colspan)
        plot.addLegend(colCount=legend_columns)
        plot.setLabel('left', y_label, units=units)
        plot.setLabel('bottom', 'Elapsed Time', units='s')
        # Show values as they are: no "(x0.001)", "ks" or "kMHz" rescaling.
        plot.getAxis('left').enableAutoSIPrefix(False)
        plot.getAxis('bottom').enableAutoSIPrefix(False)
        # Plots aren't X-linked: pyqtgraph aligns linked plots by screen position,
        # which breaks for plots of different widths. tick() sets every range instead.
        self.plots.append(plot)
        return plot

    def _add_curves(self, plot, items):
        """Add (key, name, width) curves to a plot, with evenly spaced colors."""
        for i, (key, name, width) in enumerate(items):
            pen = pg.mkPen(pg.intColor(i, hues=max(len(items), 2)), width=width)
            self.curves[key] = plot.plot(pen=pen, name=name, connect='finite')
            self.buffers[key] = np.full(BUFFER_SIZE, np.nan)
            self.latest_data[key] = NAN

    def _build_tabs(self):
        for title, servers in SERVER_GROUPS:
            self._build_server_tab(title, servers)
        self._build_cdu_temp_tab()
        self._build_hydraulics_tab()
        self._build_bmc_tab()
        self._build_curve_tab()
        self._build_metrics_tab()

    def _build_server_tab(self, title, servers):
        layout = pg.GraphicsLayoutWidget()
        self.tabs.addTab(layout, title)

        thermal_plot = self._add_plot(
            layout, f"Thermals: {title}", 'Temperature', units='°C', legend_columns=2
        )
        layout.nextRow()
        power_plot = self._add_plot(layout, f"CPU Package + RAM Power: {title}", 'Power', units='W', legend_columns=2)
        layout.nextRow()
        clock_plot = self._add_plot(layout, f"CPU Clock: {title}", 'Clock', units='MHz')
        self._add_curves(clock_plot, [
            (f"s{s}_cpu{c}_mhz", f"S{s} CPU {c}", 2)
            for s in servers for c in range(1, CPUS_PER_SERVER + 1)
        ])
        layout.nextRow()
        busy_plot = self._add_plot(layout, f"CPU Busy: {title}", 'Busy', units='%')
        self._add_curves(busy_plot, [
            (f"s{s}_cpu{c}_busy_pct", f"S{s} CPU {c}", 2)
            for s in servers for c in range(1, CPUS_PER_SERVER + 1)
        ])

        thermal_items = []
        power_items = []
        for s in servers:
            thermal_items.append((f"s{s}_cpu_avg", f"S{s} CPU Avg", 2))
            thermal_items += [
                (f"s{s}_cpu{c}_temp", f"S{s} CPU {c}", 2) for c in range(1, CPUS_PER_SERVER + 1)
            ]
            thermal_items += [
                (f"s{s}_nvme_1", f"S{s} NVMe 1", 2),
                (f"s{s}_nvme_2", f"S{s} NVMe 2", 2),
            ]
            thermal_items += [
                (f"s{s}_dimm{n}_temp", f"S{s} DIMM {n}", 1)
                for n in range(1, len(DIMM_MARGIN_SENSORS) + 1)
            ]
            thermal_items += [(key, LABELS[key], 1) for key in SERVER_RTDS[s]]

            # PSU input power is still logged and shown on the Key Metrics tab.
            power_items += [
                (f"s{s}_cpu{c}_{kind}_pwr", f"S{s} CPU {c} {label}", 2)
                for c in range(1, CPUS_PER_SERVER + 1)
                for kind, label in (("pkg", "Package"), ("dram", "RAM"))
            ]
            power_items += [
                (f"s{s}_pico_pwr_{n}", f"S{s} Pico Output {n}", 1)
                for n in range(1, PICO_OUTPUTS + 1)
            ]

        self._add_curves(thermal_plot, thermal_items)
        self._add_curves(power_plot, power_items)

    def _build_cdu_temp_tab(self):
        layout = pg.GraphicsLayoutWidget()
        self.tabs.addTab(layout, "CDU + RDHX Temps")

        for i, (title, keys) in enumerate(CDU_TEMP_PLOTS):
            if i == 2:
                layout.nextRow()
            plot = self._add_plot(layout, title, 'Temperature', units='°C')
            self._add_curves(plot, [(key, LABELS[key], 2) for key in keys])

        heater_plot = self._add_plot(layout, "Cartridge Heater Outputs (1 = on)", 'Heater')
        # Different widths, so both lines stay visible when they overlap.
        self._add_curves(heater_plot, [
            (f"{key}_on", label, 4 if i == 0 else 2) for i, (key, label, _) in enumerate(HEATERS)
        ])

    def _build_hydraulics_tab(self):
        layout = pg.GraphicsLayoutWidget()
        self.tabs.addTab(layout, "Flow, Pressure + Pumps")

        for title, y_label, unit, keys in HYDRAULIC_PLOTS:
            plot = self._add_plot(layout, f"{title} ({unit})", y_label)
            self._add_curves(plot, [(key, LABELS[key], 2) for key in keys])

        layout.nextRow()
        power_plot = self._add_plot(layout, "Pump + RDHX Fan Power", 'Power', units='W')
        self._add_curves(power_plot, [
            (key, LABELS.get(key, f"CDU Pico Output {n}"), 2 if key in CDU_PICO_LABELS else 1)
            for n, key in enumerate(CDU_PICO_KEYS, start=1)
        ])

        duty_plot = self._add_plot(layout, "PWM Duty (%)", 'Duty')
        self._add_curves(duty_plot, [
            (f"{key}_pwm_duty", label, 2) for key, label, _ in PWM_DEVICES
        ])

        raw_plot = self._add_plot(layout, "Raw Signals (mA / V)", 'mA / V')
        self._add_curves(raw_plot, [
            (f"{key}_raw", f"{LABELS[key]} ({RAW_UNITS[DAQ_KINDS[key]]})", 1)
            for key in SIGNAL_KEYS
        ])

    def _build_bmc_tab(self):
        """A few key BMC sensors for all servers. Every IPMI_SENSORS value is logged."""
        layout = pg.GraphicsLayoutWidget()
        self.tabs.addTab(layout, "BMC (IPMI)")
        servers = range(1, NUM_SERVERS + 1)

        plots = [
            ("System Airflow (CFM)", "Airflow", ["System Airflow"]),
            ("Front Panel + Exit Air Temp (°C)", "Temperature", ["Front Panel Temp", "Exit Air Temp"]),
            ("CPU Thermal Control (%)", "Thermal Control", ["P0 D1 Thm Ctrl %", "P1 D1 Thm Ctrl %"]),
            ("CPU Temp from BMC (°C)", "Temperature", ["P0 D1 Abs Temp", "P1 D1 Abs Temp"]),
        ]
        for i, (title, y_label, names) in enumerate(plots):
            if i == 2:
                layout.nextRow()
            plot = self._add_plot(layout, title, y_label, legend_columns=2)
            self._add_curves(plot, [
                (f"s{s}_{ipmi_key(name)}", f"S{s} {name}", 2 if j == 0 else 1)
                for s in servers for j, name in enumerate(names)
            ])

    # ---------- Key Metrics tab ----------
    def _metric_card(self, title, color):
        """A white card with a coloured title bar; returns (frame, grid)."""
        card = QtWidgets.QFrame()
        card.setObjectName("card")
        card.setStyleSheet(
            f"QFrame#card {{ background: white; border: 2px solid {color}; border-radius: 10px; }}"
        )
        grid = QtWidgets.QGridLayout(card)
        grid.setContentsMargins(0, 0, 0, 8)
        grid.setVerticalSpacing(2)
        header = QtWidgets.QLabel(title)
        header.setStyleSheet(
            f"background: {color}; color: white; font-size: 15px; font-weight: bold; "
            "padding: 6px 10px; border-top-left-radius: 8px; border-top-right-radius: 8px;"
        )
        grid.addWidget(header, 0, 0, 1, 3)
        return card, grid

    def _metric_row(self, grid, row, label, unit_hint=""):
        name = QtWidgets.QLabel(label)
        name.setStyleSheet("color: #3c4043; font-size: 12px; padding-left: 12px;")
        value = QtWidgets.QLabel("--")
        value.setStyleSheet("color: #111; font-size: 17px; font-weight: bold; padding-right: 6px;")
        value.setAlignment(QtCore.Qt.AlignRight | QtCore.Qt.AlignVCenter)
        detail = QtWidgets.QLabel(unit_hint)
        detail.setStyleSheet("color: #6b6f76; font-size: 11px; padding-right: 12px;")
        grid.addWidget(name, row, 0)
        grid.addWidget(value, row, 1)
        grid.addWidget(detail, row, 2)
        return value, detail

    def _section_label(self, grid, row, text, color):
        label = QtWidgets.QLabel(text.upper())
        label.setStyleSheet(
            f"color: {color}; font-size: 11px; font-weight: bold; letter-spacing: 1px; "
            f"padding: 8px 12px 2px 12px; border-bottom: 1px solid {color};"
        )
        grid.addWidget(label, row, 0, 1, 3)

    def _build_metrics_tab(self):
        """Live key performance metrics for each cooling configuration, as numbers."""
        page = QtWidgets.QWidget()
        page.setObjectName("metricsPage")
        page.setStyleSheet("QWidget#metricsPage { background: #f3f4f7; }")
        outer = QtWidgets.QVBoxLayout(page)
        self.metric_widgets = {"configs": {}, "savings": {}, "loops": {}}

        title = QtWidgets.QLabel("Key Performance Metrics (per server)")
        title.setStyleSheet("font-size: 16px; font-weight: bold; color: #1f2328; padding: 4px;")
        outer.addWidget(title)

        # Savings relative to the air-cooled baseline.
        row = QtWidgets.QHBoxLayout()
        for cfg in METRIC_CONFIGS:
            if cfg["key"] == BASELINE_CONFIG:
                continue
            card, grid = self._metric_card(f"{cfg['name']} vs air-cooled", cfg["color"])
            widgets = {}
            for i, (key, label, unit, _) in enumerate(SAVINGS_ROWS, start=1):
                widgets[key] = self._metric_row(grid, i, label, unit)
            self.metric_widgets["savings"][cfg["key"]] = widgets
            row.addWidget(card)
        outer.addLayout(row)

        # One card per configuration.
        row = QtWidgets.QHBoxLayout()
        for cfg in METRIC_CONFIGS:
            servers = ", ".join(f"S{n}" for n in cfg["servers"])
            card, grid = self._metric_card(f"{cfg['name']}  ·  {servers}", cfg["color"])
            widgets, r = {}, 1
            for section, color, rows in METRIC_SECTIONS:
                self._section_label(grid, r, section, color)
                r += 1
                for key, label, unit, _ in rows:
                    widgets[key] = self._metric_row(grid, r, label, unit)
                    r += 1
            self.metric_widgets["configs"][cfg["key"]] = widgets
            row.addWidget(card)
        outer.addLayout(row)

        # Coolant loops.
        row = QtWidgets.QHBoxLayout()
        for key, name, color in (("cdu1", "CDU 1 loop (S3, S4)", "#e0601f"),
                                 ("cdu2", "CDU 2 loop + RDHX (S5, S6)", "#14996a")):
            card, grid = self._metric_card(name, color)
            widgets = {}
            for i, (metric, label, unit, _) in enumerate(LOOP_ROWS[key], start=1):
                widgets[metric] = self._metric_row(grid, i, label, unit)
            self.metric_widgets["loops"][key] = widgets
            row.addWidget(card)
        outer.addLayout(row)

        note = QtWidgets.QLabel(
            "Compute = CPU package + RAM power reported by the processors (RAPL). Cooling = server fan power "
            "(sum of the server's Pico outputs) + its share of the loop pump and RDHX fan power (split equally "
            "between the two servers on a loop). Total = PSU input + loop share. Savings = air-cooled total − "
            "configuration total, integrated over the past 24 h; the annual projection scales that to a year. "
            "Heat to liquid uses DOWFROST LC 25 properties at each loop's mean temperature. "
            "Small grey text: each server's value."
        )
        note.setWordWrap(True)
        note.setStyleSheet("color: #5f6368; font-size: 11px; padding: 4px;")
        outer.addWidget(note)
        outer.addStretch(1)

        scroll = QtWidgets.QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(page)
        self.tabs.addTab(scroll, "Key Metrics")

    def update_metrics_tab(self, metrics):
        """Write the latest compute_metrics() values into the Key Metrics tab."""
        widgets = getattr(self, "metric_widgets", None)
        if not widgets:
            return
        decimals = {key: d for _, _, rows in METRIC_SECTIONS for key, _, _, d in rows}
        units = {key: u for _, _, rows in METRIC_SECTIONS for key, _, u, _ in rows}
        for cfg in METRIC_CONFIGS:
            values = metrics["configs"][cfg["key"]]
            for key, (value_lbl, detail_lbl) in widgets["configs"][cfg["key"]].items():
                value_lbl.setText(fmt_metric(values[key], decimals[key]))
                per_server = "  ".join(
                    f"S{n} {fmt_metric(metrics['servers'][n][key], decimals[key])}" for n in cfg["servers"]
                )
                detail_lbl.setText(f"{units[key]}   {per_server}".strip())
        for key, rows in widgets["savings"].items():
            values = metrics["savings"][key]
            for metric, (value_lbl, _) in rows.items():
                d = next(dd for k, _, _, dd in SAVINGS_ROWS if k == metric)
                value_lbl.setText(fmt_metric(values[metric], d))
        for key, rows in widgets["loops"].items():
            values = metrics["loops"][key]
            for metric, (value_lbl, _) in rows.items():
                d = next(dd for k, _, _, dd in LOOP_ROWS[key] if k == metric)
                value_lbl.setText(fmt_metric(values[metric], d))

    # ---------- PWM controls ----------
    def _build_pwm_box(self):
        box = QtWidgets.QGroupBox("Pump / Fan PWM")
        grid = QtWidgets.QGridLayout()

        headers = ["Device", "Mode", "Duty", "", "Frequency", "", "", "Last confirmed"]
        for col, text in enumerate(headers):
            grid.addWidget(QtWidgets.QLabel(text), 0, col)

        for row, (key, label, port) in enumerate(PWM_DEVICES, start=1):
            mode = QtWidgets.QComboBox()
            mode.addItem("Manual", "manual")
            mode.addItem("Curve", "curve")
            mode.currentIndexChanged.connect(lambda _=0, k=key: self.on_pwm_mode_changed(k))

            duty = QtWidgets.QSpinBox()
            duty.setRange(1, 100)
            duty.setValue(25)
            duty.setSuffix(" %")

            freq = QtWidgets.QSpinBox()
            freq.setRange(1, 150000)
            freq.setSingleStep(100)
            freq.setValue(PWM_DEFAULT_FREQ_HZ)
            freq.setSuffix(" Hz")

            duty_btn = QtWidgets.QPushButton("Set Duty")
            duty_btn.clicked.connect(lambda _=False, k=key: self.set_pwm_duty(k))
            freq_btn = QtWidgets.QPushButton("Set Freq")
            freq_btn.clicked.connect(lambda _=False, k=key: self.set_pwm_freq(k))
            read_btn = QtWidgets.QPushButton("Read")
            read_btn.clicked.connect(lambda _=False, k=key: self.read_pwm(k))
            state = QtWidgets.QLabel("--")

            grid.addWidget(QtWidgets.QLabel(f"{label} ({port})"), row, 0)
            grid.addWidget(mode, row, 1)
            grid.addWidget(duty, row, 2)
            grid.addWidget(duty_btn, row, 3)
            grid.addWidget(freq, row, 4)
            grid.addWidget(freq_btn, row, 5)
            grid.addWidget(read_btn, row, 6)
            grid.addWidget(state, row, 7)

            self.pwm_widgets[key] = {
                "label": label,
                "mode": mode,
                "duty": duty,
                "duty_btn": duty_btn,
                "freq": freq,
                "state": state,
                "buttons": [duty_btn, freq_btn, read_btn],
            }

        box.setLayout(grid)
        return box

    # ---------- PWM curves ----------
    def _build_curve_tab(self):
        page = QtWidgets.QWidget()
        row = QtWidgets.QHBoxLayout(page)

        for key, label, _ in PWM_DEVICES:
            default = PWM_CURVES.get(key, {})
            points = list(default.get("points", []))
            points += [(0, 1)] * (PWM_CURVE_POINTS - len(points))

            box = QtWidgets.QGroupBox(f"{label} Curve")
            grid = QtWidgets.QGridLayout()

            source = QtWidgets.QComboBox()
            for src, src_label, unit in CONTROL_SOURCES:
                source.addItem(f"{src_label} ({unit})", src)
            index = source.findData(default.get("source"))
            if index >= 0:
                source.setCurrentIndex(index)
            grid.addWidget(QtWidgets.QLabel("Input"), 0, 0)
            grid.addWidget(source, 0, 1, 1, 2)

            grid.addWidget(QtWidgets.QLabel("Point"), 1, 0)
            grid.addWidget(QtWidgets.QLabel("Input value"), 1, 1)
            grid.addWidget(QtWidgets.QLabel("Duty"), 1, 2)
            x_spins, duty_spins = [], []
            for i in range(PWM_CURVE_POINTS):
                x_spin = QtWidgets.QSpinBox()
                x_spin.setRange(-1000, 100000)
                x_spin.setValue(int(points[i][0]))
                duty_spin = QtWidgets.QSpinBox()
                duty_spin.setRange(1, 100)
                duty_spin.setSuffix(" %")
                duty_spin.setValue(int(points[i][1]))
                grid.addWidget(QtWidgets.QLabel(str(i + 1)), i + 2, 0)
                grid.addWidget(x_spin, i + 2, 1)
                grid.addWidget(duty_spin, i + 2, 2)
                x_spins.append(x_spin)
                duty_spins.append(duty_spin)

            apply_btn = QtWidgets.QPushButton("Apply Curve")
            apply_btn.clicked.connect(lambda _=False, k=key: self.apply_pwm_curve(k))
            state = QtWidgets.QLabel("Not applied")
            state.setWordWrap(True)

            preview = pg.PlotWidget()
            preview.setLabel('left', 'Duty', units='%')
            preview.setYRange(0, 100)
            line = preview.plot(pen=pg.mkPen(width=2), symbol='o')
            marker = preview.plot(pen=None, symbol='x', symbolSize=14)

            base = PWM_CURVE_POINTS + 2
            grid.addWidget(apply_btn, base, 0, 1, 3)
            grid.addWidget(state, base + 1, 0, 1, 3)
            grid.addWidget(preview, base + 2, 0, 1, 3)
            box.setLayout(grid)
            row.addWidget(box)

            self.curve_widgets[key] = {
                "source": source,
                "x": x_spins,
                "duty": duty_spins,
                "state": state,
                "preview": preview,
                "line": line,
                "marker": marker,
            }

        self.tabs.addTab(page, "PWM Curves")

    def apply_pwm_curve(self, key):
        """Take the curve from the PWM Curves tab. It is used whenever the mode is Curve."""
        widgets = self.curve_widgets[key]
        label = self.pwm_widgets[key]["label"]
        points = [
            (int(x.value()), int(d.value())) for x, d in zip(widgets["x"], widgets["duty"])
        ]
        source = widgets["source"].currentData()

        error = validate_curve(points)
        if error:
            widgets["state"].setText(f"Not applied: {error}.")
            self.log_status(f"{label} curve not applied: {error}.")
            return False

        self.pwm_curves[key] = {"source": source, "points": points}
        self.pwm_requested.pop(key, None)
        widgets["line"].setData([x for x, _ in points], [d for _, d in points])
        widgets["preview"].setLabel('bottom', SOURCE_LABELS[source], units=SOURCE_UNITS[source])
        self.refresh_curve_state(key)
        self.log_status(
            f"{label} curve applied: {SOURCE_LABELS[source]} -> "
            + ", ".join(f"{x} {SOURCE_UNITS[source]}: {d}%" for x, d in points)
        )
        return True

    def refresh_curve_state(self, key):
        if key not in self.pwm_curves:
            return
        active = self.pwm_modes[key] == "curve"
        self.curve_widgets[key]["state"].setText(
            "Applied and in control." if active else
            "Applied. Set this device's mode to Curve (below the plots) to use it."
        )

    def on_pwm_mode_changed(self, key):
        widgets = self.pwm_widgets[key]
        mode = widgets["mode"].currentData()
        if mode == self.pwm_modes[key]:
            return
        if mode == "curve" and key not in self.pwm_curves:
            self.log_status(f"{widgets['label']}: apply a valid curve in the PWM Curves tab first.")
            widgets["mode"].setCurrentIndex(0)
            return

        self.pwm_modes[key] = mode
        self.pwm_requested.pop(key, None)
        self.pwm_curve_faults.discard(key)
        widgets["duty_btn"].setEnabled(mode == "manual" and PWMModule is not None)
        if mode == "curve":
            source = self.pwm_curves[key]["source"]
            self.log_status(f"{widgets['label']}: curve control from {SOURCE_LABELS[source]}.")
        else:
            self.log_status(f"{widgets['label']}: manual control; duty stays at its last value.")
            self.curve_widgets[key]["marker"].setData([], [])
        self.refresh_curve_state(key)

    def run_pwm_curves(self, now):
        for key, label, _ in PWM_DEVICES:
            if self.pwm_modes[key] != "curve" or key not in self.pwm_workers:
                continue
            curve = self.pwm_curves[key]
            source = curve["source"]
            value = self.fresh_reading(source, now)

            if math.isnan(value):
                # No trustworthy reading: run at the curve's highest duty.
                duty = max(d for _, d in curve["points"])
                if key not in self.pwm_curve_faults:
                    self.pwm_curve_faults.add(key)
                    self.log_status(
                        f"{label}: no fresh reading from {SOURCE_LABELS[source]}; "
                        f"running at {duty}% (the curve's highest duty) until it returns."
                    )
                self.curve_widgets[key]["marker"].setData([], [])
            else:
                if key in self.pwm_curve_faults:
                    self.pwm_curve_faults.discard(key)
                    self.log_status(f"{label}: {SOURCE_LABELS[source]} is back; following the curve.")
                duty = curve_duty(curve["points"], value)
                self.curve_widgets[key]["marker"].setData([value], [duty])

            # Send whenever the curve's duty changes from the last one sent (commands
            # run in order, so the newest wins), and resend if the module still
            # hasn't confirmed it after PWM_CURVE_RETRY_S.
            confirmed = self.latest_data.get(f"{key}_pwm_duty")
            last = self.pwm_requested.get(key)
            if last is None:
                send = duty != confirmed
            else:
                send = duty != last[0] or (
                    duty != confirmed and now - last[1] >= PWM_CURVE_RETRY_S
                )
            if send:
                self.pwm_workers[key].request("duty", duty, quiet=True)
                self.pwm_requested[key] = (duty, now)

    def fresh_reading(self, key, now):
        """The latest value of key, or NaN if it is missing or too old."""
        # BMC readings arrive every IPMI_INTERVAL_S at best, so allow them more time.
        limit = max(STALE_AFTER_S, 3 * IPMI_INTERVAL_S) if "_ipmi_" in key else STALE_AFTER_S
        if now - self.updated_at.get(key, float("-inf")) > limit:
            return NAN
        try:
            return float(self.latest_data.get(key, NAN))
        except (TypeError, ValueError):
            return NAN

    # ---------- heaters ----------
    def _build_heater_box(self):
        box = QtWidgets.QGroupBox("Cartridge Heaters")
        grid = QtWidgets.QGridLayout()

        for column, (key, label, _) in enumerate(HEATERS):
            h = self.heaters[key]
            c = column * 2

            mode = QtWidgets.QComboBox()
            mode.addItem("Manual", "manual")
            mode.addItem("Automatic", "auto")
            mode.currentIndexChanged.connect(lambda _=0, k=key: self.on_heater_mode_changed(k))

            on_btn = QtWidgets.QPushButton("On")
            on_btn.clicked.connect(lambda _=False, k=key: self.set_heater_manual(k, True))
            off_btn = QtWidgets.QPushButton("Off")
            off_btn.clicked.connect(lambda _=False, k=key: self.set_heater_manual(k, False))

            sensor = QtWidgets.QComboBox()
            for rtd in RTD_KEYS:
                sensor.addItem(LABELS[rtd], rtd)
            index = sensor.findData(h["cfg"]["sensor"])
            if index >= 0:
                sensor.setCurrentIndex(index)

            setpoint = QtWidgets.QDoubleSpinBox()
            setpoint.setRange(0.0, HEATER_HIGH_LIMIT_C)
            setpoint.setDecimals(1)
            setpoint.setSingleStep(0.5)
            setpoint.setSuffix(" °C")
            setpoint.setValue(h["cfg"]["setpoint"])

            deadband = QtWidgets.QDoubleSpinBox()
            deadband.setRange(0.1, 20.0)
            deadband.setDecimals(1)
            deadband.setSingleStep(0.1)
            deadband.setSuffix(" °C")
            deadband.setValue(h["cfg"]["deadband"])

            apply_btn = QtWidgets.QPushButton("Apply Settings")
            apply_btn.clicked.connect(lambda _=False, k=key: self.apply_heater_settings(k))

            band = QtWidgets.QLabel(self._heater_band_text(key))
            state = QtWidgets.QLabel(f"{label} OFF")
            state.setWordWrap(True)

            title = QtWidgets.QLabel(label)
            title.setStyleSheet("font-weight: bold;")
            grid.addWidget(title, 0, c, 1, 2)
            grid.addWidget(QtWidgets.QLabel("Mode"), 1, c)
            grid.addWidget(mode, 1, c + 1)
            grid.addWidget(on_btn, 2, c)
            grid.addWidget(off_btn, 2, c + 1)
            grid.addWidget(QtWidgets.QLabel("Sensor"), 3, c)
            grid.addWidget(sensor, 3, c + 1)
            grid.addWidget(QtWidgets.QLabel("Setpoint"), 4, c)
            grid.addWidget(setpoint, 4, c + 1)
            grid.addWidget(QtWidgets.QLabel("Deadband"), 5, c)
            grid.addWidget(deadband, 5, c + 1)
            grid.addWidget(apply_btn, 6, c, 1, 2)
            grid.addWidget(band, 7, c, 1, 2)
            grid.addWidget(state, 8, c, 1, 2)

            h["widgets"] = {
                "mode": mode, "on": on_btn, "off": off_btn, "sensor": sensor,
                "setpoint": setpoint, "deadband": deadband, "apply": apply_btn,
                "band": band, "state": state,
            }

        box.setLayout(grid)
        return box

    def _heater_band_text(self, key):
        cfg = self.heaters[key]["cfg"]
        low = cfg["setpoint"] - cfg["deadband"] / 2
        high = cfg["setpoint"] + cfg["deadband"] / 2
        return (
            f"Auto: ON below {low:.2f} °C, OFF above {high:.2f} °C\n"
            f"Forced off at {HEATER_HIGH_LIMIT_C:g} °C or with no fresh reading"
        )

    def on_heater_mode_changed(self, key):
        h = self.heaters[key]
        new_mode = h["widgets"]["mode"].currentData()
        if new_mode == h["mode"]:
            return
        h["mode"] = new_mode
        h["manual_on"] = False  # every mode change starts from off
        h["widgets"]["on"].setEnabled(new_mode == "manual")
        h["widgets"]["off"].setEnabled(new_mode == "manual")
        if new_mode == "manual":
            self.log_status(f"{h['label']}: manual control (off until you press On).")
        else:
            band = self._heater_band_text(key).splitlines()[0][6:]
            self.log_status(f"{h['label']}: automatic control. {band}")
        self.run_heater(key, time.time())

    def set_heater_manual(self, key, on):
        h = self.heaters[key]
        if h["mode"] != "manual":
            self.log_status(
                f"{h['label']} is in automatic mode; switch it to Manual to turn it on or off by hand."
            )
            return
        h["manual_on"] = bool(on)
        self.log_status(f"{h['label']}: manual {'ON' if on else 'OFF'} requested.")
        self.run_heater(key, time.time())

    def apply_heater_settings(self, key):
        h = self.heaters[key]
        widgets = h["widgets"]
        sensor = widgets["sensor"].currentData()
        setpoint = round(float(widgets["setpoint"].value()), 1)
        deadband = round(float(widgets["deadband"].value()), 1)
        if deadband <= 0:
            self.log_status(f"{h['label']} settings not applied: the deadband must be above 0.")
            return
        if setpoint + deadband / 2 >= HEATER_HIGH_LIMIT_C:
            self.log_status(
                f"{h['label']} settings not applied: the OFF point ({setpoint + deadband / 2:.2f} °C) "
                f"must be below the {HEATER_HIGH_LIMIT_C:g} °C high limit."
            )
            return

        h["cfg"] = {"sensor": sensor, "setpoint": setpoint, "deadband": deadband}
        widgets["band"].setText(self._heater_band_text(key))
        self.log_status(
            f"{h['label']} settings applied: {LABELS[sensor]}, setpoint {setpoint:g} °C, "
            f"deadband {deadband:g} °C."
        )
        self.run_heater(key, time.time())

    def run_heaters(self, now):
        for key in self.heaters:
            self.run_heater(key, now)

    def run_heater(self, key, now):
        if self.heater_worker is None:
            return
        h = self.heaters[key]
        cfg = h["cfg"]
        sensor_label = LABELS[cfg["sensor"]]
        temp = self.fresh_reading(cfg["sensor"], now)
        on, reason = heater_decision(
            temp, h["mode"], h["manual_on"], h["cmd"],
            cfg["setpoint"], cfg["deadband"], HEATER_HIGH_LIMIT_C,
        )
        forced = reason not in ("manual", "auto")
        wanted_on = h["mode"] == "auto" or h["manual_on"]

        if forced and reason != h["reason"] and wanted_on:
            self.log_status(f"{h['label']} forced off: {sensor_label} {reason}.")
        if forced and h["mode"] == "manual" and h["manual_on"]:
            # Latch off in manual, so the heater doesn't come back on by itself.
            h["manual_on"] = False
            self.log_status(f"{h['label']} switched off. Press On to restart it.")
        if not forced and h["mode"] == "auto" and h["reason"] not in (None, "manual", "auto"):
            self.log_status(f"{h['label']}: {sensor_label} is reading normally; automatic control resumed.")

        h["reason"] = reason
        h["cmd"] = on
        # Send whenever the wanted state changes (the worker always applies the newest
        # request), and resend if the output still doesn't match after HEATER_RETRY_S.
        last_on, last_time = h["last_request"]
        unconfirmed = on != h["confirmed"] and now - last_time >= HEATER_RETRY_S
        if on != last_on or unconfirmed:
            self.heater_worker.request(h["index"], on)
            h["last_request"] = (on, now)
        self.update_heater_display(key, temp)

    def on_heater_output(self, states):
        now = time.time()
        for key, h in self.heaters.items():
            if h["index"] < len(states):
                h["confirmed"] = bool(states[h["index"]])
            self.update_heater_display(key, self.fresh_reading(h["cfg"]["sensor"], now))

    def update_heater_display(self, key, temp):
        h = self.heaters[key]
        on = h["confirmed"]
        state = "unknown" if on is None else ("ON" if on else "OFF")
        reading = "--" if math.isnan(temp) else f"{temp:.1f} °C"
        text = f"{h['label']} {state} ({h['mode']}) | {LABELS[h['cfg']['sensor']]}: {reading}"
        if h["reason"] not in (None, "manual", "auto"):
            text += f"\nForced off: sensor {h['reason']}"
        label = h["widgets"]["state"]
        label.setText(text)
        color = "#c62828" if on else "#444444"
        label.setStyleSheet(
            f"font-weight: bold; color: white; background-color: {color}; "
            "padding: 4px; border-radius: 4px;"
        )

    def _pwm_worker(self, key):
        worker = self.pwm_workers.get(key)
        if worker is None:
            self.log_status(f"{self.pwm_widgets[key]['label']}: PWM control is not available.")
        return worker

    def set_pwm_duty(self, key):
        if self.pwm_modes[key] != "manual":
            self.log_status(
                f"{self.pwm_widgets[key]['label']} is under curve control; "
                "switch its mode to Manual to set the duty by hand."
            )
            return
        worker = self._pwm_worker(key)
        if worker is not None:
            worker.request("duty", int(self.pwm_widgets[key]["duty"].value()))

    def set_pwm_freq(self, key):
        worker = self._pwm_worker(key)
        if worker is not None:
            worker.request("freq", int(self.pwm_widgets[key]["freq"].value()))

    def read_pwm(self, key):
        worker = self._pwm_worker(key)
        if worker is not None:
            worker.request("read")

    def on_pwm_settings(self, key, values):
        widgets = self.pwm_widgets[key]
        if "duty" in values:
            self.latest_data[f"{key}_pwm_duty"] = values["duty"]
            widgets["duty"].setValue(int(values["duty"]))
        if "freq" in values:
            self.latest_data[f"{key}_pwm_freq"] = values["freq"]
            widgets["freq"].setValue(int(round(values["freq"])))

        duty = self.latest_data.get(f"{key}_pwm_duty", NAN)
        freq = self.latest_data.get(f"{key}_pwm_freq", NAN)
        duty_text = "?" if math.isnan(duty) else f"{duty:g}%"
        freq_text = "?" if math.isnan(freq) else format_hz(freq)
        widgets["state"].setText(f"{duty_text} @ {freq_text}")

    # ---------- logging ----------
    def _build_logger(self):
        # Server temperatures first, then CDU/RDHX temperatures, DAQ signals,
        # power, PWM settings and the stress state.
        self.csv_schema = []

        for s in range(1, NUM_SERVERS + 1):
            cpus = range(1, CPUS_PER_SERVER + 1)
            self.csv_schema.append((f"s{s}_cpu_avg", f"s{s}_cpu_avg (C)"))
            self.csv_schema += [(f"s{s}_cpu{c}_temp", f"s{s}_cpu{c}_temp (C)") for c in cpus]
            self.csv_schema += [
                (f"s{s}_nvme_1", f"s{s}_nvme_1 (C)"),
                (f"s{s}_nvme_2", f"s{s}_nvme_2 (C)"),
            ]
            self.csv_schema += [
                (f"s{s}_dimm{n}_temp", f"s{s}_dimm{n}_temp (C)")
                for n in range(1, len(DIMM_MARGIN_SENSORS) + 1)
            ]
            for key in SERVER_RTDS[s]:
                self.csv_schema.append((key, f"{key} (C)"))
            self.csv_schema += [(f"s{s}_cpu{c}_mhz", f"s{s}_cpu{c}_mhz (MHz)") for c in cpus]
            self.csv_schema += [(f"s{s}_cpu{c}_busy_pct", f"s{s}_cpu{c}_busy_pct (%)") for c in cpus]
            self.csv_schema += [
                (f"s{s}_cpu{c}_{kind}_pwr", f"s{s}_cpu{c}_{kind}_pwr (W)") for c in cpus for kind in ("pkg", "dram")
            ]

        server_rtds = {key for keys in SERVER_RTDS.values() for key in keys}
        for key in RTD_KEYS:
            if key not in server_rtds:
                self.csv_schema.append((key, f"{key} (C)"))

        for key in SIGNAL_KEYS:
            self.csv_schema += [
                (key, f"{key} ({SIGNAL_SCALES[key]['unit']})"),
                (f"{key}_raw", f"{key}_raw ({RAW_UNITS[DAQ_KINDS[key]]})"),
            ]

        self.csv_schema += list(METRIC_LOG_KEYS)
        for s in range(1, NUM_SERVERS + 1):
            self.csv_schema += [
                (f"s{s}_psu_1", f"s{s}_psu_1 (W)"),
                (f"s{s}_psu_2", f"s{s}_psu_2 (W)"),
            ]
            for n in range(1, PICO_OUTPUTS + 1):
                key = f"s{s}_pico_pwr_{n}"
                self.csv_schema.append((key, f"{key} (W)"))

        for key in CDU_PICO_KEYS:
            self.csv_schema.append((key, f"{key} (W)"))

        for key, _, _ in PWM_DEVICES:
            self.csv_schema += [
                (f"{key}_pwm_duty", f"{key}_pwm_duty (%)"),
                (f"{key}_pwm_freq", f"{key}_pwm_freq (Hz)"),
                (f"{key}_pwm_mode", f"{key}_pwm_mode"),
            ]

        # _cmd is what control wants; _on is what was written to the heater's line.
        for key, _, _ in HEATERS:
            self.csv_schema += [
                (f"{key}_cmd", f"{key}_cmd (0/1)"),
                (f"{key}_on", f"{key}_on (0/1)"),
                (f"{key}_mode", f"{key}_mode"),
                (f"{key}_sensor", f"{key}_sensor"),
                (f"{key}_setpoint", f"{key}_setpoint (C)"),
                (f"{key}_deadband", f"{key}_deadband (C)"),
            ]

        # 1 = that server link is connected, 0 = down (its readings log nan meanwhile).
        for s in range(1, NUM_SERVERS + 1):
            self.csv_schema += [
                (f"s{s}_link_sensors", f"s{s}_link_sensors (0/1)"),
                (f"s{s}_link_bmc", f"s{s}_link_bmc (0/1)"),
            ]

        for key, _, _, _, _ in SAFETY_LOOPS:
            self.csv_schema += [
                (f"safety_{key}_tripped", f"safety_{key}_tripped (0/1)"),
                (f"safety_{key}_limit", f"safety_{key}_limit (C)"),
            ]

        # The DIMM limit the dimmN_temp columns were calculated with.
        self.csv_schema.append(("dimm_max_temp_assumed", "dimm_max_temp_assumed (C)"))

        # BMC sensors, per server, after everything else so existing columns keep their order.
        for s in range(1, NUM_SERVERS + 1):
            for name, unit in IPMI_SENSORS:
                key = f"s{s}_{ipmi_key(name)}"
                self.csv_schema.append((key, f"{key} ({unit})"))

        self.csv_schema += [
            ("stress_active", "stress_active"),
            ("stress_mode", "stress_mode"),
            ("stress_step", "stress_step"),
            ("stress_duration_s", "stress_duration_s"),
            ("stress_cpu_load", "stress_cpu_load"),
            ("stress_memory_workers", "stress_memory_workers"),
            ("stress_memory_GB_per_worker", "stress_memory_GB_per_worker"),
        ]

        self.csv_header = ["Timestamp", "Elapsed_s"] + [
            label for key, label in self.csv_schema
        ]

        for key, label in self.csv_schema:
            self.latest_data.setdefault(key, NAN)

        self.logger = LoggerWorker(LOG_NAME, self.csv_header)
        self.logger.status.connect(self.log_status)
        # Every status message also goes to <log name>_events.log next to the CSV.
        self.events_path = os.path.splitext(self.logger.filename)[0] + "_events.log"
        self._write_events(self._pending_events)
        self._pending_events = []
        self.log_status(f"Logging to {os.path.abspath(self.logger.filename)}")
        self.log_status(f"Status messages also saved to {os.path.abspath(self.events_path)}")
        self.logger.start()

    # ---------- workers ----------
    def _start_pico(self, label, port, keys):
        if port is None:
            self.log_status(f"Pico {label}: no COM port configured; skipping.")
            return

        pico = PicoPowerWorker(label, port, keys)
        pico.data_ready.connect(self.update_latest)
        pico.status.connect(self.log_status)
        pico.start()
        self.workers.append(pico)

    def _start_pwm(self):
        if PWMModule is None:
            folder = os.path.dirname(os.path.abspath(__file__))
            self.log_status(
                f"PWM control disabled: could not load the PWM code ({PWM_IMPORT_ERROR}). "
                f"Put pwm_uart.py in {folder}"
            )
            for widgets in self.pwm_widgets.values():
                for button in widgets["buttons"]:
                    button.setEnabled(False)
                widgets["mode"].setEnabled(False)
                widgets["state"].setText("pwm_uart.py not found")
            return

        for key, label, port in PWM_DEVICES:
            worker = PWMWorker(key, label, port)
            worker.settings.connect(self.on_pwm_settings)
            worker.status.connect(self.log_status)
            worker.start()
            self.workers.append(worker)
            self.pwm_workers[key] = worker

    def _start_workers(self):
        for idx, conf in enumerate(SERVER_CONFIGS):
            cpu = CPUWorker(idx, conf)
            cpu.data_ready.connect(self.update_cpu)
            cpu.status.connect(self.log_status)
            cpu.link.connect(self.on_link)
            cpu.start()
            self.workers.append(cpu)
            self.server_links.append(cpu)

            ipmi = IPMIWorker(idx, conf, conf.get('password', ''))
            ipmi.data_ready.connect(self.update_ipmi)
            ipmi.status.connect(self.log_status)
            ipmi.link.connect(self.on_link)
            ipmi.start()
            self.workers.append(ipmi)
            self.server_links.append(ipmi)

            s = idx + 1
            keys = [f"s{s}_pico_pwr_{n}" for n in range(1, PICO_OUTPUTS + 1)]
            self._start_pico(f"Server {s}", PICO_PORTS.get(s), keys)

        self._start_pico("CDU", CDU_PICO_PORT, CDU_PICO_KEYS)

        daq = DAQWorker()
        daq.data_ready.connect(self.update_daq)
        daq.status.connect(self.log_status)
        daq.start()
        self.workers.append(daq)

        self.stress_stopper = StressStopWorker()
        self.stress_stopper.status.connect(self.log_status)
        self.stress_stopper.start()
        self.workers.append(self.stress_stopper)

        self.heater_worker = HeaterWorker(HEATER_TASK_NAME, len(HEATERS))
        self.heater_worker.output.connect(self.on_heater_output)
        self.heater_worker.status.connect(self.log_status)
        self.heater_worker.start()
        self.workers.append(self.heater_worker)

        self._start_pwm()

    def log_status(self, message):
        now = datetime.now()
        self.status_box.append(f"[{now.strftime('%H:%M:%S')}] {message}")
        line = f"{now.strftime('%Y-%m-%d %H:%M:%S')} {message}\n"
        if self.events_path is None:
            self._pending_events.append(line)
        else:
            self._write_events([line])

    def _write_events(self, lines):
        try:
            with open(self.events_path, "a", encoding="utf-8") as f:
                f.writelines(lines)
        except Exception as exc:
            print(f"Events file error: {exc}")

    def on_link(self, server, link, up, detail):
        self.link_state[(server, link)] = bool(up)
        self.update_link_label()

    def update_link_label(self):
        parts = []
        for s in range(1, NUM_SERVERS + 1):
            bits = []
            for link, name in (("sensors", "CPU/NVMe"), ("bmc", "BMC")):
                up = self.link_state.get((s, link))
                if up is None:
                    color, word = "#888888", "connecting"
                elif up:
                    color, word = "#2e7d32", "OK"
                else:
                    color, word = "#c62828", "DOWN"
                bits.append(f"<span style='color:{color}'>{name} {word}</span>")
            parts.append(f"<b>S{s}</b> " + " ".join(bits))
        self.link_lbl.setText("Server links: " + " &nbsp;|&nbsp; ".join(parts))

    def reconnect_all(self):
        self.log_status("Reconnecting every server's CPU/NVMe and BMC link; the stress test carries on.")
        for worker in self.server_links:
            worker.request_reconnect()

    def logged_value(self, key, now):
        """A reading for the plots and CSV: nan once it's stale, never an old value."""
        if key in self.updated_at:
            return self.fresh_reading(key, now)
        return self.latest_data.get(key, NAN)

    def _store(self, data):
        """Save readings and when they arrived (for the freshness checks)."""
        now = time.time()
        self.latest_data.update(data)
        for key in data:
            self.updated_at[key] = now

    def update_cpu(self, idx, data):
        s = idx + 1
        self._store({f"s{s}_{key}": value for key, value in data.items()})

    def update_ipmi(self, idx, data):
        s = idx + 1
        self._store({f"s{s}_{key}": value for key, value in data.items()})

    def update_latest(self, data):
        self._store(data)

    def update_daq(self, data):
        self._store(data)
        ambient = data.get("ambient_temp", NAN)
        if not math.isnan(ambient):
            self.ambient_lbl.setText(f"Ambient In: {ambient:.2f} °C")
        else:
            self.ambient_lbl.setText("Ambient In: -- °C")

    def tick(self):
        if not self.running:
            return

        now = time.time()
        self.run_pwm_curves(now)
        self.run_heaters(now)
        self.run_safety(now)
        for key, loop in self.safety.items():
            self.latest_data[f"safety_{key}_tripped"] = int(loop["tripped"])
            self.latest_data[f"safety_{key}_limit"] = loop["limit"]
        for key, _, _ in PWM_DEVICES:
            self.latest_data[f"{key}_pwm_mode"] = self.pwm_modes[key]
        for key, h in self.heaters.items():
            self.latest_data.update({
                f"{key}_cmd": int(h["cmd"]),
                f"{key}_on": NAN if h["confirmed"] is None else int(h["confirmed"]),
                f"{key}_mode": h["mode"],
                f"{key}_sensor": h["cfg"]["sensor"],
                f"{key}_setpoint": h["cfg"]["setpoint"],
                f"{key}_deadband": h["cfg"]["deadband"],
            })
        self.latest_data["dimm_max_temp_assumed"] = DIMM_MAX_TEMP_C
        for (s, link), up in self.link_state.items():
            self.latest_data[f"s{s}_link_{link}"] = int(up)

        metrics = compute_metrics(lambda key: self.logged_value(key, now), self.link_state)
        if self.last_metrics_time is not None:
            self.savings_tracker.add(now, now - self.last_metrics_time,
                                     {k: v["now_w"] for k, v in metrics["savings"].items()})
        self.last_metrics_time = now
        for key, values in metrics["savings"].items():
            values["kwh_24h"], values["kwh_year"], values["hours"] = self.savings_tracker.totals(key)
            metrics["log"][f"{key}_kwh_saved_24h"] = values["kwh_24h"]
            metrics["log"][f"{key}_kwh_saved_annual"] = values["kwh_year"]
        self.latest_data.update(metrics["log"])
        self.update_metrics_tab(metrics)

        elapsed = now - self.start_time
        self.times = np.roll(self.times, -1)
        self.times[-1] = elapsed

        for key, curve in self.curves.items():
            self.buffers[key] = np.roll(self.buffers[key], -1)
            self.buffers[key][-1] = self.logged_value(key, now)
            curve.setData(self.times, self.buffers[key])

        for plot in self.plots:
            plot.setXRange(max(0, elapsed - 300), elapsed, padding=0)
        for key, value in self.current_stress.items():
            self.latest_data[key] = value

        if not self.log_due(elapsed):
            return

        log_row = [
            datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
            round(elapsed, 2),
        ]

        # Follow the header order.
        for key, label in self.csv_schema:
            log_row.append(self.logged_value(key, now))

        self.logger.add(log_row)

    def log_due(self, elapsed):
        """
        True once per LOG_INTERVAL_S: the first tick in each slot (0-5 s, 5-10 s,
        ...) is logged. Slots are fixed to the start time, so rows don't drift.
        """
        if LOG_INTERVAL_S <= 0:
            return True
        slot = int(elapsed // LOG_INTERVAL_S)
        if slot == self.last_log_slot:
            return False
        self.last_log_slot = slot
        return True

    # ---------- liquid outlet safety ----------
    def tripped_servers(self):
        return {s for loop in self.safety.values() if loop["tripped"] for s in loop["servers"]}

    def _send_tripped_servers(self):
        stopper = getattr(self, "stress_stopper", None)
        if stopper is not None:
            stopper.set_servers(self.tripped_servers())

    def run_safety(self, now):
        for key, loop in self.safety.items():
            temp = self.fresh_reading(loop["sensor"], now)
            missing = math.isnan(temp) and self.stress_active
            if not missing:
                loop["missing_since"] = None
            elif loop["missing_since"] is None:
                loop["missing_since"] = now
            if not loop["tripped"]:
                if not math.isnan(temp) and temp >= loop["limit"]:
                    self.trip_safety(key, f"{loop['label']} {temp:.1f} °C reached the {loop['limit']:g} °C limit")
                elif missing and now - loop["missing_since"] >= SAFETY_MISSING_S:
                    self.trip_safety(
                        key, f"{loop['label']} has had no fresh reading for {SAFETY_MISSING_S:g} s during a stress test"
                    )
            self.update_safety_display(key, temp)

    def trip_safety(self, key, reason):
        loop = self.safety[key]
        loop["tripped"] = True
        loop["reason"] = reason
        servers = " and ".join(str(s) for s in loop["servers"])
        self.log_status(
            f"SAFETY TRIP: {reason}. Servers {servers} set to idle (stress-ng stopped) "
            "until you press Reset."
        )
        self._send_tripped_servers()

    def apply_safety_limit(self, key):
        loop = self.safety[key]
        loop["limit"] = round(float(loop["widgets"]["limit"].value()), 1)
        self.log_status(f"{loop['label']} safety limit set to {loop['limit']:g} °C.")
        self.run_safety(time.time())

    def reset_safety(self, key):
        loop = self.safety[key]
        if not loop["tripped"]:
            return
        temp = self.fresh_reading(loop["sensor"], time.time())
        if math.isnan(temp) or temp >= loop["limit"]:
            reading = "no fresh reading" if math.isnan(temp) else f"{temp:.1f} °C"
            self.log_status(
                f"{loop['label']} safety not reset: it must read below {loop['limit']:g} °C "
                f"(now {reading})."
            )
            return
        loop["tripped"] = False
        loop["reason"] = None
        self._send_tripped_servers()
        servers = " and ".join(str(s) for s in loop["servers"])
        self.log_status(
            f"{loop['label']} safety reset. Servers {servers} rejoin at the next stress step."
        )
        self.update_safety_display(key, temp)

    def update_safety_display(self, key, temp):
        loop = self.safety[key]
        servers = "/".join(f"S{s}" for s in loop["servers"])
        reading = "--" if math.isnan(temp) else f"{temp:.1f} °C"
        if loop["tripped"]:
            text = f"TRIPPED: {servers} idle. {loop['reason']}."
            style = "color: white; background-color: #c62828; font-weight: bold; padding: 3px;"
        else:
            text = f"{servers} OK | {loop['label']}: {reading} (limit {loop['limit']:g} °C)"
            style = "color: #1b5e20; padding: 3px;"
        loop["widgets"]["state"].setText(text)
        loop["widgets"]["state"].setStyleSheet(style)

    # ---------- stress ----------
    def on_stress_mode_changed(self):
        new_mode = "manual" if self.manual_radio.isChecked() else "auto"
        if new_mode == self.stress_mode:
            return

        if self.stress_active:
            self.log_status(f"Switching to {new_mode}; stopping active {self.stress_mode} stress first.")
            self.stop_active_stress()

        self.stress_mode = new_mode
        self.update_stress_controls()

    def update_stress_controls(self):
        is_manual = self.manual_radio.isChecked()
        self.manual_duration.setEnabled(is_manual and not self.stress_active)
        self.manual_cpu.setEnabled(is_manual and not self.stress_active)
        self.manual_vm.setEnabled(is_manual and not self.stress_active)
        self.manual_mem.setEnabled(is_manual and not self.stress_active)
        self.select_csv_btn.setEnabled((not is_manual) and not self.stress_active)
        self.start_step.setEnabled((not is_manual) and not self.stress_active)
        self.start_stress_btn.setEnabled(not self.stress_active)
        self.stop_stress_btn.setEnabled(self.stress_active)

    def select_stress_csv(self):
        path, _ = QtWidgets.QFileDialog.getOpenFileName(
            self,
            "Select Stress CSV",
            "",
            "CSV Files (*.csv);;All Files (*)"
        )
        if not path:
            return
        self.selected_stress_csv = path
        self.csv_path_lbl.setText(path)
        self.log_status(f"Selected stress CSV: {path}")

    def start_selected_stress(self):
        if self.stress_active:
            self.log_status("A stress test is already running. Stop it before starting another.")
            return

        if self.manual_radio.isChecked():
            self.start_manual_stress()
        else:
            self.start_csv_stress_from_beginning()

    def start_manual_stress(self):
        duration = int(self.manual_duration.value())
        cpu_load = int(self.manual_cpu.value())
        vm_workers = int(self.manual_vm.value())
        mem_gb = float(self.manual_mem.value())
        row = {
            'duration_s': duration,
            'cpu_load': cpu_load,
            'memory_workers': vm_workers,
            'memory_GB_per_worker': mem_gb,
        }
        self.start_stress_thread("manual", [row])

    def start_csv_stress_from_beginning(self):
        if not self.selected_stress_csv:
            self.select_stress_csv()
            if not self.selected_stress_csv:
                self.log_status("No automatic stress CSV selected.")
                return

        try:
            rows = self.load_stress_csv(self.selected_stress_csv)
        except Exception as exc:
            self.log_status(f"Could not load stress CSV: {exc}")
            return

        first = int(self.start_step.value())
        if first > len(rows):
            self.log_status(f"Can't start at step {first}: the CSV only has {len(rows)} steps.")
            return
        if first > 1:
            self.log_status(f"Starting the CSV at step {first} of {len(rows)} (skipping steps 1-{first - 1}).")
        self.start_stress_thread("auto", rows[first - 1:], first_step=first, total_steps=len(rows))

    def start_stress_thread(self, mode, rows, first_step=1, total_steps=None):
        with self.stress_lock:
            if self.stress_active:
                self.log_status("A stress test is already running.")
                return
            self.stress_active = True
            self.stress_stop_event.clear()
            self.stress_mode = mode
            self.current_stress.update({
                "stress_active": 1,
                "stress_mode": mode,
                "stress_step": 0,
                "stress_duration_s": 0,
                "stress_cpu_load": 0,
                "stress_memory_workers": 0,
                "stress_memory_GB_per_worker": 0,
            })
            self.update_stress_controls()

        threading.Thread(
            target=self.stress_sequence, args=(mode, rows, first_step, total_steps), daemon=True
        ).start()

    def stress_sequence(self, mode, rows, first_step=1, total_steps=None):
        try:
            total_steps = total_steps or (first_step - 1 + len(rows))
            for step_idx, row in enumerate(rows, start=first_step):
                if self.stress_stop_event.is_set():
                    self.stress_log.emit(f"{mode.capitalize()} stress stopped before step {step_idx}.")
                    break

                duration = int(float(row['duration_s']))
                cpu_load = int(float(row['cpu_load']))
                vm_workers = int(float(row['memory_workers']))
                mem_gb = float(row['memory_GB_per_worker'])

                cmd = f"stress-ng --cpu 0 --cpu-load {cpu_load} "

                if vm_workers > 0 and mem_gb > 0:
                    cmd += f"--vm {vm_workers} --vm-bytes {mem_gb}G "

                cmd += f"--timeout {duration}s"

                self.current_stress.update({
                    "stress_active": 1,
                    "stress_mode": mode,
                    "stress_step": step_idx,
                    "stress_duration_s": duration,
                    "stress_cpu_load": cpu_load,
                    "stress_memory_workers": vm_workers,
                    "stress_memory_GB_per_worker": mem_gb,
                })

                self.stress_log.emit(f"{mode.capitalize()} stress step {step_idx}/{total_steps}: {cmd}")
                # Servers on a tripped liquid loop stay idle.
                tripped = self.tripped_servers()
                if tripped:
                    self.stress_log.emit(
                        f"Step {step_idx}: servers {', '.join(map(str, sorted(tripped)))} "
                        "left idle (liquid outlet safety tripped)."
                    )
                targets = [s for s in range(1, len(SERVER_CONFIGS) + 1) if s not in tripped]
                self.launch_stress(step_idx, targets, cmd)

                # Wait in small chunks so Stop/Switch responds quickly.
                end_time = time.time() + duration
                while time.time() < end_time:
                    if self.stress_stop_event.is_set():
                        self.kill_remote_stress()
                        break
                    time.sleep(0.25)

                if self.stress_stop_event.is_set():
                    break

            if not self.stress_stop_event.is_set():
                self.stress_log.emit(f"{mode.capitalize()} stress complete.")
        except Exception as exc:
            self.stress_log.emit(f"{mode.capitalize()} stress error: {exc}")
            self.kill_remote_stress()
        finally:
            self.current_stress.update({
                "stress_active": 0,
                "stress_mode": "idle",
                "stress_step": 0,
                "stress_duration_s": 0,
                "stress_cpu_load": 0,
                "stress_memory_workers": 0,
                "stress_memory_GB_per_worker": 0,
            })
            with self.stress_lock:
                self.stress_active = False
            self.stress_state_changed.emit()

    def launch_stress(self, step_idx, servers, cmd):
        """
        Start this step's stress-ng on each server, detached from the SSH session,
        so a dropped connection can't stop it; it ends by its own --timeout. An
        unreachable server is retried, then sits the step out while the test carries
        on with the others. Returns the servers it started on.
        """
        launch = (
            "pkill -f '^stress-ng' ; "
            f"setsid nohup {cmd} > /dev/null 2>&1 < /dev/null & "
            "sleep 1; pgrep -f '^stress-ng' > /dev/null && echo STRESS_RUNNING || echo STRESS_NOT_RUNNING"
        )
        clients, failed = {}, {}
        for attempt in range(STRESS_CONNECT_TRIES):
            for server in servers:
                if server in clients:
                    continue
                client = paramiko.SSHClient()
                client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
                try:
                    client.connect(**SERVER_CONFIGS[server - 1], timeout=10, banner_timeout=30, auth_timeout=30)
                    clients[server] = client
                    failed.pop(server, None)
                except Exception as exc:
                    client.close()
                    failed[server] = describe_ssh_error(exc)
            if not failed or attempt == STRESS_CONNECT_TRIES - 1:
                break
            self.stress_log.emit(
                f"Step {step_idx}: can't reach server(s) {', '.join(map(str, sorted(failed)))} yet; "
                f"retrying in {STRESS_CONNECT_RETRY_S} s."
            )
            if self.stress_stop_event.wait(STRESS_CONNECT_RETRY_S):
                break

        started = []
        try:
            outputs = {}
            for server, client in clients.items():
                try:
                    _, stdout, _ = client.exec_command(launch, timeout=20)
                    outputs[server] = stdout
                except Exception as exc:
                    failed[server] = describe_ssh_error(exc)
            for server, stdout in outputs.items():
                try:
                    text = stdout.read().decode(errors="replace")
                except Exception as exc:
                    failed[server] = describe_ssh_error(exc)
                    continue
                if "STRESS_RUNNING" in text:
                    started.append(server)
                else:
                    failed[server] = "stress-ng didn't start (is it installed?)"
        finally:
            for client in clients.values():
                try:
                    client.close()
                except Exception:
                    pass

        if failed:
            details = "; ".join(f"server {s}: {reason}" for s, reason in sorted(failed.items()))
            self.stress_log.emit(
                f"Step {step_idx}: NOT started on server(s) {', '.join(map(str, sorted(failed)))} "
                f"({details}). They sit this step out; the test carries on."
            )
        return sorted(started)

    def stop_active_stress(self):
        if not self.stress_active:
            return
        self.log_status("Stopping active stress test...")
        # The stress thread sees this event and kills stress-ng on every server. Doing it
        # here would freeze the GUI for as long as any of the six servers takes to respond.
        self.stress_stop_event.set()
        self.update_stress_controls()

    def kill_remote_stress(self):
        for conf in SERVER_CONFIGS:
            try:
                c = paramiko.SSHClient()
                c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
                c.connect(**conf, timeout=5)
                _, stdout, _ = c.exec_command("pkill -f stress-ng")
                stdout.channel.recv_exit_status()
                c.close()
            except Exception as exc:
                self.stress_log.emit(f"Could not stop stress-ng on {conf.get('hostname')}: {exc}")

    def load_stress_csv(self, path):
        """
        Accepts either of these forms:

        With header:
            duration_s,cpu_load,memory_workers,memory_GB_per_worker
            60,50,2,4

        Without header:
            60,50,2,4
            120,80,4,8
        """
        rows = []
        with open(path, 'r', newline='', encoding='utf-8-sig') as f:
            first_line = f.readline()
            f.seek(0)

            has_header = (
                "duration" in first_line.lower()
                or "cpu" in first_line.lower()
            )

            if has_header:
                reader = csv.DictReader(f)
                for raw in reader:
                    normalized = {k.strip(): v for k, v in raw.items() if k is not None}
                    rows.append(self.normalize_stress_row(normalized))
            else:
                reader = csv.reader(f)
                for raw in reader:
                    if not raw or all(not x.strip() for x in raw):
                        continue
                    if len(raw) < 4:
                        raise ValueError(f"Stress CSV row has fewer than 4 columns: {raw}")
                    rows.append({
                        'duration_s': raw[0].strip(),
                        'cpu_load': raw[1].strip(),
                        'memory_workers': raw[2].strip(),
                        'memory_GB_per_worker': raw[3].strip(),
                    })

        if not rows:
            raise ValueError("Stress CSV contained no test rows.")

        return rows

    def normalize_stress_row(self, row):
        aliases = {
            'duration_s': ['duration_s', 'duration', 'duration of test in seconds', 'seconds'],
            'cpu_load': ['cpu_load', 'cpu load', 'load'],
            'memory_workers': ['memory_workers', 'memory workers', 'vm_workers', 'vm'],
            'memory_GB_per_worker': [
                'memory_GB_per_worker',
                'memory_gb_per_worker',
                'memory gigabyte per worker',
                'memory gigavte per worker',
                'mem_gb',
                'vm_bytes_gb'
            ],
        }

        lowered = {str(k).strip().lower(): v for k, v in row.items()}
        out = {}
        for canonical, names in aliases.items():
            for name in names:
                if name.lower() in lowered:
                    out[canonical] = lowered[name.lower()]
                    break
            if canonical not in out:
                raise ValueError(f"Missing stress CSV column: {canonical}")
        return out

    def stop_monitoring(self):
        self.running = False
        self.timer.stop()
        for worker in self.workers:
            worker.running = False
        self.logger.running = False
        self.close()

    def closeEvent(self, event):
        self.running = False
        for worker in self.workers:
            worker.running = False
        self.logger.running = False
        for worker in self.workers:
            worker.wait(3000)
        self.logger.wait(3000)
        event.accept()


if __name__ == '__main__':
    if len(sys.argv) > 1:
        LOG_NAME = sys.argv[1]  # e.g. python six_server_dashboard.py test005
    app = QtWidgets.QApplication(sys.argv)
    w = Dashboard()
    w.show()
    sys.exit(app.exec_())
