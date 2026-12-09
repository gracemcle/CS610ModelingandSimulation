"""Charts for the experiments and for checking the defaults against PNNL-29052.

Run from anywhere: uv run python project2/src/generate_charts.py
Writes PNG files to project2/charts/.
"""
import json

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np

from passage import CONFIG_DIR, PROJECT_DIR, load_config, run

CHART_DIR = PROJECT_DIR / "charts"
REPS, N_FISH = 100, 1000
ROUTES = ("Spillway", "RSW", "JBS", "Turbine")
BLUE, ORANGE, AQUA, INK = "#2a78d6", "#eb6834", "#1baf7a", "#52514e"
BASE = ("Baseline", BLUE, "-")

plt.rcParams.update({"axes.spines.top": False, "axes.spines.right": False,
                     "axes.grid": True, "axes.axisbelow": True, "grid.color": "#e6e5e1", "lines.linewidth": 2,
                     "legend.frameon": False, "savefig.dpi": 160})


def simulate(name):
    """All fish from every replication of one scenario, one list per seed."""
    config = load_config(CONFIG_DIR / f"passage_{name}.json")
    return [run(config, n_fish=N_FISH, seed=seed)[1] for seed in range(REPS)]


def pooled(reps):
    return [f for fish in reps for f in fish]


def dam_death_hours(fish):
    """Hours from forebay arrival to death at the dam face or tailrace (inf if it lived)."""
    if fish.fate in (f"died_{fish.passage}", "died_tailrace"):
        return next(t for t, k, v in fish.history if k == "alive" and not v) - fish.t_arrive
    return np.inf


def save(fig, name):
    fig.tight_layout()
    fig.savefig(CHART_DIR / name)
    plt.close(fig)


def survival_axes(ax, data, series, hours):
    """% of fish that reached the dam and are still alive, by hours since arrival."""
    for key, (label, color, style) in series.items():
        died = np.sort([dam_death_hours(f) for f in pooled(data[key]) if f.passage])
        y = 100 * (1 - np.searchsorted(died, hours, side="right") / len(died))
        ax.plot(hours, y, color=color, ls=style, label=f"{label} ({y[-1]:.1f}% at {hours[-1]:.0f} h)")
    ax.set(xlabel="Hours since arriving in the forebay", ylabel="Fish still alive (%)",
           xlim=(0, hours[-1]))
    ax.legend(loc="lower left")


def chart_no_rsw(data):
    fig, (a, b) = plt.subplots(1, 2, figsize=(12, 4.5))
    series = {"baseline": BASE, "no_rsw": ("No RSW", ORANGE, "--")}
    survival_axes(a, data, series, np.linspace(0, 72, 721))
    a.set_title("Dam survival over time")
    x = np.arange(len(ROUTES))
    for offset, (key, (label, color, _)) in zip((-0.2, 0.2), series.items()):
        passed = [f.passage for f in pooled(data[key]) if f.passage]
        share = [100 * passed.count(r) / len(passed) for r in ROUTES]
        b.bar_label(b.bar(x + offset, share, 0.38, color=color, label=label), fmt="%.0f%%")
    b.set_xticks(x, ROUTES)
    b.set(title="Where the fish went", ylabel="Share of fish reaching the dam (%)")
    b.grid(axis="x", visible=False)
    b.legend()
    save(fig, "no_rsw.png")


def chart_predation(data):
    fig, ax = plt.subplots(figsize=(8, 4.5))
    survival_axes(ax, data, {"baseline": BASE,
                             "high_predation": ("Eddies + predators", ORANGE, "--")},
                  np.linspace(0, 72, 721))
    ax.set_title("Dam survival with tailrace eddies and predators")
    save(fig, "high_predation.png")


def chart_orifice(data):
    series = {"baseline": BASE, "small_orifice": ("Small orifice", ORANGE, "--"),
              "large_orifice": ("Large orifice", AQUA, "-.")}
    panels = (("Gatewell to facility", "dam_pass", 12), ("Forebay arrival to facility", None, 48))
    fig, axes = plt.subplots(1, 2, figsize=(12, 4.5))
    for ax, (title, start, end) in zip(axes, panels):
        hours = np.linspace(0, end, 500)
        for key, (label, color, style) in series.items():
            took = np.sort([f.times["facility"] - (f.times[start] if start else f.t_arrive)
                            for f in pooled(data[key]) if "facility" in f.times])
            ax.plot(hours, 100 * np.searchsorted(took, hours) / len(took), color=color, ls=style,
                    label=f"{label} (median {np.median(took):.1f} h)")
        ax.set(title=title, xlabel="Hours", ylabel="Bypassed fish that have arrived (%)",
               xlim=(0, end), ylim=(0, 100))
        ax.legend(loc="lower right")
    save(fig, "orifice_size.png")


def compare(ax, title, labels, published, errors, reps_values):
    """Published value (with 95% CI) beside the simulated mean (with 95% range of runs)."""
    x = np.arange(len(labels))
    sim = np.array(reps_values)                       # (labels, seeds)
    mean = sim.mean(axis=1)
    spread = np.abs(np.percentile(sim, [2.5, 97.5], axis=1) - mean)
    ax.errorbar(x - 0.12, published, yerr=errors, fmt="D", color=INK, capsize=4, label="PNNL-29052")
    ax.errorbar(x + 0.12, mean, yerr=spread, fmt="o", color=BLUE, capsize=4, label="Simulated default")
    ax.set_xticks(x, labels)
    ax.set_xlim(-0.6, len(labels) - 0.4)
    ax.set_title(title)
    ax.grid(axis="x", visible=False)


def chart_validation(reps):
    tables = json.loads((CONFIG_DIR / "pnnl29052_full_report.json").read_text())

    def find(obj, key):
        if isinstance(obj, dict):
            if key in obj:
                return obj[key]
            return next((r for r in (find(v, key) for v in obj.values()) if r is not None), None)

    es2, es4, t43 = (find(tables, k)["data"] for k in ("ES.2", "ES.4", "4.3"))
    t43 = t43["CH1"]
    passed = [[f for f in fish if f.passage] for fish in reps]

    def share(*routes):
        return [100 * np.mean([f.passage in routes for f in p]) for p in passed]

    fig, ((a, b), (c, d)) = plt.subplots(2, 2, figsize=(12, 8.5))

    keys = ("unmodified_spill_bay", "RSW", "JBS", "turbine")
    pub = [es4["CH1"]["routes"][k] for k in keys]
    compare(a, "Route share, % (from model inputs)", ROUTES,
            [100 * p["proportion"] for p in pub], [196 * p["se"] for p in pub],
            [share(r) for r in ROUTES])

    metrics = ("spill_passage_efficiency", "fish_passage_efficiency")
    pub = [es2[m]["CH1"] for m in metrics]
    compare(b, "Passage efficiency, % (from model inputs)", ("SPE", "FPE"),
            [100 * p["estimate"] for p in pub], [196 * p["se"] for p in pub],
            [share("Spillway", "RSW"), share("Spillway", "RSW", "JBS")])

    pub = es2["dam_passage_survival"]["VIPRE"]["CH1"]
    survival = [100 * np.mean([np.isinf(dam_death_hours(f)) for f in p]) for p in passed]
    compare(c, "Dam passage survival, % (consistency check)", ("Yearling Chinook",),
            [100 * pub["estimate"]], [196 * pub["se"]], [survival])

    stages = (("Forebay", "forebay", None, "dam_pass"),
              ("Tailrace", "tailrace", "dam_pass", "tailrace_out"),
              ("Total", "project", None, "tailrace_out"))
    labels, published, errors, simulated = [], [], [], []
    for stat, func in (("median", np.median), ("mean", np.mean)):
        for label, key, start, end in stages:
            labels.append(f"{label}\n{stat}")
            published.append(t43[key][stat])
            errors.append(1.96 * t43[key]["se"] if stat == "mean" else 0)  # no SE for medians
            simulated.append([func([f.times[end] - (f.times[start] if start else f.t_arrive)
                                    for f in fish if end in f.times]) for fish in reps])
    compare(d, "Passage time, hours (fitted to PNNL times)", labels, published, errors, simulated)
    a.legend()
    save(fig, "validation_vs_pnnl.png")


if __name__ == "__main__":
    CHART_DIR.mkdir(exist_ok=True)
    names = ("baseline", "no_rsw", "high_predation", "small_orifice", "large_orifice")
    data = {name: simulate(name) for name in names}
    chart_no_rsw(data)
    chart_predation(data)
    chart_orifice(data)
    chart_validation(data["baseline"])
    print(f"Charts written to {CHART_DIR}")
