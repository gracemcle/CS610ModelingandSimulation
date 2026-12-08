import json
from collections import Counter
from pathlib import Path

import numpy as np
import simpy

DEFAULT_CONFIG = Path(__file__).resolve().parent.parent / "config" / "barge_default.json"


class BargeTransport:

    def __init__(self, env, json_file=DEFAULT_CONFIG, rng=None, verbose=False,
                 name="barge"):
        """name labels the vehicle: "barge" (default) or e.g. "truck" for the
        tagged fish trucked to release (config/truck_default.json)."""

        self.env = env
        self.rng = rng if rng is not None else np.random.default_rng(seed=42)
        self.verbose = verbose
        self.name = name
        self.fish = []  # every fish put on this vehicle

        with open(json_file, "r") as f:
            config = json.load(f)

        ops = config.get("transport_operations", config.get("barge_operations"))

        self.capacity = ops["capacity_fish"]
        self.departures_per_day = ops["departures_per_day"]
        self.travel_time = ops["travel_time_h"]
        self.loading_time = ops["loading_time_h"]
        self.unloading_time = ops["unloading_time_h"]

        self.species_data = config["species_data"]

        # raceway/loading area
        self.loading_facility = simpy.Resource(
            env,
            capacity=self.capacity
        )
        self.queue_lengths = []

    def transport_fish(self, fish):
        """
        Main process called by the simulation.

        Example:
        env.process(barge.transport_fish(fish))
        """

        fish.transport_method = self.name
        fish.location = f"{self.name}_loading"
        self.fish.append(fish)

        # raceway_in / raceway_out are set by the fish facility
        arrival_time = self.env.now

        queue_length = len(self.loading_facility.queue)
        self.queue_lengths.append(queue_length)
        if self.verbose:
            print(f"Fish {fish.id} reached loading at {self.env.now}, "
                  f"queue length = {queue_length}")

        # wait for loading access
        with self.loading_facility.request() as req:

            yield req

            fish.loading_wait = self.env.now - arrival_time

            if self.verbose:
                print(f"Fish {fish.id} waited {fish.loading_wait:.2f} hours")

            yield self.env.timeout(self.loading_time)

            fish.barge_loaded_time = self.env.now

        # depart
        fish.barge_departure_time = self.env.now
        fish.location = f"{self.name}_in_transit"

        # travel downriver
        yield self.env.timeout(self.travel_time)

        fish.barge_arrival_time = self.env.now
        fish.location = f"{self.name}_unloading"

        # unload fish
        yield self.env.timeout(self.unloading_time)

        fish.released_time = self.env.now
        fish.location = f"{self.name}_release_site"

        # evaluate survival
        self.evaluate_survival(fish)

    def evaluate_survival(self, fish):

        species_info = self.species_data[fish.species]

        direct_survival = species_info["direct_survival"]
        delayed_survival = species_info["delayed_survival"]

        # direct transport survival
        fish.direct_survived = bool(
            self.rng.random() < direct_survival
        )

        if not fish.direct_survived:

            fish.die(f"{self.name}_transport")

            fish.cause_of_death = "direct_transport"

            return

        # delayed mortality
        fish.delayed_survived = bool(
            self.rng.random() < delayed_survival
        )

        if not fish.delayed_survived:

            fish.die(f"{self.name}_delayed_mortality")

            fish.cause_of_death = f"{self.name}_delayed_mortality"

    def summarize(self):
        fish = self.fish
        print(f"\n{self.name.capitalize()} transport: {len(fish)} fish loaded")
        if not fish:
            return
        released = [f for f in fish if f.released_time > 0]
        print(f"  Reached release site: {len(released)} of {len(fish)}")
        for fate, count in sorted(Counter(f.fate for f in released).items()):
            print(f"    {fate:<26} {count:>6}  ({count / len(released):.3f})")
        print(f"  Mean loading wait (h): {np.mean([f.loading_wait for f in fish]):.2f}, "
              f"max loading queue: {max(self.queue_lengths)}")


from dataclasses import dataclass, field


@dataclass
class Fish:
    id: int
    species: str
    t_arrive: float

    alive: bool = True
    fate: str = ""
    location: str = ""

    raceway_in: float = 0.0
    raceway_out: float = 0.0

    loading_wait: float = 0.0
    barge_loaded_time: float = 0.0
    barge_departure_time: float = 0.0
    barge_arrival_time: float = 0.0
    released_time: float = 0.0

    direct_survived: bool = True
    delayed_survived: bool = True

    transport_method: str = ""

    cause_of_death: str = ""

    def die(self, where):
        self.alive = False
        self.fate = f"died_{where}"

if __name__ == "__main__":

    env = simpy.Environment()

    barge = BargeTransport(env, verbose=True)  # or pass another JSON path

    fish1 = Fish(
        id=1,
        species="CH0",
        t_arrive=0
    )

    env.process(
        barge.transport_fish(fish1)
    )

    env.run()

    
    print("\nRESULTS")
    print("-------------------")
    print("Fish ID:", fish1.id)
    print("Species:", fish1.species)
    print("Alive:", fish1.alive)
    print("Fate:", fish1.fate)
    print("Raceway In:", fish1.raceway_in)
    print("Loaded:", fish1.barge_loaded_time)

    print("Departed:", fish1.barge_departure_time)
    print("Arrived:", fish1.barge_arrival_time)
    print("Released:", fish1.released_time)
    print("Direct Survival:", fish1.direct_survived)
    print("Delayed Survival:", fish1.delayed_survived)
    print("Cause of Death:", fish1.cause_of_death)