"""Task 3: Trapping and Tagging (Juvenile Fish Facility) (Cooper), refactored.

The facility is the JuvenileFishFacility class. It is built to sit at the end of
passage.JBS: once a fish has come down the flume, the JBS hands it over with

    yield env.process(self.facility.process_fish(fish))

Route through the facility:

  separator (passive bars: a fixed delay, no queue)
    |-- not sampled: PIT scan -> river. Only in the "collect_for_transport"
    |                operating mode do untagged fish go to the raceway instead,
    |                then the barge on the barge's departure schedule
    |-- sampled: post-collection holding tank, then the next morning's tagging
        session (PNNL-29052 section 3 procedure):
          anesthetist nets a batch of 15-25 fish, knocks them down one at a
          time (2-3 min) -> data station (tags assigned, weighed, measured,
          condition noted: the Table 3.2 screening) -> one of 2-4 surgeons in a
          preset order (30-40 s implant; blade under UV for 5 min afterwards)
          -> recovery bucket (3-6 fish) -> holding trough for 12-30 h
          -> post-tagging death / tag loss -> truck to the release site
          (config/truck_default.json).
        Sampled fish that are screened out at the data station go back through
        the normal PIT scan and routing.

Fish are passage.Fish objects. Settings come from config/facility_default.json.
All times are in hours. See cooper.py for the full task notes.
"""

import json
from collections import Counter
from pathlib import Path

import numpy as np
import simpy

from alexa import BargeTransport

DEFAULT_CONFIG = Path(__file__).resolve().parent.parent / "config" / "facility_default.json"
TRUCK_CONFIG = Path(__file__).resolve().parent.parent / "config" / "truck_default.json"


class TaggingSession:
    """State for one morning's tagging session: its staff and recovery bucket."""

    def __init__(self, env, rng, cfg):
        self.start = env.now
        self.window = rng.uniform(cfg["session_window_h"]["min"],
                                  cfg["session_window_h"]["max"])
        n_surgeons = int(rng.integers(cfg["surgeons"]["min"], cfg["surgeons"]["max"] + 1))
        self.surgeons = [{"id": i,
                          "station": simpy.Resource(env, capacity=1),
                          "blades": simpy.Resource(env, capacity=cfg["blades_per_surgeon"])}
                         for i in range(n_surgeons)]
        self.next_surgeon = 0       # preset surgeon order: round robin
        self.bucket = []            # recovery bucket being filled
        self.bucket_size = int(rng.integers(cfg["bucket_size"]["min"],
                                            cfg["bucket_size"]["max"] + 1))
        self.n_handled = 0
        self.n_tagged = 0
        self.end = None


class JuvenileFishFacility:
    """Separator -> sampling -> (tagging session -> recovery) or PIT scan -> river,
    raceway or transport."""

    def __init__(self, env, rng=None, config_path=DEFAULT_CONFIG, barge=None, truck=None):
        self.env = env
        self.rng = rng if rng is not None else np.random.default_rng(seed=42)

        with open(config_path) as f:
            cfg = json.load(f)
        self.service_times = cfg["service_times_h"]
        self.probabilities = cfg["probabilities"]
        self.handling = cfg["handling"]  # per species, from PNNL Table 3.2
        self.tagging = cfg["tagging"]    # PNNL-29052 section 3 procedure
        self.raceway_capacity = cfg["raceway_capacity"]
        # "return_to_river": untagged fish go back to the river and only fish
        # tagged here are transported. "collect_for_transport": untagged fish
        # not sent to the river wait in the raceway for the barge.
        self.operating_mode = cfg["operating_mode"]
        if self.operating_mode not in ("return_to_river", "collect_for_transport"):
            raise ValueError(f"unknown operating_mode {self.operating_mode!r}")
        self.pit_detected_go_to_river = cfg["pit_detected_go_to_river"]
        self.sampled_go_to_river = cfg["sampled_go_to_river"]

        self.barge = barge if barge is not None else BargeTransport(env, rng=self.rng)
        self.transport_interval = 24 / self.barge.departures_per_day
        # Fish tagged here are trucked to their release site after recovery
        self.truck = truck if truck is not None else BargeTransport(
            env, TRUCK_CONFIG, rng=self.rng, name="truck")

        self.data_station = simpy.Resource(env, capacity=1)  # one data person
        self.holding_tank = []     # sampled fish waiting for the next session
        self.raceway = []          # fish waiting for transport
        self.raceway_peak = 0
        self.overflow = 0
        self.fish = []             # every fish that entered the facility
        self.sessions = []
        self.recovery_peak = 0
        self._in_recovery = 0
        self._departure_pending = False
        self._session_pending = False

    # Helpers

    def _uniform(self, d):
        return float(self.rng.uniform(d["min"], d["max"]))

    def _randint(self, d):
        return int(self.rng.integers(d["min"], d["max"] + 1))

    @staticmethod
    def has_tag(fish):
        """True if the fish carries a PIT tag now (from upstream, or put in here)."""
        return fish.pit_tagged or (fish.newly_tagged and not fish.tag_lost)

    # Fish process

    def process_fish(self, fish):
        """SimPy process for one fish arriving at the facility.

        Sampled fish are left in the holding tank; the tagging session takes
        them from there, so this process ends early for them.
        """
        env = self.env
        fish.arrival_time = env.now
        fish.location = "separator"
        fish.times["facility_in"] = env.now
        self.fish.append(fish)

        # Separator: passive bars in the flow, so a delay and no queue
        yield env.timeout(self.service_times["separator"])
        fish.separating_time = self.service_times["separator"]

        fish.is_sampled = bool(self.rng.random() < self.probabilities["sampled"])
        if fish.is_sampled:
            fish.location = "holding_tank"
            fish.destination = "holding_tank"
            fish.fate = "held_for_tagging"
            fish.times["tank_in"] = env.now
            self.holding_tank.append(fish)
            self._schedule_session()
            return

        yield from self._scan_and_route(fish)

    def _scan_and_route(self, fish):
        fish.location = "pit_scanner"
        yield from self._pit_scan(fish)
        self._route(fish)
        fish.times["facility_out"] = self.env.now

    def _pit_scan(self, fish):
        # No queue: the detector reads fish as they pass
        yield self.env.timeout(self.service_times["pit_scan"])
        fish.pit_detected = bool(
            self.has_tag(fish) and self.rng.random() < self.probabilities["pit_detect"])

    def _route(self, fish):
        """Decide where the fish goes: dies, back to the river, or a raceway.

        destination is where the fish physically goes next; fate is the
        final outcome for analysis.
        """
        if self.rng.random() < self.probabilities["facility_mortality"]:
            fish.die("facility")
            fish.cause_of_death = "facility"
            fish.destination = ""
            return

        if self.operating_mode == "return_to_river" or \
                (self.pit_detected_go_to_river and fish.pit_detected) or \
                (self.sampled_go_to_river and fish.is_sampled):
            fish.destination = "river"
            fish.location = "river"
            fish.fate = "released"
            return

        if len(self.raceway) < self.raceway_capacity:
            fish.destination = "raceway"
            fish.location = "raceway"
            fish.fate = "held_for_transport"
            fish.raceway_in = self.env.now
            self.raceway.append(fish)
            self.raceway_peak = max(self.raceway_peak, len(self.raceway))
            self._schedule_departure()
        else:
            # Full: divert to the river (assumption, can be changed later)
            fish.destination = "river"
            fish.location = "river"
            fish.fate = "overflow_released"
            self.overflow += 1

    # Tagging session (the morning after collection)

    def _schedule_session(self):
        """Start the next morning's session if none is pending.

        Like the transport departures, sessions are only scheduled while fish
        are waiting, so env.run() can still finish.
        """
        if not self._session_pending:
            self._session_pending = True
            self.env.process(self._session())

    def _session(self):
        env, cfg = self.env, self.tagging
        start = (env.now // 24) * 24 + cfg["session_start_hour"]
        if start <= env.now:
            start += 24
        yield env.timeout(start - env.now)

        session = TaggingSession(env, self.rng, cfg)
        self.sessions.append(session)
        followers = []

        # The anesthetist nets batches from the tank (only fish collected before
        # the session started) and knocks each fish down, one at a time. No new
        # batch is netted once the session window has passed.
        while self.holding_tank and self.holding_tank[0].times["tank_in"] < session.start \
                and env.now - session.start < session.window:
            size = self._randint(cfg["batch_size"])
            batch = []
            while self.holding_tank and len(batch) < size \
                    and self.holding_tank[0].times["tank_in"] < session.start:
                batch.append(self.holding_tank.pop(0))
            yield env.timeout(cfg["net_batch_h"])
            for fish in batch:
                fish.wait_sample = env.now - fish.times["tank_in"]
                fish.times["netted"] = env.now
                fish.location = "tagging"
                yield env.timeout(self._uniform(cfg["knockdown_h"]))
                fish.times["knockdown"] = env.now
                session.n_handled += 1
                followers.append(env.process(self._after_knockdown(fish, session)))

        # Wait for the data station and surgeons to finish, then send off the
        # last, partly filled recovery bucket
        yield env.all_of(followers)
        self._close_bucket(session)
        session.end = env.now

        self._session_pending = False
        if self.holding_tank:
            self._schedule_session()

    def _after_knockdown(self, fish, session):
        env, cfg = self.env, self.tagging

        # Data station: tags assigned, fish weighed, measured, condition noted
        with self.data_station.request() as req:
            yield req
            yield env.timeout(cfg["data_station_h"])
            self._screen(fish)

        if fish.handling != "tagged":
            # Not tagged: back through the normal facility route
            yield from self._scan_and_route(fish)
            return

        # Surgeon in the preset order; each surgeon needs a clean blade
        surgeon = session.surgeons[session.next_surgeon]
        session.next_surgeon = (session.next_surgeon + 1) % len(session.surgeons)
        fish.surgeon = surgeon["id"]
        with surgeon["station"].request() as req:
            yield req
            blade = surgeon["blades"].request()
            yield blade
            yield env.timeout(self._uniform(cfg["surgery_h"]))
            env.process(self._disinfect(surgeon["blades"], blade))
        fish.newly_tagged = True
        fish.times["surgery"] = env.now
        session.n_tagged += 1

        session.bucket.append(fish)
        if len(session.bucket) >= session.bucket_size:
            self._close_bucket(session)

    def _disinfect(self, blades, blade):
        yield self.env.timeout(self.tagging["blade_uv_h"])
        blades.release(blade)

    def _screen(self, fish):
        """Data-station screening, following PNNL Table 3.2 (the handling block).

        A fish already tagged before the dam (fish.pit_tagged, set when it was
        generated) is recorded and not tagged again. Any other fish can be
        ruled out for size or condition, or not chosen for tagging.
        """
        h = self.handling[fish.species]
        rng = self.rng
        if fish.pit_tagged:
            fish.handling = "previously_tagged"
        elif rng.random() < h["size_ineligible"]:
            fish.handling = "size_ineligible"
        elif rng.random() < h["condition_excluded"]:
            fish.handling = "condition_excluded"
        elif rng.random() >= h["tagged"]:
            fish.handling = "not_tagged"
        else:
            fish.handling = "tagged"

    # Recovery

    def _close_bucket(self, session):
        """Send the current recovery bucket to the holding trough."""
        if session.bucket:
            self.env.process(self._recover(session.bucket))
        session.bucket = []
        session.bucket_size = self._randint(self.tagging["bucket_size"])

    def _recover(self, bucket):
        """Hold a bucket 12-30 h; deaths and tag losses show up here, then the
        survivors are transported for release."""
        env, h = self.env, self.handling
        for fish in bucket:
            fish.destination = "recovery"
            fish.location = "recovery"
            fish.fate = "recovering"
            fish.times["recovery_in"] = env.now
        self._in_recovery += len(bucket)
        self.recovery_peak = max(self.recovery_peak, self._in_recovery)

        yield env.timeout(self._uniform(self.tagging["recovery_h"]))
        self._in_recovery -= len(bucket)

        for fish in bucket:
            fish.times["recovery_out"] = env.now
            fish.times["facility_out"] = env.now
            if self.rng.random() < h[fish.species]["tagging_mortality"]:
                fish.die("tagging")
                fish.cause_of_death = "tagging"
                fish.destination = ""
                continue
            if self.rng.random() < h[fish.species]["pit_tag_loss"]:
                fish.tag_lost = True
                fish.handling = "tagged_tag_lost"
            fish.destination = "truck"
            fish.fate = "trucked"   # replaced by a death if the truck trip kills it
            env.process(self.truck.transport_fish(fish))

    # Transport (raceway fish)

    def _schedule_departure(self):
        """Start a departure for the next transport time if none is pending.

        Departures run on a fixed schedule (every transport_interval hours),
        but only while there are fish in the raceways. A loop that never ends
        would keep env.run() in passage.py from ever returning.
        """
        if not self._departure_pending:
            self._departure_pending = True
            self.env.process(self._departure())

    def _departure(self):
        env = self.env
        next_time = (env.now // self.transport_interval + 1) * self.transport_interval
        yield env.timeout(next_time - env.now)
        for fish in self.raceway:
            fish.raceway_out = env.now
            fish.destination = "barge"
            fish.fate = "barged"   # replaced by a death if the barge trip kills it
            env.process(self.barge.transport_fish(fish))
        self.raceway.clear()
        self._departure_pending = False

    # Summary

    def summarize(self):
        fish = self.fish
        n = len(fish)
        print(f"\nFish facility: {n} fish arrived")
        if n == 0:
            return

        done = [f for f in fish if "facility_out" in f.times]
        sampled = [f for f in fish if f.is_sampled]
        print(f"  Fraction sampled: {len(sampled) / n:.3f} ({len(sampled)} fish), "
              f"still in holding tank: {len(self.holding_tank)}")

        if self.sessions:
            ran = [s for s in self.sessions if s.end is not None]
            print(f"  Tagging sessions: {len(ran)}, fish handled {sum(s.n_handled for s in ran)}, "
                  f"tagged {sum(s.n_tagged for s in ran)}")
            if ran:
                print(f"    mean session length (h): "
                      f"{np.mean([s.end - s.start for s in ran]):.2f}, "
                      f"surgeons per session: "
                      f"{np.mean([len(s.surgeons) for s in ran]):.1f}")
            handled = [f for f in sampled if "knockdown" in f.times]
            if handled:
                print(f"    mean wait in holding tank (h): "
                      f"{np.mean([f.wait_sample for f in handled]):.2f}")
            recovered = [f for f in fish if "recovery_out" in f.times]
            if recovered:
                print(f"    mean recovery hold (h): "
                      f"{np.mean([f.times['recovery_out'] - f.times['recovery_in'] for f in recovered]):.1f}, "
                      f"peak fish in recovery: {self.recovery_peak}")

        if sampled:
            outcomes = Counter(f.handling for f in sampled if f.handling)
            print(f"  Data-station screening (PNNL Table 3.2 steps):")
            for outcome, count in sorted(outcomes.items()):
                print(f"    {outcome:<20} {count:>6}")
            for sp in sorted({f.species for f in sampled}):
                group = [f for f in sampled if f.species == sp and f.handling]
                if group:
                    prev = sum(f.handling == "previously_tagged" for f in group)
                    print(f"  {sp}: handled fish already tagged {prev}/{len(group)} = "
                          f"{prev / len(group):.3f} "
                          f"(PNNL: {self.handling[sp]['previously_tagged']:.3f})")

        scanned = [f for f in done if self.has_tag(f) and "recovery_in" not in f.times]
        if scanned:
            detected = sum(f.pit_detected for f in scanned)
            print(f"  Fraction of tagged fish PIT detected at the scanner: "
                  f"{detected / len(scanned):.3f}")
        false_hits = sum(1 for f in done if f.pit_detected and not self.has_tag(f))
        print(f"  Untagged fish PIT detected (should be 0): {false_hits}")

        fates = Counter(f.fate for f in done)
        print(f"  Finished the facility: {len(done)} of {n} (fates include the truck or barge trip)")
        for fate, count in sorted(fates.items()):
            print(f"    {fate:<22} {count:>6}  ({count / len(done):.3f})")

        print(f"  Raceway peak: {self.raceway_peak} / {self.raceway_capacity}, "
              f"overflow fish: {self.overflow}")
        holds = [f.raceway_out - f.raceway_in for f in done if f.raceway_out > 0]
        if holds:
            print(f"  Mean time in raceway (h): {np.mean(holds):.2f}")


# Pre-merge test: Poisson arrivals straight into the facility

def _standalone_test(arrival_rate=10, run_hours=200, seed=42, tag_rate=0.03,
                     config_path=DEFAULT_CONFIG):
    from passage import Fish  # only needed for this test

    rng = np.random.default_rng(seed)
    env = simpy.Environment()
    facility = JuvenileFishFacility(env, rng=rng, config_path=config_path)

    def arrivals():
        fish_id = 1
        while env.now < run_hours:
            yield env.timeout(rng.exponential(1 / arrival_rate))
            fish = Fish(id=fish_id, species="CH1", t_arrive=env.now,
                        passage="JBS", pit_tagged=bool(rng.random() < tag_rate))
            env.process(facility.process_fish(fish))
            fish_id += 1

    env.process(arrivals())
    env.run()
    facility.summarize()
    facility.truck.summarize()
    facility.barge.summarize()


if __name__ == "__main__":
    _standalone_test()
