#!/usr/bin/env bash
# Idle diagnostic for comparing servers of the same model. Read-only: changes nothing.
# Run at idle, with no stress test running:   sudo bash server_check.sh
# Takes about 4 minutes. Writes server_check_<hostname>_<date>.txt in the current folder.
OUT="$(pwd)/server_check_$(hostname)_$(date +%Y%m%d_%H%M).txt"
have() { command -v "$1" >/dev/null 2>&1; }
sec() { echo; echo "===== $* ====="; }

{
sec "Host"
hostname; date; uptime; uname -r

sec "Leftover stress-ng"
pgrep -a stress || echo "none"

sec "Top processes now (PSR = logical CPU the process is on)"
ps -eo pid,user,comm,%cpu,%mem,psr,etime --sort=-%cpu | head -20

sec "CPU to socket mapping"
lscpu | grep -E "Model name|Socket|Core|Thread|NUMA node[0-9] CPU"

sec "Per-processor busy %, clock and power, 30 s (turbostat)"
if have turbostat; then
    turbostat --quiet --show Package,Busy%,Bzy_MHz,PkgWatt,RAMWatt,PkgTmp --interval 30 --num_iterations 1 2>&1 | head -5
else
    echo "turbostat not installed (sudo apt install linux-tools-common linux-tools-$(uname -r))"
fi

sec "Per-core utilisation, 10 s (mpstat)"
if have mpstat; then
    mpstat -P ALL 10 1 | awk '/Average/ && $2 ~ /^[0-9]+$/ {busy=100-$NF; if (busy > 5) printf "CPU %s busy %.1f%%\n", $2, busy}'
    echo "(only cores more than 5% busy are listed)"
else
    echo "mpstat not installed (sudo apt install sysstat)"
fi

sec "Busiest process every 10 s for 2 minutes"
for i in $(seq 1 12); do
    echo "--- $(date +%H:%M:%S)"
    ps -eo pid,comm,%cpu,psr --sort=-%cpu | sed -n '2,5p'
    sleep 10
done

sec "Interrupts and context switches (vmstat, 10 x 1 s)"
vmstat 1 10

sec "Temperatures (lm-sensors)"
sensors 2>/dev/null || echo "sensors not available"

sec "BMC fans and temperatures"
if have ipmitool; then
    ipmitool sdr type Fan 2>&1
    ipmitool sdr type Temperature 2>&1
    ipmitool sdr | grep -i -E "pwr|power|watt" 2>&1
else
    echo "ipmitool not installed"
fi

sec "BIOS, board and system"
dmidecode -t bios | grep -E "Vendor|Version|Release"
dmidecode -t system | grep -E "Product|Version|Serial"
dmidecode -t baseboard | grep -E "Product|Version"

sec "Memory installed"
dmidecode -t memory | grep -E "^\s+(Size|Locator|Part Number):" | grep -v -E "No Module|Bank Locator"

sec "PCI devices"
lspci 2>/dev/null

sec "Power management settings"
cat /sys/devices/system/cpu/cpu0/cpufreq/scaling_governor 2>/dev/null
cat /sys/devices/system/cpu/cpu0/cpufreq/energy_performance_preference 2>/dev/null
grep . /sys/devices/system/cpu/cpu0/cpuidle/state*/name 2>/dev/null
grep . /sys/devices/system/cpu/cpu0/cpuidle/state*/disable 2>/dev/null
cat /sys/module/intel_idle/parameters/max_cstate 2>/dev/null
cat /proc/cmdline

sec "Scheduled jobs and running services"
systemctl list-timers --no-pager 2>/dev/null | head -20
crontab -l 2>/dev/null; ls /etc/cron.d 2>/dev/null
systemctl --type=service --state=running --no-pager --no-legend 2>/dev/null

sec "Recent hardware / thermal messages"
dmesg -T 2>/dev/null | grep -i -E "mce|machine check|thermal|throttl|hardware error|edac" | tail -30 || echo "none"
journalctl -k --since "3 days ago" -p warning --no-pager 2>/dev/null | tail -30
} > "$OUT" 2>&1

[ -n "$SUDO_USER" ] && chown "$SUDO_USER": "$OUT"   # readable without sudo
echo "Done. Report written to: $OUT"
