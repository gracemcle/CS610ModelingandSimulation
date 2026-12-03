"""Discrete event simulation of juvenile salmon passing Lower Granite Dam.

Fish arrive at the forebay, wait (with predation risk), pick a passage
(unmodified spill bay, RSW, turbine, or juvenile bypass system), survive or
die according to route survival, then either leave through the tailrace
(with predation risk) or travel through the bypass to the fish facility.

All times are in hours.
"""

import json
import sys
from collections import Counter
from dataclasses import dataclass, field

import numpy as np
import simpy
from scipy import stats

# from cooper_refactor import JuvenileFishFacility

DIAG = False
REPORT_PATH = "/home/grace/Develop/cs610_ms/project2/config/pnnl29052_full_report.json"

rng = np.random.default_rng(seed=42)

# Passage names used in the figure data -> row names in Table ES.3
SURVIVAL_KEY = {
    "Spillway": "Unmodified Spill Bay",
    "RSW": "Removable Spillway Weir",
    "JBS": "Juvenile Bypass System",
    "Turbine": "Turbine",
}

# Predation hazard per hour by location (placeholders to calibrate)
PREDATION_HAZARD = {"forebay": 0.002, "tailrace": 0.05}

DAY_START, DAY_END = 6, 20  # daylight hours on a 24 h clock


# Configuration

def build_passage_table(figure_data):
    """Flatten Figure 4.6/4.8 data into {"day": {passage: share}, "night": {...}}.

    Each figure entry is a route (e.g. spillway or powerhouse) holding the fish
    share of each passage inside it. "Flow" is the route's share of water, not
    fish, so it is dropped. Choosing a route and then a passage within it is
    the same as one draw over all passages, so we flatten the two levels.
    """
    table = {"day": {}, "night": {}}
    for entry in figure_data:
        for period in ("day", "night"):
            for passage, share in entry[period].items():
                if passage != "Flow":
                    table[period][passage] = table[period].get(passage, 0) + share
    return table


def configure(path=REPORT_PATH):
    with open(path) as f:
        report = json.load(f)

    figures = {"CH1": report["figures"]["4.6"]["data"],   # yearling Chinook
               "STH": report["figures"]["4.8"]["data"]}   # steelhead
    survival = report["tables"]["ES.3"]["data"]           # route-specific survival
    times = report["tables"]["4.3"]["data"]               # forebay and tailrace times
    efficiency = report["tables"]["4.2"]["data"]          # published SPE, FGE, FPE

    config = {}
    for species, figure_data in figures.items():
        config[species] = {
            "passage_share": build_passage_table(figure_data),
            "passage_survival": survival[species],
            "forebay_time": times[species]["forebay"],
            "tailrace_time": times[species]["tailrace"],
            "published_efficiency": efficiency[species],
        }
    config["route_passage_course"] = report["tables"]["4.1"]["data"]
    return config


# Random draws

class TruncatedLognormal:
    """Lognormal fitted to a published median and mean, shifted to start at
    `floor` and truncated at `hi`. Built once, then sampled many times."""

    def __init__(self, floor, mean, median, hi):
        m, med = mean - floor, median - floor
        if med <= 0 or m <= med:
            raise ValueError("need floor < median < mean for a right-skewed lognormal")
        sigma = np.sqrt(2 * np.log(m / med))
        self.dist = stats.lognorm(s=sigma, scale=med, loc=floor)
        self.lo, self.hi = self.dist.cdf(floor), self.dist.cdf(hi)

    @classmethod
    def from_table(cls, d):
        return cls(d["range_h"]["min"], d["mean"], d["median"], d["range_h"]["max"])

    def sample(self):
        return float(self.dist.ppf(rng.uniform(self.lo, self.hi)))


def is_daytime(t_hours):
    return DAY_START <= (t_hours % 24) < DAY_END


def eaten(hazard, time_exposed):
    """True if the fish is eaten, with risk rising with time exposed."""
    return rng.random() < 1 - np.exp(-hazard * time_exposed)


# Fish

@dataclass
class Fish:
    id: int
    species: str
    t_arrive: float
    passage: str = ""
    period: str = "" # "day" or "night" when it passed the dam
    gatewell: int = -1
    alive: bool = True
    fate: str = "" # where it ended up, or where it died
    times: dict = field(default_factory=dict)
    pit_tagged: bool = False
    pit_detected: bool = False
    arrival_time: float = 0.0
    destination: str = "" # where it physically goes
    cause_of_death: str = ""
    wait_separator: float = 0.0
    separating_time: float = 0.0
    wait_sample: float = 0.0
    is_sampled: bool = False
    raceway_in: float = 0.0 # time it is in the raceway
    raceway_out: float = 0.0 # time out of the raceway
      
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
    """Gatewell -> orifice -> collection channel -> flume -> facility (ALEXA, COOPER PART).

    Screen guidance is not drawn here. The route choice already split
    powerhouse fish into JBS vs. turbine using the JSON data.
    """

    def __init__(self, env, n_gatewells=18, search_rate=0.5, crowding_k=0.001,
                 pass_time=5 / 3600, channel_time=0.1, flume_time=0.15):
        self.env = env
        self.gatewells = [Gatewell(env, g) for g in range(n_gatewells)]
        self.search_rate = search_rate # orifice finds per hour, uncrowded
        self.crowding_k = crowding_k # how much crowding slows the search
        self.pass_time = pass_time
        self.channel_time = channel_time
        self.flume_time = flume_time
        self.facility = []

    def bypass_to_facility(self, fish, facility):
        env = self.env
        gw = self.gatewells[rng.integers(len(self.gatewells))]
        fish.gatewell = gw.id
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

        yield env.timeout(self.channel_time + self.flume_time)
        fish.times["facility"] = env.now
        
        facility.append(fish)
        # self.facility.process_fish(fish)
        # cooper
        
        
        

# Dam

class Dam:
    def __init__(self, env, config, sample_survival_uncertainty=True):
        self.env = env
        self.config = config
        self.jbs = JBS(env)
        self.facility = []

        # Build time distributions once per species
        self.forebay_dist = {sp: TruncatedLognormal.from_table(c["forebay_time"])
                             for sp, c in self._species()}
        self.tailrace_dist = {sp: TruncatedLognormal.from_table(c["tailrace_time"])
                              for sp, c in self._species()}

        # Route survival for this run. The published SE is uncertainty in the
        # estimate, so draw it once per run (not once per fish), then clip to [0, 1].
        self.survival = {}
        for sp, c in self._species():
            self.survival[sp] = {}
            for passage, key in SURVIVAL_KEY.items():
                est = c["passage_survival"][key]["VIPRE"]
                s = rng.normal(est["estimate"], est["se"]) if sample_survival_uncertainty \
                    else est["estimate"]
                self.survival[sp][passage] = float(np.clip(s, 0, 1))

    def _species(self):
        return [(sp, c) for sp, c in self.config.items() if sp in ("CH1", "STH")]

    def choose_passage(self, species, period):
        shares = self.config[species]["passage_share"][period]
        names = list(shares)
        p = np.array([shares[n] for n in names], dtype=float)
        return str(rng.choice(names, p=p / p.sum()))

    def pass_fish(self, fish):
        """Process for one fish from forebay arrival to its fate."""
        env, sp = self.env, fish.species

        # Forebay: wait, with predation risk
        t = self.forebay_dist[sp].sample()
        diag(env, fish, f"waits {t:.2f} h in the forebay")
        yield env.timeout(t)
        if eaten(PREDATION_HAZARD["forebay"], t):
            fish.die("forebay")
            diag(env, fish, "was eaten in the forebay")
            return

        # Route choice uses the time of day when the fish actually reaches the dam
        fish.period = "day" if is_daytime(env.now) else "night"
        fish.passage = self.choose_passage(sp, fish.period)
        fish.times["dam_pass"] = env.now
        diag(env, fish, f"passes via {fish.passage} ({fish.period})")

        if rng.random() > self.survival[sp][fish.passage]:
            fish.die(fish.passage)
            diag(env, fish, f"died passing the {fish.passage}")
            return

        # Bypassed fish go to the facility instead of the tailrace
        if fish.passage == "JBS":
            yield env.process(self.jbs.bypass_to_facility(fish, self.facility))
            fish.fate = "facility"
            diag(env, fish, "reached the fish facility")
            return

        # Tailrace: leave the dam area, with predation risk
        t = self.tailrace_dist[sp].sample()
        yield env.timeout(t)
        if eaten(PREDATION_HAZARD["tailrace"], t):
            fish.die("tailrace")
            diag(env, fish, "was eaten in the tailrace")
            return
        fish.fate = "downstream"
        fish.times["tailrace_out"] = env.now
        diag(env, fish, "left the tailrace")


# Arrivals, run, summary

def arrivals(env, dam, all_fish, species, n_fish, mean_interarrival):
    for i in range(n_fish):
        yield env.timeout(rng.exponential(mean_interarrival))
        fish = Fish(id=i, species=species, t_arrive=env.now)
        all_fish.append(fish)
        env.process(dam.pass_fish(fish))


def diag(env, fish, msg):
    if DIAG:
        print(f"{env.now:7.2f}  Fish {fish.id:>4}  {msg}")


def run(config, species="CH1", n_fish=10_000, mean_interarrival=0.01,
        start_hour=0.0):
    env = simpy.Environment(initial_time=start_hour)
    dam = Dam(env, config)
    all_fish = []
    env.process(arrivals(env, dam, all_fish, species, n_fish, mean_interarrival))
    env.run()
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
    print(f"Fish simulated: {n}")
    print("\nFates:")
    for fate, k in sorted(Counter(f.fate for f in all_fish).items()):
        print(f"  {fate:<20} {k:>6}  ({k / n:.3f})")

    print("\nSurvival by passage (dam passage only, excludes forebay deaths):")
    passed = [f for f in all_fish if f.passage]
    for p in SURVIVAL_KEY:
        group = [f for f in passed if f.passage == p]
        if group:
            alive = sum(f.fate != f"died_{p}" for f in group)
            print(f"  {p:<10} n={len(group):>5}  survival={alive / len(group):.3f}")

    print("\nPassage share, day vs night:")
    for period in ("day", "night"):
        group = [f for f in passed if f.period == period]
        if group:
            c = Counter(f.passage for f in group)
            shares = ", ".join(f"{p} {c[p] / len(group):.2f}" for p in SURVIVAL_KEY)
            print(f"  {period:<6} n={len(group):>5}  {shares}")

    print_efficiency(all_fish, dam.config[species]["published_efficiency"])

    waits = [f.times["gatewell_out"] - f.times["gatewell_in"]
             for f in all_fish if "gatewell_out" in f.times]
    if waits:
        print(f"\nGatewell wait: median {np.median(waits):.2f} h, "
              f"mean {np.mean(waits):.2f} h; "
              f"max fish in one gatewell {max(g.max_count for g in dam.jbs.gatewells)}")


if __name__ == "__main__":
    path = sys.argv[1] if len(sys.argv) > 1 else REPORT_PATH
    config = configure(path)
    species = "CH1"
    dam, all_fish = run(config, species=species, n_fish=1_000, mean_interarrival=0.01)
    summarize(dam, all_fish, species)