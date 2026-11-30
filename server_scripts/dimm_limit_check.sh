#!/usr/bin/env bash
# Confirm the DIMM temperature limit used by the dashboard (DIMM_MAX_TEMP_C).
# Run on one server:  sudo bash dimm_limit_check.sh
# The servers are identical, so one server is enough.
set -u

if [ "$(id -u)" -ne 0 ]; then
    echo "Run this with sudo: sudo bash $0" >&2
    exit 1
fi

echo "=== 1. Installed DIMMs ==="
echo "Look up the part number's datasheet. Its maximum case temperature (TCASE)"
echo "is the limit: usually 85 C for DDR4 RDIMMs, 95 C for extended-temperature parts."
echo
printf "%-14s %-10s %-6s %-12s %-14s %s\n" "Slot" "Size" "Type" "Speed" "Maker" "Part number"
dmidecode -t memory | awk -F': ' '
    /^\tSize:/          { size = $2 }
    /^\tLocator:/       { slot = $2 }
    /^\tType:/          { type = $2 }
    /^\tSpeed:/         { speed = $2 }
    /^\tManufacturer:/  { maker = $2 }
    /^\tPart Number:/   {
        if (size !~ /No Module/ && size != "")
            printf "%-14s %-10s %-6s %-12s %-14s %s\n", slot, size, type, speed, maker, $2
        size = ""
    }'
echo
echo "Part numbers installed:"
dmidecode -t memory | awk -F': ' '/^\tPart Number:/ && $2 !~ /NO DIMM|Not Specified|^ *$/ { print "  " $2 }' | sort | uniq -c

echo
echo "=== 2. BMC thresholds on the DIMM thermal margin sensors ==="
echo "'no reading' usually means that group of slots is empty."
for n in 1 2 3 4; do
    echo "--- DIMM Thrm Mrgn $n"
    ipmitool sdr get "DIMM Thrm Mrgn $n" 2>&1 | grep -iE "Sensor Reading|critical|non-recoverable|Status" || true
done

echo
echo "=== 3. DIMM temperature sensors the OS can read directly (jc42) ==="
modprobe jc42 2>/dev/null || true
if sensors 2>/dev/null | grep -A3 '^jc42'; then
    echo
    echo "A direct reading lets you calculate the BMC's limit:"
    echo "  limit = DIMM temperature above - DIMM Thrm Mrgn (from the dashboard or section 2)"
else
    echo "None visible. That's normal on server boards, where the BMC owns the DIMM sensors."
fi
