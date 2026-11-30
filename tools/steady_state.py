#!/usr/bin/env python3
"""Steady-state means for each stress step of a dashboard log.

Each stress step is held long enough for temperatures to settle, so the analysis
uses only the end of each step: by default the last 15 minutes. This script
groups the log rows by stress step and averages every numeric column over that
window, giving one row per step.

Examples:
    python steady_state.py test003_2026-01-01.csv test003_2026-01-02.csv
    python steady_state.py logs/*.csv --window-min 15 --out steps.csv
    python steady_state.py logs/*.csv --columns s1_psu_1 s1_psu_2 cdu1_flow

Several daily files from one run can be passed together; they are joined in
time order. Steps with less data than the window (for example a step cut short)
are averaged over what is there and flagged in the "rows" column.

Requires: pandas
"""

import argparse
import sys

try:
    import pandas as pd
except ImportError:
    sys.exit("pandas is missing. Install it with: python -m pip install pandas")

STEP_COLUMNS = ["stress_step", "stress_cpu_load", "stress_memory_workers", "stress_memory_GB_per_worker"]


def load(paths):
    frames = [pd.read_csv(p, low_memory=False) for p in paths]
    df = pd.concat(frames, ignore_index=True)
    df["Timestamp"] = pd.to_datetime(df["Timestamp"])
    df = df.sort_values("Timestamp").reset_index(drop=True).copy()
    # A step number can repeat if the run was restarted; number each continuous block separately.
    df["block"] = (df["stress_step"] != df["stress_step"].shift()).cumsum()
    return df


def steady_state(df, window_min, columns=None):
    active = df[df["stress_active"] == 1]
    if active.empty:
        sys.exit("No rows with stress_active = 1 in these files.")
    numeric = active.select_dtypes("number").columns
    if columns:
        # Column names carry their unit, e.g. "s1_psu_1 (W)"; accept the name with or without it.
        wanted = [c for c in numeric if any(c == w or c.startswith(w + " (") for w in columns)]
    else:
        wanted = list(numeric)
    keep = [c for c in wanted if c not in STEP_COLUMNS + ["block", "stress_active", "Elapsed_s", "stress_duration_s"]]
    rows = []
    for _, block in active.groupby("block", sort=True):
        start = block["Timestamp"].iloc[0]
        end = block["Timestamp"].iloc[-1]
        # Stop at the step's programmed length, in case the step state stayed set afterward.
        if "stress_duration_s" in block and block["stress_duration_s"].iloc[0] > 0:
            end = min(end, start + pd.Timedelta(seconds=float(block["stress_duration_s"].iloc[0])))
        tail = block[(block["Timestamp"] > end - pd.Timedelta(minutes=window_min)) & (block["Timestamp"] <= end)]
        row = {c: block[c].iloc[0] for c in STEP_COLUMNS if c in block}
        row.update({
            "start": start,
            "end": end,
            "step_minutes": round((end - start).total_seconds() / 60, 1),
            "rows": len(tail),
        })
        row.update(tail[keep].mean(numeric_only=True).to_dict())
        rows.append(row)
    return pd.DataFrame(rows)


def main():
    ap = argparse.ArgumentParser(description="Average the end of each stress step in dashboard logs.")
    ap.add_argument("csv", nargs="+", help="dashboard log file(s) from one run")
    ap.add_argument("--window-min", type=float, default=15.0, help="minutes at the end of each step (default 15)")
    ap.add_argument("--columns", nargs="*", help="only these columns (default: every numeric column)")
    ap.add_argument("--out", default="steady_state.csv", help="output CSV (default steady_state.csv)")
    args = ap.parse_args()

    result = steady_state(load(args.csv), args.window_min, args.columns)
    result.to_csv(args.out, index=False)
    print(f"{len(result)} steps written to {args.out}")


if __name__ == "__main__":
    main()
