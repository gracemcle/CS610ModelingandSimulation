"""Write one trace per scenario and compare the scenarios over many seeds.

Run from anywhere: python project2/src/run_experiments.py
"""
import numpy as np

from passage import CONFIG_DIR, PROJECT_DIR, load_config, run

SCENARIOS = ("baseline", "no_rsw", "high_predation", "small_orifice", "large_orifice")
ROUTES = ("Spillway", "RSW", "JBS", "Turbine")
REPS, N_FISH = 200, 1000


def replicate(config, seed):
    _, fish = run(config, n_fish=N_FISH, seed=seed)
    passed = [f for f in fish if f.passage]
    jbs = [f for f in passed if "gatewell_out" in f.times]
    spill = [f for f in passed if f.passage != "JBS"]
    m = {
        # lived through the route and, if not bypassed, the tailrace
        "dam survival": np.mean([f.fate not in (f"died_{f.passage}", "died_tailrace") for f in passed]),
        "alive at end": np.mean([f.alive for f in fish]),
        "died in tailrace": np.mean([f.fate == "died_tailrace" for f in passed]),
        "gatewell h (median)": np.median([f.times["gatewell_out"] - f.times["gatewell_in"] for f in jbs]),
        "JBS: dam to facility h": np.mean([f.times["facility"] - f.times["dam_pass"] for f in jbs]),
        "JBS: arrival to facility h": np.mean([f.times["facility"] - f.t_arrive for f in jbs]),
        "other: arrival to exit h": np.mean([f.times["tailrace_out"] - f.t_arrive
                                             for f in spill if "tailrace_out" in f.times]),
    }
    for r in ROUTES:
        m[f"share {r}"] = np.mean([f.passage == r for f in passed])
    return m


if __name__ == "__main__":
    (PROJECT_DIR / "trace").mkdir(exist_ok=True)
    results = {}
    for name in SCENARIOS:
        config = load_config(CONFIG_DIR / f"passage_{name}.json")
        run(config, do_trace=True, trace_name=f"trace_{name}")
        reps = [replicate(config, seed) for seed in range(REPS)]
        results[name] = {k: np.array([r[k] for r in reps]) for k in reps[0]}

    print(f"Mean over {REPS} seeds x {N_FISH} fish (+/- 95% CI)\n")
    print(f"{'':<28}" + "".join(f"{n:>18}" for n in SCENARIOS))
    for k in results["baseline"]:
        cells = (f"{v[k].mean():.3f} +/-{1.96 * v[k].std(ddof=1) / np.sqrt(REPS):.3f}"
                 for v in results.values())
        print(f"{k:<28}" + "".join(f"{c:>18}" for c in cells))
