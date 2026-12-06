"""Turn the run_matrix.sh CSVs into a markdown table and a latency chart.

    python3 loadtest/summarize.py

Reads loadtest/results/<label>_<users>_stats.csv, prints one table row per
run (using locust's "Aggregated" row, i.e. all requests together) and saves
loadtest/results/p95_latency.png with one line per label.
"""
import csv
import glob
import os
import re

import matplotlib
matplotlib.use("Agg")  # no window, just write the file
import matplotlib.pyplot as plt

RESULTS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "results")

# fixed color order: first label is always blue, second orange, and so on
COLORS = ["#257de0", "#f47230", "#00b894", "#f2a600",
          "#ee7fac", "#008a17", "#6a4ce2", "#ec4647"]
INK = "#191919"
INK_2 = "#666666"
GRID = "#e7e7e7"
AXIS = "#c2c2c2"


def load_runs():
    runs = []
    for path in glob.glob(os.path.join(RESULTS, "*_stats.csv")):
        m = re.match(r"(.+)_(\d+)_stats\.csv$", os.path.basename(path))
        if not m:
            continue
        with open(path, newline="") as f:
            total = next((row for row in csv.DictReader(f) if row["Name"] == "Aggregated"), None)
        if total is None:
            continue
        runs.append({
            "label": m.group(1),
            "users": int(m.group(2)),
            "rps": float(total["Requests/s"]),
            "median": float(total["Median Response Time"]),
            "p95": float(total["95%"]),
            "requests": int(total["Request Count"]),
            "failures": int(total["Failure Count"]),
        })
    # labels in the order they were first run, users ascending
    first_seen = {}
    for r in sorted(runs, key=lambda r: os.path.getmtime(
            os.path.join(RESULTS, f"{r['label']}_{r['users']}_stats.csv"))):
        first_seen.setdefault(r["label"], len(first_seen))
    runs.sort(key=lambda r: (first_seen[r["label"]], r["users"]))
    return runs


def print_table(runs):
    print("| label | users | requests/s | median ms | p95 ms | failures |")
    print("|---|---:|---:|---:|---:|---:|")
    for r in runs:
        print(f"| {r['label']} | {r['users']} | {r['rps']:.1f} | {r['median']:.0f} "
              f"| {r['p95']:.0f} | {r['failures']} of {r['requests']} |")


def plot(runs, out_path):
    labels = list(dict.fromkeys(r["label"] for r in runs))

    fig, ax = plt.subplots(figsize=(8, 4.8), dpi=150)
    fig.patch.set_facecolor("white")

    for i, label in enumerate(labels):
        pts = [r for r in runs if r["label"] == label]
        x = [r["users"] for r in pts]
        y = [r["p95"] for r in pts]
        color = COLORS[i % len(COLORS)]
        ax.plot(x, y, color=color, linewidth=2, marker="o", markersize=6,
                markeredgecolor="white", markeredgewidth=1.5, label=label, zorder=3)
        # name each line at its right end too, so it doesn't rely on color alone
        if len(labels) <= 4:
            ax.annotate(f"{label}  {y[-1]:.0f} ms", (x[-1], y[-1]), xytext=(8, 0),
                        textcoords="offset points", va="center", fontsize=9, color=INK)

    ax.set_title("p95 response time as users increase", loc="left", fontsize=12, color=INK)
    ax.set_xlabel("concurrent users", color=INK_2)
    ax.set_ylabel("95th percentile response time (ms)", color=INK_2)
    ax.set_xticks(sorted({r["users"] for r in runs}))
    ax.set_ylim(bottom=0)
    ax.grid(axis="y", color=GRID, linewidth=0.8)
    ax.set_axisbelow(True)
    for side in ("top", "right", "left"):
        ax.spines[side].set_visible(False)
    ax.spines["bottom"].set_color(AXIS)
    ax.tick_params(colors=INK_2, length=0)
    ax.legend(frameon=False, loc="upper left", fontsize=9, labelcolor=INK_2)
    # room on the right for the end labels
    ax.set_xlim(right=max(r["users"] for r in runs) * 1.25)

    fig.tight_layout()
    fig.savefig(out_path)
    print(f"\nchart saved to {os.path.relpath(out_path)}")


def main():
    runs = load_runs()
    if not runs:
        print("No results yet. Run loadtest/run_matrix.sh first.")
        return
    print_table(runs)
    plot(runs, os.path.join(RESULTS, "p95_latency.png"))


if __name__ == "__main__":
    main()
