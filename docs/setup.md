# Setup

Work through these steps in order. Each one can be checked on its own before
moving on, so a fault is caught where it starts.

## 1. Network

Put the dashboard PC and the six servers on a private Ethernet network with fixed
addresses, for example a dedicated switch or a second network adapter on the
PC. The servers do not need internet access during tests.

## 2. Servers (repeat on each)

1. **Install Ubuntu Server** and create an account with sudo rights. Use the same
   account name on every server, which makes `servers.json` simpler.
2. **Install the tools:**
   ```bash
   sudo apt update
   sudo apt install -y openssh-server lm-sensors stress-ng ipmitool
   sudo sensors-detect --auto
   ```
3. **Confirm each source responds:**
   ```bash
   sensors                          # "Package id 0/1" CPU temperatures and NVMe "Composite"
   sudo ipmitool sdr list           # BMC sensors, including "PS1 Input Power"
   ls /sys/class/powercap/          # intel-rapl:0, intel-rapl:1 (one per CPU package)
   stress-ng --cpu 0 --cpu-load 50 --timeout 10s
   ```
4. **Optional checks:**
   - `sudo bash server_scripts/dimm_limit_check.sh` (on one server) lists the
     DIMM part numbers, so you can confirm the DIMM case temperature limit used
     for `DIMM_MAX_TEMP_C` (85 °C for standard DDR4 RDIMMs).
   - `sudo bash server_scripts/server_check.sh` (on each server, at idle) records
     the BIOS, power management settings, memory, and idle behavior. Use it to
     confirm the servers are configured alike.

When the dashboard connects, it does the following on each server using the
password in `servers.json`:
- loads the IPMI driver;
- adds it to `/etc/modules-load.d/ipmi.conf` so it loads at boot;
- makes the RAPL energy counters readable (this lasts until the next reboot and
  is repeated on reconnect);
- reports any missing tool and the `apt` command that installs it.

## 3. Dashboard PC (Windows)

1. Install **Python 3.10 or newer** from python.org, and tick "Add to PATH".
2. Install the **NI-DAQmx driver**, which includes NI MAX, from ni.com.
3. Install the Python packages from the repository folder:
   ```
   python -m pip install -r requirements.txt
   ```

## 4. NI MAX tasks

For each task in [hardware.md](hardware.md#ni-max-tasks-and-channel-order):

1. In NI MAX, choose **Data Neighborhood → Create New → NI-DAQmx Task**.
2. Pick the measurement type: RTD, Voltage, Current, or Digital Output.
3. Add the physical channels **in the order listed**. The dashboard maps them to
   columns by position.
4. Save the task with the exact name: `RTD`, `Pressure`, `Current`, or `Heater`.
5. Press **Run** in NI MAX to confirm the readings look right before closing.

**RTDs:** set the sensor type, wiring (3- or 4-wire), and excitation to match your
modules.

**Voltage and current channels:** leave them unscaled. The dashboard applies the
scaling itself.

## 5. Raspberry Pi Picos

1. Install MicroPython on each Pico: hold BOOTSEL, plug it in, and copy the
   MicroPython `.uf2` file to the drive that appears.
2. Copy `firmware/pico_power/main.py` to the Pico as `main.py`, using Thonny or
   `mpremote cp firmware/pico_power/main.py :main.py`.
3. If your I2C pins differ from GP4/GP5 (`i2c0`) and GP2/GP3 (`i2c1`), change
   `BUSES` in `main.py`.
4. Check each Pico with the stand-alone reader:
   ```
   python tools/read_power.py --port COM4 --once
   ```
   This prints every sensor found, with voltage, current, and power. Use it to
   confirm each fan, pump, or fan group shows up on the expected output before
   connecting the dashboard.
5. Note each Pico's COM port in Windows Device Manager → Ports.

## 6. PWM signal generators

1. Connect each module to one channel of the USB-to-TTL adapter (TX↔RX crossed,
   common ground), and power the module from its own supply.
2. List the ports, then test each module:
   ```
   python dashboard/pwm_uart.py --list
   python dashboard/pwm_uart.py -p COM11 --freq 25k --duty 30
   ```
3. Note which COM port drives which device (pump 1, pump 2, RDHX fans).

## 7. Dashboard configuration

1. Copy `dashboard/servers.example.json` to `dashboard/servers.json` and fill in
   each server, server 1 first. Each entry is passed to paramiko's
   `SSHClient.connect()`, so `port` or `key_filename` can be added if needed. The
   password is also used for `sudo`.
2. Open `dashboard/six_server_dashboard.py` and review the `CONFIG` section:

   | Setting | What to set |
   |---|---|
   | `PICO_PORTS`, `CDU_PICO_PORT` | COM port of each Pico (`None` skips one) |
   | `PICO_OUTPUTS`, `INA3221_SHUNT_OHM` | Outputs logged per Pico; INA3221 shunt value |
   | `PWM_DEVICES` | COM port of each PWM module |
   | `PWM_CURVES` | Starting curve for each pump and the RDHX fans (editable on screen) |
   | `HEATER_TASK_NAME`, `HEATERS`, `HEATER_HIGH_LIMIT_C` | Heater task, control sensors, hard limit |
   | `SAFETY_LOOPS` | Liquid outlet limit for each loop (editable on screen) |
   | `DAQ_TASKS`, `SIGNAL_SCALES` | Only if your channels or transmitters differ |
   | `DIMM_MAX_TEMP_C` | DIMM case temperature limit (85 °C for standard DDR4 RDIMMs) |
   | `LOG_NAME`, `LOG_FOLDER`, `LOG_INTERVAL_S` | Log file name, folder, and row interval |

## 8. First run

```
cd dashboard
python six_server_dashboard.py test001
```

1. **Read the status box.** It reports:
   - each server's startup check;
   - the RAPL setup;
   - the Pico sensor-to-output map;
   - any NI MAX task that failed to load;
   - any BMC sensor in `IPMI_SENSORS` a server doesn't report.

   Every message is also written to `test001_<date>_events.log`.
2. **Check every tab:**
   - each server group's tab: CPU, DIMM and air temperatures; PSU and fan power;
     CPU clocks;
   - **CDU + RDHX Temps**;
   - **Flow, Pressure + Pumps**;
   - **BMC (IPMI)**;
   - **Key Metrics**.

   A channel that shows `--` or a flat gap is not being read.
3. **Set the pump duty.** In **Pump / Fan PWM**, set a manual duty for each pump
   and confirm flow responds.
4. **Run a short profile.** In **Stress Control**, choose **Automatic CSV**, press
   **Select Stress CSV**, pick `profiles/quick_check.csv`, and press **Start Stress**. Confirm all six servers load,
   then open the CSV and check every column has values.
5. **Test the safety trip.** In the liquid outlet safety rows of **Stress Control**,
   temporarily set a loop's limit below its current outlet temperature during a stress step. That
   loop's servers should go idle and the event should be logged. Restore the
   limit, press **Apply**, then **Reset**.
