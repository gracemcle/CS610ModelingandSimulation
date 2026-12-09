"""Discrete event simulation of juvenile salmon passing Lower Granite Dam.

Fish arrive at the forebay, wait (with predation risk), pick a passage
(unmodified spill bay, RSW, turbine, or juvenile bypass system), survive or
die according to route survival, then either leave through the tailrace
(with predation risk) or travel through the bypass to the fish facility
(cooper_refactor.JuvenileFishFacility). Bypassed fish wait in the facility's
raceway for the next barge, which takes them downstream (alexa.BargeTransport).
Only JBS fish are barged. The few that are tagged at the facility are trucked
to release with the same class (config/truck_default.json).

Each component reads its own JSON config (see config/):
    passage_default.json   built from the PNNL-29052 report by build_default_configs.py
    facility_default.json  fish facility
    barge_default.json     barge transport
    truck_default.json     truck for fish tagged at the facility

All times are in hours.
"""

import argparse
import json
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
import simpy
from functools import partial, wraps
from scipy import optimize, stats

from alexa import BargeTransport
from cooper_refactor import JuvenileFishFacility

PROJECT_DIR = Path(__file__).resolve().parents[1]

DIAG = False
CONFIG_DIR = Path(__file__).resolve().parent.parent / "config"
PASSAGE_CONFIG = CONFIG_DIR / "passage_default.json"
FACILITY_CONFIG = CONFIG_DIR / "facility_default.json"
BARGE_CONFIG = CONFIG_DIR / "barge_default.json"
TRUCK_CONFIG = CONFIG_DIR / "truck_default.json"

PASSAGES = ("Spillway", "RSW", "JBS", "Turbine")


def load_config(path=PASSAGE_CONFIG):
    with open(path) as f:
        return json.load(f)

def trace(env, callback):
    """Replace the step() method of env with a tracing function that calls callbacks"""
    
    def get_wrapper(env_step, callback):
        @wraps(env_step)
        def tracing_step():
            if len(env._queue):
                t, prio, eid, event = env._queue[0]
                callback(t, prio, eid, event)
            return env_step()
        return tracing_step
    
    env.step = get_wrapper(env.step, callback)


def gather_trace(t, prio, eid, event):
    trace_dir = "/home/grace/Develop/cs610_ms/project2/trace/trace.log"
    
    with open(trace_dir, "a") as f:
        f.write(f"{t} {prio} {eid} {event} \n")
    
    # data.append((t, eid, type(event)))
    
# Random draws

class TruncatedLognormal:
    """Lognormal fitted to a published median and mean, shifted to start at
    `floor` and truncated at `hi`. The spread is solved so that the mean after
    truncation equals the published mean. Built once, then sampled many times."""

    def __init__(self, floor, mean, median, hi):
        m, med = mean - floor, median - floor
        if med <= 0 or m <= med:
            raise ValueError("need floor < median < mean for a right-skewed lognormal")
        a = np.log((hi - floor) / med)

        def mean_error(s):  # truncated mean minus the published mean
            return (med * np.exp(s * s / 2) * stats.norm.cdf(a / s - s)
                    / stats.norm.cdf(a / s)) - m

        # truncation lowers the mean, so start at the untruncated spread and widen
        low = high = np.sqrt(2 * np.log(m / med))
        while mean_error(high) < 0:
            low, high = high, high + 0.05
            if high > 10:
                raise ValueError("mean is too large for this median and max")
        sigma = optimize.brentq(mean_error, low, high) if high > low else low
        self.dist = stats.lognorm(s=sigma, scale=med, loc=floor)
        self.lo, self.hi = self.dist.cdf(floor), self.dist.cdf(hi)

    @classmethod
    def from_config(cls, d):
        return cls(d["min"], d["mean"], d["median"], d["max"])

    def sample(self, rng):
        return float(self.dist.ppf(rng.uniform(self.lo, self.hi)))


def eaten(rng, hazard, time_exposed):
    """True if the fish is eaten, with risk rising with time exposed."""
    return rng.random() < 1 - np.exp(-hazard * time_exposed)


# Fish

@dataclass
class Fish:
    id: int
    species: str
    t_arrive: float
    pit_tagged: bool = False  # decided when the fish is generated
    passage: str = ""
    period: str = "" # "day" or "night" when it passed the dam
    gatewell: int = -1
    alive: bool = True
    fate: str = "" # where it ended up, or where it died ("" until it gets there)
    location: str = "" # where it is now (or where it died); updated at each stage
    times: dict = field(default_factory=dict)
    # Fish facility (Cooper)
    pit_detected: bool = False
    arrival_time: float = 0.0 # time it reached the facility
    destination: str = "" # where it physically goes
    cause_of_death: str = ""
    wait_separator: float = 0.0
    separating_time: float = 0.0
    wait_sample: float = 0.0
    is_sampled: bool = False
    handling: str = "" # sample-room outcome (PNNL Table 3.2 steps)
    newly_tagged: bool = False # tagged in the facility
    tag_lost: bool = False # facility tag lost before release
    surgeon: int = -1 # surgeon who tagged it, in that day's session
    raceway_in: float = 0.0 # time it is in the raceway
    raceway_out: float = 0.0 # time out of the raceway
    # Transport (Alexa): barge, or truck for fish tagged at the facility
    transport_method: str = ""
    loading_wait: float = 0.0
    barge_loaded_time: float = 0.0
    barge_departure_time: float = 0.0
    barge_arrival_time: float = 0.0
    released_time: float = 0.0
    direct_survived: bool = True
    delayed_survived: bool = True
    
    # Trace History
    history: list = field(default_factory=list, repr=False)
    _env: object = field(default=None, repr=False)
    
    TRACKED = {"location", "alive", "fate", "passage", "destination"}
    
    def __setattr__(self, name: str, value: Any) -> None:
        if name in self.TRACKED and self._env is not None:
            self.history.append((self._env.now, name, value))
        object.__setattr__(self, name, value)

    def die(self, where):
        self.alive = False
        self.fate = f"died_{where}"


# Juvenile bypass system

class Gatewell:
    def __init__(self, env, gid, n_orifices=2):
        self.id = gid
        self.fish = simpy.FilterStore(env) # fish inside
        self.orifice = simpy.Resource(env, capacity=n_orifices) # open orifices
        self.max_count = 0


class JBS:
    """Gatewell -> orifice -> collection channel -> flume -> fish facility.

    Screen guidance is not drawn here. The route choice already split
    powerhouse fish into JBS vs. turbine using the JSON data.
    """

    def __init__(self, env, rng, cfg, facility):
        self.env = env
        self.rng = rng
        self.gatewells = [Gatewell(env, g, cfg["n_orifices"])
                          for g in range(cfg["n_gatewells"])]
        self.search_rate = cfg["search_rate_per_h"] # orifice finds per hour, uncrowded
        self.crowding_k = cfg["crowding_k"] # how much crowding slows the search
        self.pass_time = cfg["pass_time_h"]
        self.channel_time = cfg["channel_time_h"]
        self.flume_time = cfg["flume_time_h"]
        self.facility = facility

    def bypass_to_facility(self, fish):
        env, rng = self.env, self.rng
        gw = self.gatewells[rng.integers(len(self.gatewells))]
        fish.gatewell = gw.id
        fish.location = "gatewell"
        fish.times["gatewell_in"] = env.now
        yield gw.fish.put(fish)
        gw.max_count = max(gw.max_count, len(gw.fish.items))

        rate = self.search_rate / (1 + self.crowding_k * len(gw.fish.items))
        yield env.timeout(rng.exponential(1 / rate))

        with gw.orifice.request() as req:
            yield req
            yield env.timeout(self.pass_time)

        yield gw.fish.get(lambda f: f is fish)
        fish.times["gatewell_out"] = env.now
        fish.location = "collection_channel"  # channel and flume to the facility

        yield env.timeout(self.channel_time + self.flume_time)
        fish.times["facility"] = env.now
        yield env.process(self.facility.process_fish(fish))


# Dam

class Dam:
    def __init__(self, env, config, rng,
                 facility_config=FACILITY_CONFIG, barge_config=BARGE_CONFIG,
                 truck_config=TRUCK_CONFIG):
        self.env = env
        self.config = config
        self.rng = rng
        self.species = config["species"]
        self.hazard = config["predation_hazard_per_h"]
        self.day_start = config["daylight_hours"]["start"]
        self.day_end = config["daylight_hours"]["end"]

        self.barge = BargeTransport(env, barge_config, rng=rng)
        self.truck = BargeTransport(env, truck_config, rng=rng, name="truck")
        self.facility = JuvenileFishFacility(env, rng, facility_config,
                                             barge=self.barge, truck=self.truck)
        self.jbs = JBS(env, rng, config["jbs"], self.facility)

        # Build time distributions once per species
        self.forebay_dist = {sp: TruncatedLognormal.from_config(c["forebay_time_h"])
                             for sp, c in self.species.items()}
        self.tailrace_dist = {sp: TruncatedLognormal.from_config(c["tailrace_time_h"])
                              for sp, c in self.species.items()}

        # Route survival for this run. The published SE is uncertainty in the
        # estimate, so draw it once per run (not once per fish), then clip to [0, 1].
        self.survival = {}
        for sp, c in self.species.items():
            self.survival[sp] = {}
            for passage, est in c["passage_survival"].items():
                s = rng.normal(est["estimate"], est["se"]) \
                    if config["sample_survival_uncertainty"] else est["estimate"]
                self.survival[sp][passage] = float(np.clip(s, 0, 1))

    def is_daytime(self, t_hours):
        return self.day_start <= (t_hours % 24) < self.day_end

    def choose_passage(self, species, period):
        shares = self.species[species]["passage_share"][period]
        names = list(shares)
        p = np.array([shares[n] for n in names], dtype=float)
        return str(self.rng.choice(names, p=p / p.sum()))

    def pass_fish(self, fish):
        """Process for one fish from forebay arrival to its fate."""
        env, rng, sp = self.env, self.rng, fish.species
        fish.location = "forebay"

        # Forebay: wait, with predation risk
        t = self.forebay_dist[sp].sample(rng)
        diag(env, fish, f"waits {t:.2f} h in the forebay")
        yield env.timeout(t)
        if eaten(rng, self.hazard["forebay"], t):
            fish.die("forebay")
            diag(env, fish, "was eaten in the forebay")
            return

        # Route choice uses the time of day when the fish actually reaches the dam
        fish.period = "day" if self.is_daytime(env.now) else "night"
        fish.passage = self.choose_passage(sp, fish.period)
        fish.times["dam_pass"] = env.now
        diag(env, fish, f"passes via {fish.passage} ({fish.period})")

        if rng.random() > self.survival[sp][fish.passage]:
            fish.die(fish.passage)
            diag(env, fish, f"died passing the {fish.passage}")
            return

        # Bypassed fish go to the facility instead of the tailrace, then onto the
        # barge at its next departure. The facility sets the fate (barged,
        # trucked, died_facility, ...).
        if fish.passage == "JBS":
            yield env.process(self.jbs.bypass_to_facility(fish))
            diag(env, fish, f"left the fish facility: {fish.fate}")
            return

        # Tailrace: leave the dam area, with predation risk
        fish.location = "tailrace"
        t = self.tailrace_dist[sp].sample(rng)
        yield env.timeout(t)
        if eaten(rng, self.hazard["tailrace"], t):
            fish.die("tailrace")
            diag(env, fish, "was eaten in the tailrace")
            return
        fish.fate = "downstream"
        fish.location = "downstream"
        fish.times["tailrace_out"] = env.now
        diag(env, fish, "left the tailrace")


# Arrivals, run, summary

def arrivals(env, dam, all_fish, species, n_fish, mean_interarrival):
    rng = dam.rng
    tag_rate = dam.species[species]["pit_tag_rate"]
    for i in range(n_fish):
        yield env.timeout(rng.exponential(mean_interarrival))
        fish = Fish(id=i, species=species, t_arrive=env.now,
                    pit_tagged=bool(rng.random() < tag_rate),
                    _env=env)
        all_fish.append(fish)
        env.process(dam.pass_fish(fish))
        
def arrivals_ongoing(env, dam, all_fish, species, n_fish, mean_interarrival):
    rng = dam.rng
    tag_rate = dam.species[species]["pit_tag_rate"]
    i = 0
    while(True):
        yield env.timeout(rng.exponential(mean_interarrival))
        fish = Fish(id=i, species=species, t_arrive=env.now,
                    pit_tagged=bool(rng.random() < tag_rate), 
                    _env=env)
        all_fish.append(fish)
        env.process(dam.pass_fish(fish))
        i += 1


def diag(env, fish, msg):
    if DIAG:
        print(f"{env.now:7.2f}  Fish {fish.id:>4}  {msg}")

def dump_fish_trace(all_fish, path):
    with open(path, "w+") as f:
        for fish in all_fish:
            for t, field, value in fish.history:
                json_obj = {
                    "id": fish.id,
                    "time": t,
                    "field": field,
                    "value": value
                }
                f.write(json.dumps(json_obj))
                f.write("\n")

def run(config, species=None, n_fish=None, n_hours=None, mean_interarrival=None, start_hour=None,
        seed=42, facility_config=FACILITY_CONFIG, barge_config=BARGE_CONFIG, run_until=None,
        truck_config=TRUCK_CONFIG, do_trace=False, trace_name="trace"):
    """Run one replication. Arguments left as None come from config["arrivals"]."""
    arr = config["arrivals"]
    species = species or arr["species"]
    n_fish = n_fish or arr["n_fish"]
    n_hours = n_hours or arr["n_hours"]
    mean_interarrival = mean_interarrival or arr["mean_interarrival_h"]
    start_hour = arr["start_hour"] if start_hour is None else start_hour
    
    rng = np.random.default_rng(seed)
    env = simpy.Environment(initial_time=start_hour)
    dam = Dam(env, config, rng, facility_config, barge_config, truck_config)
    all_fish = []
    if run_until:
        env.process(arrivals_ongoing(env, dam, all_fish, species, n_fish, mean_interarrival))
        env.run(until=n_hours)
    else:
        env.process(arrivals(env, dam, all_fish, species, n_fish, mean_interarrival))
        env.run()
        
    if do_trace:
        dump_fish_trace(all_fish, PROJECT_DIR / f"trace/{trace_name}.log")
        
    return dam, all_fish


def passage_efficiency(fish_list):
    """Spill, fish and guidance efficiency for fish that reached the dam face.

    SPE = spillway (spill bays + RSW) / all passage
    FPE = non-turbine routes (spill bays + RSW + JBS) / all passage
    FGE = JBS / powerhouse (JBS + turbine)
    Each comes with a binomial standard error.
    """
    c = Counter(f.passage for f in fish_list if f.passage)
    spill = c["Spillway"] + c["RSW"]
    powerhouse = c["JBS"] + c["Turbine"]
    total = spill + powerhouse

    def ratio(k, n):
        if n == 0:
            return float("nan"), float("nan"), 0
        p = k / n
        return p, np.sqrt(p * (1 - p) / n), n

    return {
        "SPE": ratio(spill, total),
        "FPE": ratio(spill + c["JBS"], total),
        "FGE": ratio(c["JBS"], powerhouse),
    }


def print_efficiency(all_fish, published):
    """Compare simulated efficiencies with the published ones (Table 4.2)."""
    groups = {"all": all_fish}
    for period in ("day", "night"):
        groups[period] = [f for f in all_fish if f.period == period]

    print("\nPassage efficiency (estimate ± SE):")
    print(f"  {'metric':<6} {'all':>16} {'day':>16} {'night':>16} {'published':>10}")
    results = {g: passage_efficiency(fl) for g, fl in groups.items()}
    for metric in ("SPE", "FPE", "FGE"):
        cells = [f"{results[g][metric][0]:.3f} ± {results[g][metric][1]:.3f}"
                 for g in groups]
        pub = published.get(metric)
        pub_txt = f"{pub['estimate']:.3f}" if pub is not None else "-"
        print(f"  {metric:<6} {cells[0]:>16} {cells[1]:>16} {cells[2]:>16} {pub_txt:>10}")


def summarize(dam, all_fish, species="CH1"):
    n = len(all_fish)
    tagged = sum(f.pit_tagged for f in all_fish)
    print(f"Fish simulated: {n} ({tagged} PIT tagged, "
          f"rate {dam.species[species]['pit_tag_rate']})")
    print("\nFates:")
    # Fish with no fate yet were still on their way when the run ended
    # (--until); show where they were
    for fate, k in sorted(Counter(f.fate or f"in_progress:{f.location}"
                                  for f in all_fish).items()):
        print(f"  {fate:<32} {k:>6}  ({k / n:.3f})")

    print("\nSurvival by passage (dam passage only, excludes forebay and facility deaths):")
    passed = [f for f in all_fish if f.passage]
    for p in PASSAGES:
        group = [f for f in passed if f.passage == p]
        if group:
            alive = sum(f.fate != f"died_{p}" for f in group)
            print(f"  {p:<10} n={len(group):>5}  survival={alive / len(group):.3f}")

    print("\nPassage share, day vs night:")
    for period in ("day", "night"):
        group = [f for f in passed if f.period == period]
        if group:
            c = Counter(f.passage for f in group)
            shares = ", ".join(f"{p} {c[p] / len(group):.2f}" for p in PASSAGES)
            print(f"  {period:<6} n={len(group):>5}  {shares}")

    print_efficiency(all_fish, dam.species[species]["published_efficiency"])

    waits = [f.times["gatewell_out"] - f.times["gatewell_in"]
             for f in all_fish if "gatewell_out" in f.times]
    if waits:
        print(f"\nGatewell wait: median {np.median(waits):.2f} h, "
              f"mean {np.mean(waits):.2f} h; "
              f"max fish in one gatewell {max(g.max_count for g in dam.jbs.gatewells)}")

    # dam.facility.summarize()
    # dam.truck.summarize()
    # dam.barge.summarize()


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Lower Granite Dam juvenile salmon passage simulation")
    ap.add_argument("--passage-config", default=PASSAGE_CONFIG)
    ap.add_argument("--facility-config", default=FACILITY_CONFIG)
    ap.add_argument("--barge-config", default=BARGE_CONFIG)
    ap.add_argument("--truck-config", default=TRUCK_CONFIG)
    ap.add_argument("--species", help="CH1 or STH (default: from passage config)")
    ap.add_argument("--n-fish", type=int)
    ap.add_argument("--until", action='store_true')
    ap.add_argument("--n-hours", type=int)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--trace", action='store_true')
    ap.add_argument("--trace-name", default="trace")
    args = ap.parse_args()

    config = load_config(args.passage_config)
    species = args.species or config["arrivals"]["species"]
    dam, all_fish = run(config, species=species, n_fish=args.n_fish, n_hours=args.n_hours, seed=args.seed,
                        facility_config=args.facility_config,
                        barge_config=args.barge_config, run_until=args.until,
                        truck_config=args.truck_config,
                        do_trace=args.trace,
                        trace_name=args.trace_name)
    summarize(dam, all_fish, species)
