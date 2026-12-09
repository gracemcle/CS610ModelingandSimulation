
import json
import curses
import random
import pandas as pd
from curses.textpad import Textbox, rectangle
from dataclasses import dataclass, field
from itertools import chain, repeat

RIGHT = "><(((o>"
RIGHT= "><_>"
LEFT  = "<o)))><"
LEFT = "<_><"
# DIES_RIGHT = "><(((x>"
DIES_RIGHT = RIGHT
# DIES_LEFT = "<x)))><"
DIES_LEFT = LEFT

BARGE = """
                      _
                    _|_|_
      _____________|_____|___
    /              |       | \\
   /     [CARGO]   |  [o]  |  \\
  /________________|_______|___\\
~^~^~^~^~^~^~^~^~^~^~^~^~^~^~^~^~
"""



FISH_COLORS = [curses.COLOR_CYAN, curses.COLOR_GREEN, curses.COLOR_YELLOW,
               curses.COLOR_MAGENTA, curses.COLOR_BLUE, curses.COLOR_WHITE]
DEAD_PAIR = len(FISH_COLORS) + 1            # color pair for dead fish (red)

def init_colors():
    curses.start_color()
    curses.use_default_colors()             # keep the terminal's own background
    for i, color in enumerate(FISH_COLORS, start=1):
        curses.init_pair(i, color, -1)
    curses.init_pair(DEAD_PAIR, curses.COLOR_RED, -1)

# locations that mean the fish is past the dam (the tailrace event arrives with the
# passage event, so it is not used as the exit signal)
# (barge_* fish leave the JBS for the Barge instead. The truck is not drawn yet: its fish
# leave the facility for the tailrace like released fish.)
LEFT_DAM = {"downstream", "river",
            "truck_loading", "truck_in_transit", "truck_unloading", "truck_release_site"}

CELL_W, SLOT_H = 24, 4
names = ["SPILLWAY", "RSW", "TURBINE", "JBS"]

def draw_dam(stdscr, top, left):
    n = len(names)
    bottom = top + n * (SLOT_H + 1)
    right = left + CELL_W + 1
    rectangle(stdscr, top, left, bottom, right)
    
    passage_box = {}

    for i, name in enumerate(names):
        
        y = top + 1 + i * (SLOT_H + 1)            # first interior row of cell i
        stdscr.addstr(y, left + 1, name.center(CELL_W))
    

        if i < n - 1:                             # divider under the cell
            sep = y + SLOT_H
            stdscr.hline(sep, left + 1, curses.ACS_HLINE, CELL_W)
            stdscr.addch(sep, left, curses.ACS_LTEE)    # ├
            stdscr.addch(sep, right, curses.ACS_RTEE)   # ┤

        # doorways: erase the side borders on the free row
        stdscr.addch(y + 1, left, " ")
        stdscr.addch(y + 1, right, " ")
        stdscr.addch(y + 2, left, " ")
        stdscr.addch(y + 2, right, " ")
        
        top_left_y = y
        top_left_x = left
        bottom_left_y = y + SLOT_H
        bottom_left_x = left
        top_right_y = y
        top_right_x = right
        bottom_right_y = y + SLOT_H
        bottom_right_x = right
        
        passage_box[name] = ((top_left_x, top_left_y), (top_right_x, top_right_y), (bottom_left_x, bottom_left_y), (bottom_right_x, bottom_right_y))
        
        # stdscr.addch(top_left_y, top_left_x, "o")
        # stdscr.addch(bottom_left_y, bottom_left_x, "o")
        # stdscr.addch(top_right_y, top_right_x, "o")
        # stdscr.addch(bottom_right_y, bottom_right_x, "o")
        
    
    return passage_box

BARGE_LINES = BARGE.strip("\n").splitlines()
BARGE_HULL, BARGE_WATER = BARGE_LINES[:-1], BARGE_LINES[-1]
BARGE_W = max(map(len, BARGE_LINES))
CARGO_HOLD = (6, 18, 3, 4)      # x_min, x_max, y_min, y_max of the hold, relative to the art
BARGE_SPEED = 2                 # columns per frame when sailing
BARGE_AWAY_FRAMES = 20          # frames spent off screen before it reappears at the dock

# fish stages the barge owns; "to_barge" fish still wander the tailrace on their own
BARGE_STAGES = {"boarding", "aboard", "shipped"}


class Barge:
    """The barge that takes JBS fish downstream (the trace's barge_* locations;
    the truck's truck_* locations are separate). It docks at the bottom, just
    downstream of the dam; fish leave the JBS by its tailrace door, swim down
    into the hold and wander there as 'o's. When the trace puts them in transit
    (the scheduled departure), any still on their way appear in the hold and
    the barge sails off the right edge, then
    reappears at the dock, empty, in time for the next departure. Fish that leave the JBS for the barge while
    it is away wait in the tailrace."""

    def __init__(self, w, h, dam_right):
        self.w = w
        self.top = h - len(BARGE_LINES)
        self.dock_x = min(dam_right + 2, w - BARGE_W - 1)   # keep the whole barge on screen
        self.x = self.dock_x
        self.state = "docked"       # docked -> leaving -> away -> docked
        self.timer = 0
        self.cargo = []             # Fish on board; their x/y are relative to the barge
        self.boarding = []          # Fish swimming from the JBS door to the hold

    def hold_entry(self):
        """Absolute (x, y) where a boarding fish drops into the hold."""
        x_min, x_max, y_min, y_max = CARGO_HOLD
        return self.x + (x_min + x_max) // 2, self.top + y_min

    def board(self, fish):
        """Put a fish in the hold, wherever it was."""
        x_min, x_max, y_min, y_max = CARGO_HOLD
        if fish in self.boarding:
            self.boarding.remove(fish)
        fish.stage = "aboard"
        fish.x = random.randint(x_min, x_max)       # relative to the barge from now on
        fish.y = random.randint(y_min, y_max)
        fish.dx = 0
        self.cargo.append(fish)

    def update(self, fish_list):
        if self.state == "docked":
            for fish in fish_list:
                if fish.stage == "to_barge":
                    fish.stage = "boarding"
                    self.boarding.append(fish)
            target = self.hold_entry()
            for fish in list(self.boarding):
                if fish.step_toward(*target):
                    self.board(fish)

            # Departure time: the trace puts this trip's fish in transit. Any that
            # have not swum there yet appear in the hold, so the barge is on schedule.
            if any(f.barge_bound() and f.curr_location != "barge_loading"
                   and f.stage != "shipped" for f in fish_list):
                for fish in fish_list:
                    if fish.barge_bound() and fish.stage not in ("aboard", "shipped"):
                        self.board(fish)
                self.state = "leaving"

        elif self.state == "leaving":
            self.x += BARGE_SPEED
            if self.x >= self.w:                    # fully off screen
                for fish in self.cargo:
                    fish.stage = "shipped"
                self.cargo = []
                self.state, self.timer = "away", 0

        elif self.state == "away":
            self.timer += 1
            if self.timer >= BARGE_AWAY_FRAMES:
                self.x = self.dock_x                # reappears, no trip back
                self.state = "docked"

        for fish in self.cargo:
            fish.wander(*CARGO_HOLD)

    def _put(self, stdscr, y, x, text, attr=0):
        """addstr clipped at the right edge (the last column is never written)."""
        visible = self.w - 1 - x
        if visible > 0:
            stdscr.addstr(y, x, text[:visible], attr)

    def draw(self, stdscr):
        water = (BARGE_WATER * (self.w // len(BARGE_WATER) + 1))[:self.w - 1]
        stdscr.addstr(self.top + len(BARGE_HULL), 0, water)        # the river, full width
        for i, line in enumerate(BARGE_HULL):
            self._put(stdscr, self.top + i, self.x, line)
        for fish in self.cargo:
            pic = "o" if fish.curr_alive else "x"
            self._put(stdscr, self.top + fish.y, self.x + fish.x, pic, fish.color())

@dataclass
class Fish:
    id: int
    w: int = 10
    h: int = 10
    x: int = 1
    y: int = 1
    dx: int = 0
    dy: int = 0
    pic: str = RIGHT

    curr_location: str = "forebay"
    curr_fate: str = ""
    curr_passage: str = ""
    curr_alive: bool = True
    in_dam: bool = False
    
    countdown: int = -1
    
    # Movement state: "forebay" -> "entering" -> "inside" -> "exiting" -> "tailrace",
    # or for JBS fish ... "exiting" -> "to_barge" -> "boarding" -> "aboard" -> "shipped"
    stage: str = "forebay"
    waypoints: list = field(default_factory=list, repr=False)   # [(x, y), ...] still to reach

    def barge_bound(self):
        return self.curr_location.startswith("barge_")

    def step_toward(self, tx, ty):
        """Move one cell along the vector to (tx, ty). Returns True once there."""
        self.dx = (tx > self.x) - (tx < self.x)
        self.dy = (ty > self.y) - (ty < self.y)
        self.x += self.dx
        self.y += self.dy
        return (self.x, self.y) == (tx, ty)

    def wander(self, x_min, x_max, y_min, y_max):
        """Random walk that keeps its heading, changes course now and then,
        and bounces off the edges of the box [x_min..x_max] x [y_min..y_max]."""
        if self.dx == 0 or random.random() < 0.1:
            self.dx = random.choice([-1, 1])
            self.dy = random.choice([-1, 0, 0, 1])
        new_x, new_y = self.x + self.dx, self.y + self.dy
        if not x_min <= new_x <= x_max:
            self.dx = -self.dx
            new_x = max(x_min, min(x_max, new_x))
        if not y_min <= new_y <= y_max:
            self.dy = -self.dy
            new_y = max(y_min, min(y_max, new_y))
        self.x, self.y = new_x, new_y

    def update(self, forebay_boundary, tailrace_boundary, y_min_dam, y_max_dam, passage_boundaries):
        """Advance one frame. The trace events set curr_passage / curr_location;
        this turns them into movement: swim to the passage door, wander inside
        its box, then swim out the far door once the fish has left the dam or
        (JBS fish) is called to the barge."""
        if self.stage in BARGE_STAGES:                       # the Barge moves these
            return

        box = passage_boundaries.get(self.curr_passage)      # None if no passage yet
        left_dam = self.curr_location in LEFT_DAM
        forebay_x_max = forebay_boundary - len(RIGHT) - 1

        if self.curr_alive:
            # ---- stage transitions ----
            if self.stage == "forebay":
                if box:
                    tl, tr, bl, br = box
                    door_y = tl[1] + 1
                    # line up with the door just outside the wall, then swim straight in
                    self.waypoints = [(tl[0] - 1, door_y), (tl[0] + 2, door_y)]
                    self.stage = "entering"
                elif left_dam:                                   # never used a passage: just place it
                    self.x = tailrace_boundary + 1
                    self.stage = "tailrace"
            elif self.stage == "inside" and (left_dam or self.barge_bound()):
                tl, tr, bl, br = box
                door_y = tl[1] + 1
                self.waypoints = [(tr[0] - 1, door_y), (tr[0] + 2, door_y)]
                self.stage = "exiting"

            # ---- movement ----
            if self.stage == "forebay":
                self.wander(1, forebay_x_max, y_min_dam, y_max_dam)
                self.in_dam = False

            elif self.stage in ("entering", "exiting"):
                if self.step_toward(*self.waypoints[0]):
                    self.waypoints.pop(0)
                    if not self.waypoints:
                        if self.stage == "entering":
                            self.stage = "inside"
                        else:
                            self.stage = "to_barge" if self.barge_bound() else "tailrace"
                tl, tr, bl, br = box
                
                # drawn as a single 'o' while it is at/through the walls
                self.in_dam = tl[0] <= self.x + len(RIGHT) and self.x <= tr[0]

            elif self.stage == "inside":
                tl, tr, bl, br = box
                self.in_dam = True
                self.wander(tl[0] + 1, tr[0] - 1, tl[1] + 1, bl[1] - 1)

            elif self.stage in ("tailrace", "to_barge"):     # to_barge: until the Barge docks
                self.in_dam = False
                self.wander(tailrace_boundary + 1, self.w - len(RIGHT) - 1, y_min_dam, y_max_dam)

    def color(self):
        return curses.color_pair(1 + self.id % len(FISH_COLORS) if self.curr_alive else DEAD_PAIR)

    def draw(self, stdscr):
        if self.stage in BARGE_STAGES:                       # drawn by the Barge, or gone
            return
        self.pic = RIGHT if self.dx > 0 else LEFT
        if not self.curr_alive:
            if self.pic == RIGHT:
                self.pic = DIES_RIGHT
            else:
                self.pic = DIES_LEFT
        if self.in_dam:
            if self.curr_alive:
                self.pic = 'o'
            else:
                self.pic = 'x'
                
        stdscr.addstr(self.y, self.x, self.pic, self.color())

def fish_state(dx, x, y, time):
    
    direction = LEFT
    if (dx > 0):
        direction = RIGHT
        
    if time > 10:
        if direction == RIGHT:
            direction = DIES_RIGHT
        else:
            direction = DIES_LEFT
            
    return direction


def load_trace(dt):
    """Trace events grouped into frames of dt hours, one entry per frame from
    t = 0 to the last event. Frames where nothing happens are empty, so the
    replay moves at a constant dt hours per frame."""
    
    df = pd.read_json("/home/grace/Develop/cs610_ms/project2/trace/trace.log", lines=True)
    df["frame"] = (df["time"] / dt).round().astype(int)
    groups = dict(list(df.groupby("frame")))
    no_events = df.iloc[:0]
    return [groups.get(i, no_events) for i in range(df["frame"].max() + 1)]


def clock_text(t):
    """Simulation time t (hours) as day, time of day and elapsed hours."""
    minutes = round(t * 60)
    day, minutes = divmod(minutes, 24 * 60)
    return f"Day {day + 1}  {minutes // 60:02d}:{minutes % 60:02d}  t = {t:.1f} h"



def main(stdscr):
    
    dt = .1                   # simulated hours per frame (6 minutes)
    frames = load_trace(dt)

    curses.curs_set(0)        # hide cursor
    init_colors()
    stdscr.timeout(100)       # ~10 fps; also makes getch() non-blocking
    h, w = stdscr.getmaxyx()
    x, y, dx, dy = w // 2, h // 2, 1, 0
    time = 0
    top = 0

    left = w // 4
    dam_bottom = top + len(names) * (SLOT_H + 1)    # same formula as draw_dam
    y_min, y_max = top + 1, dam_bottom - 1          # rows inside the dam's outline
    bottom = h
    right = w
    
    y_fish = y
    x_fish = 1
    
    existing_fish_keys = []
    existing_fish = {}
    finishing_fish = {}
    
    need_h = dam_bottom + 1 + len(BARGE_LINES)      # the barge docks below the dam
    if h < need_h or w < BARGE_W + 2:
        raise SystemExit(f"Terminal is {w}x{h}; need at least {BARGE_W + 2}x{need_h}")
    barge = Barge(w, dam_bottom + len(BARGE_LINES), dam_right=left + CELL_W + 1)

    # when the trace runs out, keep animating (with no new events and the clock
    # stopped) until q is pressed
    no_events = frames[0].iloc[:0]
    for i, frame in enumerate(chain(frames, repeat(no_events))):
        sim_time = min(i, len(frames) - 1) * dt
        if stdscr.getch() == ord("q"):          # waits up to 100 ms: one frame per tick
            return
        for idx, event in frame.iterrows():
            id = int(event["id"])
            time = event["time"]
            field = event["field"]
            value = event["value"]
        
            if id not in existing_fish_keys:
                existing_fish_keys.append(id)
                new_fish = Fish(id=id, w=w, h=h, y=random.randint(y_min, y_max))
                existing_fish[id] = new_fish
            else:
                if field == "passage":
                    existing_fish[id].curr_passage = value.upper()
                elif field == "location":
                    existing_fish[id].curr_location = value
                elif field == "alive":
                    existing_fish[id].curr_alive = bool(value)
                

        
        stdscr.erase()
        passage_boundaries = draw_dam(stdscr, top, left)
        dam_boundaries_x1 = passage_boundaries["SPILLWAY"][0][0]
        dam_boundaries_x2 = passage_boundaries["SPILLWAY"][1][0]
        
        barge.update(existing_fish.values())
        barge.draw(stdscr)

        # stdscr.addstr(top + 10, dam_boundaries_x1, "0")
        # stdscr.addstr(top + 10, dam_boundaries_x2, "0")
        
        for id, fish in existing_fish.items():
            fish.update(dam_boundaries_x1, dam_boundaries_x2, y_min, y_max, passage_boundaries)
            fish.draw(stdscr)
            
            # f_state = fish_state(dx, x_fish, y_fish, time)
            
            # if "x" not in f_state:
            #     if random.random() < 0.1:                  # occasionally change course
            #         dx = random.choice([-1, 1])
            #         dy = random.choice([-1, 0, 0, 1])
            #     x_fish = max(0, min(w - len(RIGHT) - 1, x_fish + dx))
            #     y_fish = max(0, min(h - 2, y_fish + dy))
            
            # stdscr.addstr(y_fish, x_fish, f_state)
        clock = clock_text(sim_time)            # top right, clear of the dam
        stdscr.addstr(0, w - len(clock) - 2, clock, curses.A_BOLD)
        stdscr.refresh()
        # time += 1


curses.wrapper(main)