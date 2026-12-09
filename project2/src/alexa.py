import json
from collections import Counter
from pathlib import Path

import matplotlib.pyplot as plt
import numpy as np
import simpy
from rich.columns import Columns
from rich.console import Console
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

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
        # Hour of day the (first) trip leaves; without one the vehicle has no
        # schedule and loads as soon as fish arrive (the truck)
        self.departure_hour = ops.get("departure_hour")
        self.first_departure_day = ops.get("first_departure_day", 1)  # 1 = first day
        self.travel_time = ops["travel_time_h"]
        self.loading_time = ops["loading_time_h"]
        self.unloading_time = ops["unloading_time_h"]

        self.species_data = config["species_data"]

        # raceway/loading area
        self.loading_facility = simpy.Resource(env,capacity=self.capacity)
        self.queue_lengths = []
        self.waiting_fish = []
        self.departure_events = {}

        self.scheduler_running = False

    def transport_fish(self, fish):

        fish.transport_method = self.name
        fish.location = f"waiting_for_{self.name}"

        self.fish.append(fish)

        arrival_time = self.env.now

        # Add fish to waiting queue
        self.waiting_fish.append((fish, arrival_time))
        self.queue_lengths.append(len(self.waiting_fish))

        if self.verbose:
            print(f"Fish {fish.id} entered queue at {self.env.now:.2f}")

        # Wait until assigned to a departing barge
        departure_event = self.env.event()
        self.departure_events[fish.id] = departure_event
        if not self.scheduler_running:
            self.scheduler_running = True
            self.env.process(self.barge_scheduler())
        yield departure_event

    def next_loading_time(self):
        """When loading starts for the next scheduled departure after now."""
        interval = 24 / self.departures_per_day
        first = (self.first_departure_day - 1) * 24 + self.departure_hour - self.loading_time
        trips = np.floor((self.env.now - first) / interval + 1e-9) + 1
        return first + max(trips, 0) * interval

    def barge_scheduler(self):
        """Load and send off the waiting fish at each scheduled departure.

        Runs only while fish are waiting: a loop that never ends would keep
        env.run() in passage.py from ever returning.
        """
        while self.waiting_fish:

            if self.departure_hour is not None:
                yield self.env.timeout(self.next_loading_time() - self.env.now)

            # Select fish for departure
            batch = self.waiting_fish[:self.capacity]

            self.waiting_fish = self.waiting_fish[self.capacity:]

            self.queue_lengths.append(len(self.waiting_fish))

            if self.verbose:
                print(f"{self.name.capitalize()} loading at {self.env.now:.2f} "
                    f"with {len(batch)} fish")

            self.env.process(self.transport_batch(batch))

        self.scheduler_running = False

    def transport_batch(self, batch):

        # Load fish
        for fish, arrival_time in batch:
            fish.location = f"{self.name}_loading"
        yield self.env.timeout(self.loading_time)
        for fish, arrival_time in batch:
            fish.loading_wait = self.env.now - arrival_time
            fish.barge_loaded_time = self.env.now
            fish.barge_departure_time = self.env.now
            fish.location = f"{self.name}_in_transit"
            self.departure_events[fish.id].succeed()

        # Travel together
        yield self.env.timeout(self.travel_time)
        for fish, arrival_time in batch:
            fish.barge_arrival_time = self.env.now
            fish.location = f"{self.name}_unloading"
        # Unload together
        yield self.env.timeout(self.unloading_time)
        for fish, arrival_time in batch:
            fish.released_time = self.env.now
            fish.location = f"{self.name}_release_site"
            self.evaluate_survival(fish)
            if self.verbose:
                print(f"Fish {fish.id} released at "
                    f"{self.env.now:.2f}")


    def evaluate_survival(self, fish):

        species_info = self.species_data[fish.species]

        direct_survival = species_info["direct_survival"]
        delayed_survival = species_info["delayed_survival"]

        # direct transport survival
        fish.direct_survived = bool(self.rng.random() < direct_survival)

        if not fish.direct_survived:
            fish.die(f"{self.name}_transport")
            fish.cause_of_death = "direct_transport"
            return

        # delayed mortality
        fish.delayed_survived = bool(self.rng.random() < delayed_survival)

        if not fish.delayed_survived:
            fish.die(f"{self.name}_delayed_mortality")
            fish.cause_of_death = f"{self.name}_delayed_mortality"

    def summarize(self):
        fish = self.fish
        print(f"\n{self.name.capitalize()} transport: {len(fish)} fish loaded")
        if not fish:
            self.visualize()
            return
        released = [f for f in fish if f.released_time > 0]
        print(f"  Reached release site: {len(released)} of {len(fish)}")
        if released:
            for fate, count in sorted(Counter(f.fate for f in released).items()):
                print(f" {fate:<26} {count:>6} ({count / len(released):.3f})")
        completed = [f for f in fish if f.released_time > 0]

        if completed:
            print(f"Mean loading wait (h): "
                f"{np.mean([f.loading_wait for f in completed]):.2f}")

        print(f"Max loading queue: {max(self.queue_lengths, default=0)}")
        self.visualize()

    def visualize(self, console=None):
        """Render Rich summary charts for this transport's completed trips."""
        console = console or Console()
        completed = [f for f in self.fish if f.released_time > 0]
        in_progress = len(self.fish) - len(completed)
        alive = sum(f.alive for f in completed)
        survival = f"{alive / len(completed):.1%}" if completed else "n/a"

        summary = Table.grid(padding=(0, 2))
        summary.add_column(style="bold")
        summary.add_column(justify="right")
        summary.add_row("Fish assigned", str(len(self.fish)))
        summary.add_row("Trips completed", str(len(completed)))
        summary.add_row("Still in progress", str(in_progress))
        summary.add_row("Survived transport and delayed mortality", survival)
        console.print(Panel(summary, title=f"{self.name.capitalize()} transport", border_style="cyan"))

        outcomes = Counter(
            f.fate if f.released_time > 0 else f"In progress: {f.location or 'unknown'}"
            for f in self.fish)
        outcome_table = Table(title="Trip outcomes", show_header=True, header_style="bold")
        outcome_table.add_column("Outcome")
        outcome_table.add_column("Fish", justify="right")
        outcome_table.add_column("Share", justify="right")
        outcome_table.add_column("Count")
        max_outcome = max(outcomes.values(), default=0)
        for outcome, count in sorted(outcomes.items()):
            style = "red" if outcome.startswith("died_") else "green"
            bar_width = max(1, round(count / max_outcome * 24)) if max_outcome else 0
            outcome_table.add_row(
                outcome,
                str(count),
                f"{count / len(self.fish):.1%}" if self.fish else "0.0%",
                Text("#" * bar_width, style=style),
            )

        wait_times = [f.loading_wait for f in completed]
        stage_durations = [
            ("Loading wait", float(np.mean(wait_times)) if wait_times else 0.0),
            ("Loading", self.loading_time),
            ("Travel", self.travel_time),
            ("Unloading", self.unloading_time),
        ]
        duration_table = Table(title="Average trip stage duration (hours)", show_header=True,
                               header_style="bold")
        duration_table.add_column("Stage")
        duration_table.add_column("Hours", justify="right")
        duration_table.add_column("Duration")
        max_duration = max((duration for _, duration in stage_durations), default=0.0)
        for stage, duration in stage_durations:
            bar_width = max(1, round(duration / max_duration * 24)) if max_duration else 0
            duration_table.add_row(
                stage,
                f"{duration:.2f}",
                Text("#" * bar_width, style="bright_blue"),
            )

        console.print(Columns([Panel(outcome_table, border_style="green"),
            Panel(duration_table, border_style="blue"),
        ], equal=True, expand=True))

                # SIMULATION RESULTS

        print("\n========== SIMULATION RESULTS ==========")

        print("Total Fish:", len(self.fish))
        print("Fish Released:", len(completed))
        print("Fish Still in System:", len(self.fish) - len(completed))

        if not completed:
            print("No completed trips to visualize.")
            return

        # Survival statistics
        direct_survivors = sum(
            f.direct_survived is True for f in completed
        )

        final_survivors = sum(
            f.alive for f in completed)

        print("Direct Survivors:", direct_survivors)
        print("Final Survivors:", final_survivors)

        print(
            "Direct Survival Rate:",
            f"{100 * direct_survivors / len(completed):.2f}%"
        )

        print(
            "Final Survival Rate:",
            f"{100 * final_survivors / len(completed):.2f}%"
        )

        # Transportation statistics
        wait_times = [
            f.loading_wait for f in completed
        ]

        print(
            "Average Loading Wait:",
            f"{np.mean(wait_times):.2f} hours"
        )

        print("========================================")

        # Survival bar chart
        plt.figure(figsize=(7, 5))

        plt.bar(
            ["Released", "Direct Survivors", "Final Survivors"],
            [len(completed), direct_survivors, final_survivors],
            color=["steelblue", "mediumseagreen", "darkorchid"]
        )

        plt.ylabel("Number of Fish")
        plt.title("Fish Survival Results")
        plt.show()

        # Loading wait-time histogram
        plt.figure(figsize=(8, 5))

        plt.hist(
            wait_times,
            bins=20,
            color="steelblue",
            edgecolor="black"
        )

        plt.xlabel("Waiting Time (hours)")
        plt.ylabel("Number of Fish")
        plt.title("Fish Loading Wait Times")
        plt.show()

        # Final survival pie chart
        survived = final_survivors
        died = len(completed) - survived

        plt.figure(figsize=(6, 6))

        plt.pie(
            [survived, died],
            labels=["Survived", "Died"],
            colors=["mediumseagreen", "salmon"],
            autopct="%1.1f%%"
        )

        plt.title("Final Fish Survival Outcomes")
        plt.show()