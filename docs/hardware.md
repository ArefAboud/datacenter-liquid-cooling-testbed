# Hardware

This is the equipment the software was written for. Products are listed so the
bench can be reproduced. Equivalent parts work if the configuration is updated to
match.

## Servers

| Item | Specification |
|---|---|
| Server | 6 × Intel M50CYP1 1U, dual socket, 12 SFF drive bays |
| Processors | 2 × Intel Xeon Gold 6330 per server (28 cores, 2.0 GHz base, 205 W TDP) |
| Memory | 4 × 64 GB DDR4 RDIMM per server (256 GB) |
| Operating system | Ubuntu Linux (kernel 6.8), OpenSSH server |
| Server tools | `lm-sensors`, `stress-ng`, `ipmitool` |

| Configuration | Servers | Change from stock |
|---|---|---|
| Air-cooled | S1, S2 | None |
| DLC | S3, S4 | Both CPU heat sinks replaced by cold plates; half of the server fans fitted |
| DLC + RDHX | S5, S6 | As DLC, plus the RDHX on the exhaust |

## Coolant loops (one per CDU unless noted)

| Component | Product / specification |
|---|---|
| Coolant | DOWFROST LC 25 (PG25 with inhibitor package) |
| Pump | Bykski DDC pump, 12 V with PWM (CP-SR-PMD3-X) |
| Heat exchanger | 40-plate brazed plate heat exchanger, copper-brazed stainless steel, 1/2 in. barbs (to facility water) |
| Reservoir | Acrylic cylinder reservoir, 1.25 L |
| Filter | 5 in. housing, 20 µm cartridge |
| Cartridge heater | Compact screw-plug immersion heater for water, 325 W, 61 W/in² |
| Tubing | Gates Data Master EPDM: 1/2 in. external, 1/4 in. inside servers |
| Cold plates | EK-Pro CPU WB 4189 Rack Ni + Acetal (LGA4189), two per server |
| Fittings | G1/4 acetal fittings; stainless, copper, and nickel-plated brass adapters |
| RDHX (CDU 2 only) | Alphacool NexXxos XT45 Full Copper 420 mm radiator on the S5/S6 exhaust |
| RDHX fans (CDU 2 only) | 3 × Noctua NF-A14x25 G2 PWM, 140 mm |

In CDU 2 the coolant passes through the RDHX before the servers, so the RDHX
outlet is the server inlet.

Loop order (both CDUs): reservoir → pump → flow meter → filter → heat exchanger
→ heater → (CDU 2: RDHX →) servers → reservoir.

## Measurements

| Measurement | Sensor | Range / accuracy | Read by |
|---|---|---|---|
| Temperatures | 100 Ω RTDs (26) | ±0.12 % of reading | NI DAQ task `RTD` |
| Loop inlet pressure | Pressure transmitter, 0–10 V output | 0–15 psi, ±1.0 % | NI DAQ task `Pressure` |
| Loop differential pressure | Dwyer Series 645 DP transmitter, 4–20 mA | 0–1 psi, ±0.25 % | NI DAQ task `Current` |
| Coolant flow | MVM-005-QA magnetic flow meter, 4–20 mA | 0–5 L/min, ±0.7 % of reading ±0.3 % of range | NI DAQ task `Current` |
| Server fan power | INA3221 / INA260 on a Raspberry Pi Pico, one Pico per server | ±1 % | Pico, USB serial |
| Pump and RDHX fan power | INA3221 / INA260 on a Raspberry Pi Pico | ±1 % | Pico, USB serial |
| Server input power | PSU input power from the BMC | ±5 % | `ipmitool` over SSH |
| BMC sensors | 62 numeric sensors (CPU, DIMM, VR, fan, airflow, exhaust, PSU) | per manufacturer | `ipmitool` over SSH |
| CPU temperature and clock | `lm-sensors`, `/proc/cpuinfo` | per manufacturer | SSH |
| CPU package and memory power | Intel RAPL energy counters (Linux powercap) | processor-reported | SSH |
| CPU utilization | `/proc/stat` | – | SSH |

Coolant pH and dissolved oxygen are logged separately by Atlas Scientific EZO
circuits and their own software. They are not part of this program.

## NI MAX tasks and channel order

The dashboard loads persisted NI MAX tasks by name. Channels must be in this
order, because each one becomes the CSV column named below.

### Task `RTD` (temperature, °C)

| # | Column | Location |
|---|---|---|
| 1 | `ambient_temp` | Room air at the server inlets |
| 2–4 | `s1_air_1` … `s1_air_3` | Server 1 exhaust, three points |
| 5–7 | `s2_air_1` … `s2_air_3` | Server 2 exhaust, three points |
| 8 | `s3_air_out` | Server 3 exhaust |
| 9, 10 | `s3_liq_cpu1`, `s3_liq_cpu2` | Server 3 cold-plate outlets |
| 11 | `s4_air_out` | Server 4 exhaust |
| 12, 13 | `s4_liq_cpu1`, `s4_liq_cpu2` | Server 4 cold-plate outlets |
| 14 | `cdu1_t_inlet` | CDU 1 supply to servers 3/4 |
| 15 | `cdu1_t_outlet` | CDU 1 return from servers 3/4 |
| 16 | `cdu1_t_control` | CDU 1 heater control point |
| 17, 18 | `s5_liq_cpu1`, `s5_liq_cpu2` | Server 5 cold-plate outlets |
| 19, 20 | `s6_liq_cpu1`, `s6_liq_cpu2` | Server 6 cold-plate outlets |
| 21 | `rdhx_liq_in` | RDHX liquid inlet |
| 22 | `cdu2_t_inlet` | RDHX outlet = supply to servers 5/6 |
| 23 | `cdu2_t_outlet` | CDU 2 return from servers 5/6 |
| 24 | `cdu2_t_control` | CDU 2 heater control point |
| 25 | `rdhx_air_in` | Air entering the RDHX (server exhaust side) |
| 26 | `rdhx_air_out` | Air leaving the RDHX (to room) |

### Task `Pressure` (voltage, V)

| # | Column | Scaling |
|---|---|---|
| 1 | `cdu1_pressure` | 0–10 V → 0–15 psi |
| 2 | `cdu2_pressure` | 0–10 V → 0–15 psi |

### Task `Current` (current, read in A and logged in mA)

| # | Column | Scaling |
|---|---|---|
| 1 | `cdu1_dp` | 4–20 mA → 0–1 psi |
| 2 | `cdu2_dp` | 4–20 mA → 0–1 psi |
| 3 | `cdu1_flow` | 4–20 mA → 0–5 L/min |
| 4 | `cdu2_flow` | 4–20 mA → 0–5 L/min |

Leave the voltage and current channels unscaled in NI MAX. The dashboard applies
the scaling (`SIGNAL_SCALES`) and also logs the raw signal, so a run can be
rescaled later. If a current channel reads above 0.05 A, the dashboard warns that
NI MAX is probably already scaling it.

### Task `Heater` (digital output)

| Line (task order) | Heater |
|---|---|
| 1st | CDU 1 heater (`cdu1_heater`) |
| 2nd | CDU 2 heater (`cdu2_heater`) |

Each line switches a heater through a relay or solid-state relay rated for the
heater. Use an independent thermal cutout as well.

## Power monitors (Raspberry Pi Pico)

Each Pico runs `firmware/pico_power/main.py` and has two I2C buses:

| Bus | SDA | SCL |
|---|---|---|
| `i2c0` | GP4 | GP5 |
| `i2c1` | GP2 | GP3 |

The firmware scans both buses on every read. It identifies each INA3221
(three channels, external shunt) and INA260 (internal 2 mΩ shunt) by its die ID,
so any address 0x40–0x4F works.

**Output order.** Outputs are numbered in this order: bus `i2c0` then `i2c1`;
on each bus by address; and INA3221 channels 1–3. The dashboard prints the map
from sensor to output in its status box at startup.

**INA3221 shunt.** Set the shunt resistance in `INA3221_SHUNT_OHM`. The boards
used here have 0.05 Ω shunts.

| Pico | Measures | Outputs used |
|---|---|---|
| One per server (6) | Server fan supply | 8 on S1–S2 (one per fan), 4 on S3–S6 |
| CDU Pico (1) | Pump 1, pump 2, RDHX fans (12 V supplies) | 3 |

## PWM signal generators

Pump and RDHX fan speeds are set by UART-controlled PWM signal generator modules
(XY-PWM style). They are reached through a Waveshare Industrial USB to 4CH TTL
adapter, which provides four independent serial ports.

- **Wiring:** adapter TXD → module RXD, adapter RXD → module TXD, common ground.
  Set the adapter's logic level to match the module.
- **Protocol:** 9600 baud 8N1. `F10.5` sets 10.5 kHz, `D040` sets 40 % duty, and
  `read` returns the current settings. The module replies `DOWN` for success and
  `FALL` for failure.
- **Frequency:** 25 kHz, the standard 4-pin fan and pump PWM frequency.

Test a module from the command line before starting the dashboard:

```
python dashboard/pwm_uart.py --list
python dashboard/pwm_uart.py -p COM11 --freq 25k --duty 30
python dashboard/pwm_uart.py -p COM11 -i
```
