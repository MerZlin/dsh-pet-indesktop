"""Small data-analysis experiment.

Reads data/measurements.csv (relative path, inside the workspace only) and
writes the three artifacts required by the report:

    out/results.json    scalar metrics
    out/plot_data.json  t / y / fitted values
    out/figure.png      scatter of y plus the OLS fit line
"""

import csv
import json
import math
import os

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402  (backend must be set first)

DATA_PATH = "data/measurements.csv"
OUT_DIR = "out"


def read_data(path):
    """Return two lists (t, y) read from a two-column csv with a header."""
    t_values = []
    y_values = []
    with open(path, "r", newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle)
        for row in reader:
            t_values.append(float(row["t"]))
            y_values.append(float(row["y"]))
    return t_values, y_values


def mean(values):
    return sum(values) / len(values)


def sample_std(values):
    """Sample standard deviation, denominator n-1."""
    n = len(values)
    m = mean(values)
    return math.sqrt(sum((v - m) ** 2 for v in values) / (n - 1))


def ols(xs, ys):
    """Ordinary least squares fit y = slope*x + intercept."""
    n = len(xs)
    mx = mean(xs)
    my = mean(ys)
    sxx = sum((x - mx) ** 2 for x in xs)
    sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    slope = sxy / sxx
    intercept = my - slope * mx
    return slope, intercept


def main():
    t, y = read_data(DATA_PATH)
    n = len(t)

    mean_t = mean(t)
    mean_y = mean(y)
    std_t = sample_std(t)
    std_y = sample_std(y)

    slope, intercept = ols(t, y)
    fit = [slope * ti + intercept for ti in t]

    ss_res = sum((yi - fi) ** 2 for yi, fi in zip(y, fit))
    ss_tot = sum((yi - mean_y) ** 2 for yi in y)
    r2 = 1.0 - ss_res / ss_tot
    rmse = math.sqrt(ss_res / n)

    results = {
        "n": n,
        "mean_t": mean_t,
        "mean_y": mean_y,
        "std_t": std_t,
        "std_y": std_y,
        "slope": slope,
        "intercept": intercept,
        "r2": r2,
        "rmse": rmse,
    }

    os.makedirs(OUT_DIR, exist_ok=True)

    with open(os.path.join(OUT_DIR, "results.json"), "w", encoding="utf-8") as handle:
        json.dump(results, handle, ensure_ascii=False, indent=2)
        handle.write("\n")

    plot_data = {"t": t, "y": y, "fit": fit}
    with open(os.path.join(OUT_DIR, "plot_data.json"), "w", encoding="utf-8") as handle:
        json.dump(plot_data, handle, ensure_ascii=False)
        handle.write("\n")

    fig, ax = plt.subplots(figsize=(6.0, 4.0), dpi=100)
    ax.scatter(t, y, s=12, color="#1f77b4", label="y (observed)")
    ax.plot(t, fit, color="#d62728", linewidth=1.6, label="OLS fit")
    ax.set_xlabel("t")
    ax.set_ylabel("y")
    ax.set_title("y vs t")
    ax.legend(loc="upper left", fontsize=8, frameon=False)
    fig.tight_layout()
    fig.savefig(os.path.join(OUT_DIR, "figure.png"), dpi=100)
    plt.close(fig)

    print(json.dumps(results, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
