# Datacenter Liquid Cooling Test Bench: Data Acquisition and Control

Open-source software for a six-server laboratory test bench that compares three
ways of cooling the same 1U server under the same workload:

| Configuration | Servers | Cooling |
|---|---|---|
| Air-cooled (baseline) | S1, S2 | Stock heat sinks and server fans |
| Direct-to-chip liquid cooling (DLC) | S3, S4 | CPU cold plates on coolant loop CDU 1, server fans for everything else |
| DLC + rear-door heat exchanger (RDHX) | S5, S6 | Same cold plates on CDU 2, plus a liquid-cooled RDHX on the server exhaust |

The software was developed for CalNEXT project ET25SWE0051, *Datacenter Liquid
Cooling Lab Evaluation*, at the UC Davis Western Cooling Efficiency Center. It is
one Python program with a PyQt5 interface. The program:

- reads every sensor once per second (NI DAQ, Pico power monitors, server
  operating systems and BMCs over SSH),
- plots every channel live,
- runs the stress-test profile on all six servers at once,
- controls the pumps, RDHX fans, and cartridge heaters,
- trips a liquid-outlet temperature safety, and
- writes one CSV row every 5 seconds to a daily log.

The hardware here is specific to this bench, but the software is written so each
part can be changed in one place: the server count, sensor lists, NI MAX task
names, COM ports, and signal scaling are all set in the `CONFIG` section at the
top of the dashboard.

---

## Repository layout

```
dashboard/
  six_server_dashboard.py   Data acquisition, control, safety, logging, and live plots
  pwm_uart.py               Driver and command-line tool for the UART PWM signal generators
  servers.example.json      Template for the server login file (copy to servers.json)
firmware/
  pico_power/main.py        MicroPython firmware for the Raspberry Pi Pico power monitors
tools/
  read_power.py             Stand-alone reader for one Pico (bench checks and wiring tests)
  steady_state.py           Averages the last 15 minutes of each stress step in a log
server_scripts/
  server_check.sh           Read-only idle diagnostic for one server (run with sudo)
  dimm_limit_check.sh       Finds the DIMM part numbers and BMC thermal thresholds
profiles/
  cpu_memory_sweep_66step.csv   Full CPU and memory load profile (66 steps, mostly one hour)
  quick_check.csv               Five 5-minute steps for checking a new setup
docs/
  hardware.md               Equipment, sensors, and channel order
  setup.md                  Step-by-step setup: servers, NI MAX, Picos, PWM modules, dashboard
  test_procedure.md         Coolant commissioning, running a test, and analyzing it
  data_log.md               Every column in the CSV log and how derived values are calculated
requirements.txt            Python packages for the dashboard PC
```

---

## How it works

```
                 ┌──────────────────────────── Dashboard PC (Windows) ────────────────────────────┐
                 │  six_server_dashboard.py                                                        │
                 │   ├─ NI-DAQ thread ........ RTDs, pressure (0-10 V), DP and flow (4-20 mA)    │
                 │   ├─ Pico threads (x7) .... server fan power; pump and RDHX fan power         │
                 │   ├─ SSH threads (x2/server) lm-sensors, CPU clock, RAPL power, CPU busy %;   │
                 │   │                          BMC sensors through ipmitool                      │
                 │   ├─ PWM thread ........... pump and RDHX fan duty (manual or curve)          │
                 │   ├─ Heater thread ........ cartridge heaters (NI digital outputs)             │
                 │   ├─ Safety thread ........ stops stress on a loop over its outlet limit       │
                 │   ├─ Stress thread ........ stress-ng on every server, step by step            │
                 │   └─ Logger thread ........ daily CSV + events log                             │
                 └─────────────────────────────────────────────────────────────────────────────────┘
                        │ USB                   │ USB-serial            │ Ethernet (SSH)
             NI DAQ + NI MAX tasks      7 Picos, 3 PWM modules      6 servers (Ubuntu)
```

- **Readers.** Each data source has its own background thread that reads on its
  own schedule and stores the latest time-stamped value. A slow or failed source
  never holds up the others.
- **Missing data.** A reading older than 10 s counts as missing and is logged as
  `nan`, never as the last good value. Dropped SSH links reconnect automatically
  with back-off.
- **Display and control.** The GUI timer runs every second. It updates the plots
  and the Key Metrics tab, and runs the PWM curves, heater control, and safety
  checks.
- **Logging.** Every 5 s (`LOG_INTERVAL_S`) a snapshot of the latest readings is
  written as one CSV row. A new file starts at midnight. If the file is locked
  (for example, open in Excel), rows are held in memory and written once it is
  free.
- **Stress tests.** Each step of a profile CSV starts the same `stress-ng`
  command on every server over SSH:

  ```
  stress-ng --cpu 0 --cpu-load <cpu_load> --vm <memory_workers> --vm-bytes <GB>G --timeout <duration_s>s
  ```

  `--cpu 0` starts one CPU worker per logical CPU. Each memory worker is a
  separate process that repeatedly writes and reads its own block of memory.
- **Safety.** If a loop's liquid outlet temperature reaches its limit, or its
  reading is missing for 60 s during a test, stress is stopped on that loop's
  servers. They stay idle until the operator presses Reset.
- **Heaters.** Each heater is forced off above `HEATER_HIGH_LIMIT_C` and whenever
  its control sensor has no fresh reading.

---

## Quick start

These steps assume the hardware is already built and wired (see
[docs/hardware.md](docs/hardware.md)). [docs/setup.md](docs/setup.md) has the full
procedure.

1. **Prepare each server (Ubuntu).**
   ```bash
   sudo apt install -y openssh-server lm-sensors stress-ng ipmitool
   ```
   Use an account with sudo rights. The dashboard loads the IPMI driver and makes
   the RAPL counters readable on each connection.

2. **Install the dashboard PC (Windows, Python 3.10+).**
   - Install the NI-DAQmx driver and NI MAX from ni.com.
   - Install the Python packages:
     ```
     python -m pip install -r requirements.txt
     ```

3. **Flash the Picos.** Install MicroPython on each Pico and copy
   `firmware/pico_power/main.py` to it as `main.py`.

4. **Create the NI MAX tasks** `RTD`, `Pressure`, `Current`, and `Heater`, with
   channels in the order listed in [docs/hardware.md](docs/hardware.md).

5. **Configure the dashboard.**
   - Copy `dashboard/servers.example.json` to `dashboard/servers.json` and enter
     each server's address, username, and password, server 1 first.
   - In the `CONFIG` section of `six_server_dashboard.py`, set the COM ports for
     the Picos (`PICO_PORTS`, `CDU_PICO_PORT`) and the PWM modules
     (`PWM_DEVICES`).

6. **Run.**
   ```
   cd dashboard
   python six_server_dashboard.py test001
   ```
   The argument names the log files (`test001_<date>.csv`). Check the status box
   for startup messages, then:
   - in **Stress Control → Automatic CSV**, select `profiles/quick_check.csv` and press **Start Stress**;
   - confirm that every column logs a value;
   - run the full profile.

7. **Analyze.**
   ```
   python tools/steady_state.py test001_*.csv --out steps.csv
   ```

`servers.json` holds passwords and is excluded by `.gitignore`. Keep it that way.

---

## Stress profile format

The profile is a CSV with one row per step:

```
duration_s,cpu_load,memory_workers,memory_GB_per_worker
3600,50,0,0
3600,50,8,8
```

| Column | Meaning |
|---|---|
| `duration_s` | Length of the step in seconds |
| `cpu_load` | Target load (0–100 %) for each CPU worker. 0 leaves the CPUs idle |
| `memory_workers` | Number of `stress-ng --vm` processes. 0 means none |
| `memory_GB_per_worker` | Memory each worker writes and reads |

The header line is optional. The run can be started from any step (**Start at
step**), which is useful after an interruption.

---

## Hardware this was built for

- **Servers:** 6 × Intel M50CYP 1U, each with 2 × Xeon Gold 6330 (28 cores, 205 W
  TDP), 4 × 64 GB DDR4 RDIMM, and Ubuntu Linux.
- **Coolant loops:** two custom CDUs with PWM DDC pumps, brazed-plate heat
  exchangers to facility water, cartridge heaters, and DOWFROST LC 25 (PG25).
- **RDHX:** a 420 mm copper radiator with 3 × 140 mm PWM fans on the S5/S6 exhaust.
- **Sensors:** 26 RTDs, 2 pressure transmitters, 2 DP transmitters, and 2 magnetic
  flow meters, all read by an NI DAQ.
- **Power monitors:** INA3221 and INA260 boards on 7 Raspberry Pi Picos.

The full list is in [docs/hardware.md](docs/hardware.md).

---

## Adapting to other hardware

| To change | Edit |
|---|---|
| Number of servers or CPUs | `NUM_SERVERS`, `CPUS_PER_SERVER`, `servers.json`, `SERVER_GROUPS`, `METRIC_CONFIGS` |
| BMC sensors logged | `IPMI_SENSORS` (names exactly as `ipmitool sdr list` prints them) |
| NI channels | `DAQ_TASKS` (must match the NI MAX task channel order) |
| Analog scaling | `SIGNAL_SCALES`, `CURRENT_LOOP_MA` |
| Coolant properties | `PG25_PROPERTIES` (temperature, density, specific heat) |
| Safety limits | `SAFETY_LOOPS` (also adjustable on screen) |
| Log rate and naming | `LOG_INTERVAL_S`, `LOG_NAME`, `LOG_FOLDER` |

The server-side commands assume Linux with `lm-sensors`, `ipmitool`, and the Intel
RAPL powercap interface. On other platforms, the parsers in the
`CPU/NVME WORKER` and `BMC (IPMI) WORKER` sections are the parts to change.

---

## Safety note

This bench circulates a water-glycol coolant through energized servers and
switches cartridge heaters from software. The software safeties do not replace
hardware protection:
- fuse or thermally protect the heaters independently;
- leak-check every loop before applying power;
- never leave a heater test unattended.

## Acknowledgments

Developed by the UC Davis Western Cooling Efficiency Center with funding from the
CalNEXT program.
