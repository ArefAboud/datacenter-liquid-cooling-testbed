# Data log

**Files.** The dashboard writes `<LOG_NAME>_<YYYY-MM-DD>.csv`, starting a new file
at midnight on the PC's clock. Status messages (connections, trips, warnings) go
to `<LOG_NAME>_<YYYY-MM-DD>_events.log` next to it.

**Rows.** One row is written every `LOG_INTERVAL_S` seconds (5 s by default). Each
row is a snapshot of the latest reading from every source.

**Missing data.** A reading that hasn't updated within 10 s is logged as `nan`,
never as the last good value. Gaps in the data are therefore real gaps.

**Column names** carry their unit in parentheses, for example `cdu1_flow (LPM)`.
`sN_` stands for server N (1–6).

## Time and test state

| Column | Meaning |
|---|---|
| `Timestamp` | PC local time of the row |
| `Elapsed_s` | Seconds since the dashboard started |
| `stress_active` | 1 while a stress step is running |
| `stress_mode` | `idle`, `manual`, or `auto` (profile CSV) |
| `stress_step` | Step number in the profile |
| `stress_duration_s`, `stress_cpu_load`, `stress_memory_workers`, `stress_memory_GB_per_worker` | The current step's settings |
| `sN_link_sensors`, `sN_link_bmc` | 1 when the server's operating-system and BMC links are connected |

## Server readings (operating system, over SSH, every second)

| Column | Meaning | Source |
|---|---|---|
| `sN_cpu1_temp`, `sN_cpu2_temp`, `sN_cpu_avg` | CPU package temperatures, °C | `lm-sensors` |
| `sN_nvme_1`, `sN_nvme_2` | NVMe drive temperatures, °C | `lm-sensors` |
| `sN_cpu1_mhz`, `sN_cpu2_mhz` | Average core clock of each CPU, MHz | `/proc/cpuinfo` |
| `sN_cpu1_busy_pct`, `sN_cpu2_busy_pct` | Utilization of each CPU, % | `/proc/stat` |
| `sN_cpu1_pkg_pwr`, `sN_cpu2_pkg_pwr` | Processor package power, W | RAPL energy counters |
| `sN_cpu1_dram_pwr`, `sN_cpu2_dram_pwr` | Memory power for each CPU's DIMMs, W | RAPL energy counters |

CPU 1 is the CPU package with the lowest ID.

**RAPL power** is the change in the energy counter divided by the change in the
server's own clock between polls. Counter wrap-around is handled.

## Server readings (BMC, over SSH with `ipmitool`, every 5 s)

| Column | Meaning |
|---|---|
| `sN_psu_1`, `sN_psu_2` | PSU input power, W. Server input power is the sum of the two |
| `sN_dimm1_temp` … `sN_dimm4_temp` | DIMM temperature, °C = `DIMM_MAX_TEMP_C` + BMC DIMM thermal margin |
| `dimm_max_temp_assumed` | The DIMM limit used in that calculation |
| `sN_ipmi_<sensor>` | Every sensor in `IPMI_SENSORS`, named from the BMC sensor name. Examples: `sN_ipmi_system_airflow (CFM)`, `sN_ipmi_exit_air_temp (C)`, `sN_ipmi_system_fan_1a (RPM)`, `sN_ipmi_mtt_cpu1 (%)` (memory thermal throttling), `sN_ipmi_dimm_thrm_mrgn_1 (C)` |

The raw DIMM margins are logged too, so the DIMM temperatures can be recalculated
with a different limit.

## Bench temperatures, pressures, and flows (NI DAQ, every second)

**RTD columns.** The names are listed in [hardware.md](hardware.md#ni-max-tasks-and-channel-order).

**Scaled and raw signals.** Each analog signal is logged twice:

| Column | Meaning |
|---|---|
| `cdu1_pressure`, `cdu2_pressure` | Loop inlet gauge pressure, psi (raw: `_raw`, V) |
| `cdu1_dp`, `cdu2_dp` | Differential pressure, psi (raw: `_raw`, mA) |
| `cdu1_flow`, `cdu2_flow` | Coolant flow, L/min (raw: `_raw`, mA) |

To rescale a finished run:

```
value = eng_min + (raw - raw_min) / (raw_max - raw_min) × (eng_max - eng_min)
```

## Power monitors (Picos, every second)

| Column | Meaning |
|---|---|
| `sN_pico_pwr_1` … `sN_pico_pwr_8` | Server fan power by output, W. Unused outputs log `nan` |
| `pump1_pwr`, `pump2_pwr` | CDU 1 and CDU 2 pump power, W |
| `rdhx_fan_pwr` | RDHX fans, W |
| `cdu_pico_pwr_4` … `cdu_pico_pwr_8` | Spare outputs on the CDU Pico |

## Control state

| Column | Meaning |
|---|---|
| `pump1_pwm_duty`, `pump1_pwm_freq`, `pump1_pwm_mode` | Duty (%), frequency (Hz), and `manual` or `curve`; the same for `pump2` and `rdhx_fan` |
| `cduN_heater_cmd`, `cduN_heater_on` | What control asked for and what was written to the output (0/1) |
| `cduN_heater_mode`, `_sensor`, `_setpoint`, `_deadband` | Heater control settings |
| `safety_cdu1_tripped`, `safety_cdu1_limit` | Safety state and limit (°C); the same for `cdu2` |

## Derived values (calculated live)

These columns are calculated each second from the readings above, using the
same formulas as the **Key Metrics** tab.

### Loop heat

| Column | Calculation |
|---|---|
| `cdu1_heat_liquid` | Heat into CDU 1 from S3 + S4: flow × (`cdu1_t_outlet` − `cdu1_t_inlet`) |
| `cdu2_heat_coldplates` | Heat into CDU 2 cold plates from S5 + S6: flow × (`cdu2_t_outlet` − `cdu2_t_inlet`) |
| `rdhx_heat_liquid` | Heat into CDU 2 at the RDHX: flow × (`cdu2_t_inlet` − `rdhx_liq_in`) |

```
Q [W] = ρ [kg/m³] × cp [J/kg·K] × V̇ [L/min] / 60,000 × ΔT [K]
```

ρ and cp are for DOWFROST LC 25, interpolated from Dow's property table at the
mean temperature of the section (`PG25_PROPERTIES`).

These are loop totals for two servers.

### Per server

| Column | Calculation |
|---|---|
| `sN_compute_pwr` | CPU package + DRAM power, both CPUs |
| `sN_fan_pwr` | Sum of the server's Pico outputs |
| `sN_loop_equip_pwr` | Loop pump (+ RDHX fans on CDU 2) ÷ servers on the loop; 0 for air-cooled |
| `sN_cooling_pwr` | `fan_pwr` + `loop_equip_pwr` |
| `sN_total_pwr` | Server input power + `loop_equip_pwr` |
| `sN_heat_to_liquid` | The loop's heat ÷ servers on the loop |
| `sN_cooling_per_compute` | `cooling_pwr` ÷ `compute_pwr` |

### Savings

| Column | Calculation |
|---|---|
| `dlc_net_savings_per_server`, `rdhx_net_savings_per_server` | Mean `total_pwr` of the air-cooled servers − mean `total_pwr` of that configuration, W |
| `dlc_kwh_saved_24h`, `rdhx_kwh_saved_24h` | Net saving integrated over the last 24 h of data, kWh |
| `dlc_kwh_saved_annual`, `rdhx_kwh_saved_annual` | That energy × 8,760 h ÷ hours of data in the window |

The savings totals restart each time the dashboard starts. For reported results,
recalculate from the steady-state step means instead (see
[test_procedure.md](test_procedure.md)).
