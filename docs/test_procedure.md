# Test procedure

## Coolant loop commissioning

Testing follows the Open Compute Project (OCP) guidelines for PG25 coolant and
liquid-cooled IT. Each loop was commissioned in this order before any server
load was applied:

1. **Initial fill and 24-hour circulation.** Fill with coolant, bleed air at the
   high points, and circulate with the servers off.
2. **OCP-compliant flush.** Drain and refill to remove manufacturing residue and
   loose particulates.
3. **24-hour no-load leak check.** Circulate at operating flow with the servers
   off, and inspect every joint. The coolant's fluorescent dye helps find small
   leaks.
4. **24-hour applied-heat oxygen removal.** Circulate with heat applied (server
   load or cartridge heaters) to drive dissolved air out through the reservoir.

After these four steps the loop is considered commissioned. Set each pump to a
fixed duty, or to its curve, and record the flow and pressure as the loop's
baseline.

## Before each test

1. **Close other programs on the servers.** Run `server_check.sh` if a server's
   idle behavior is in doubt.
2. **Start the dashboard** with a new log name, for example
   `python six_server_dashboard.py test003`.
3. **Confirm every channel is live.** Confirm the link columns show 1, and that
   the safety limits are set.
4. **Set the pump and RDHX fan modes**, and record them. The PWM mode, duty, and
   frequency are also logged in every row.
5. **Let the bench idle** until coolant and room temperatures are steady
   (typically about an hour).

## Running a profile

1. **Load the profile.** In **Stress Control → Automatic CSV**, select the profile
   (for example `profiles/cpu_memory_sweep_66step.csv`) and press **Start Stress**.
2. **Leave it running.** The dashboard runs every step on all six servers at
   once. The current step, CPU load, and memory workers are logged in every row
   (`stress_*` columns), so steps can be found in the data later.
3. **If the dashboard or a server restarts,** restart the dashboard and continue
   with **Start at step**. The daily log gets a `_2`, `_3`, … suffix instead of
   being overwritten.
4. **If a safety trip occurs,** the affected loop's servers go idle and the
   others continue. The trip is logged in `safety_cdu*_tripped` and in the events
   log.

### The 66-step CPU and memory profile

Each step lasts one hour, except the last (0 % CPU with 16 memory workers),
which runs for 14,000 s.

| Block | Steps | CPU load (%) | Memory workers |
|---|---|---|---|
| CPU only | 1–25 | Idle, then 10 → 90 → 10 in steps of 10, with an idle step between each of the 60–90 % steps | 0 |
| + memory | 26–50 | Same sequence | 8 × 8 GB |
| + more memory | 51–66 | Same sequence, ending after the 80 % step | 16 × 8 GB |

**Why the idle steps:** the idle steps between high-load steps let the loops
recover, so each high-load step starts from a similar state.

**Why the memory workers:** they add memory traffic on top of the CPU load, so
DIMM cooling can be examined separately from CPU cooling.

## Analysis method

**Steady-state window.** Temperatures settle within each one-hour step, so
results use only the **last 15 minutes of each step**:

```
python tools/steady_state.py test003_*.csv --window-min 15 --out steps.csv
```

This produces one row per step, with the mean of every numeric column. Average
matching steps (for example 50 % going up and 50 % coming down) to get one value
per load level.

### Main quantities

| Quantity | Calculation |
|---|---|
| Server input power | `psu_1 + psu_2` (BMC) |
| Compute power | CPU package + DRAM power from RAPL, both CPUs |
| Fan power | Sum of the server's Pico outputs |
| Loop equipment power per server | (pump + RDHX fans) ÷ servers on the loop |
| Heat to liquid | ρ · cp · V̇ · ΔT, with PG25 properties at the mean temperature of the section |
| Capture fraction | Heat to liquid ÷ server input power |
| Heat left in room air | Server input power − heat to liquid per server |
| Net saving per server | (air-cooled server power) − (liquid-cooled server power + loop equipment share) |
| Annual energy | Net saving (W) × 8,760 h ÷ 1,000 |

**Per loop or per server.** Loop heat values (`cdu1_heat_liquid`,
`cdu2_heat_coldplates`, `rdhx_heat_liquid`) are totals for the two servers on that
loop. Divide them by two for per-server values. The per-server columns
(`sN_heat_to_liquid`) already do this.

**Calibration.** The coolant energy balance depends on flow and RTD accuracy.
Check it against a known heat input (a cartridge heater with the servers off)
before relying on absolute capture fractions.
