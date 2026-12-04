
import json
import curses
import random
import pandas as pd
from curses.textpad import Textbox, rectangle
from dataclasses import dataclass, field

RIGHT = "><(((o>"
LEFT  = "<o)))><"
DIES_RIGHT = "><(((x>"
DIES_LEFT = "<x)))><"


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
LEFT_DAM = {"downstream", "river", "release_site", "pool",
            "barge_loading", "barge_in_transit", "barge_unloading"}

CELL_W, SLOT_H = 24, 6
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
    
    # Movement state: "forebay" -> "entering" -> "inside" -> "exiting" -> "tailrace"
    stage: str = "forebay"
    waypoints: list = field(default_factory=list, repr=False)   # [(x, y), ...] still to reach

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
        its box, then swim out the far door once the fish has left the dam."""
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
            elif self.stage == "inside" and left_dam:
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
                        self.stage = "inside" if self.stage == "entering" else "tailrace"
                tl, tr, bl, br = box
                # drawn as a single 'o' while it is at/through the walls
                self.in_dam = tl[0] <= self.x + len(RIGHT) and self.x <= tr[0]

            elif self.stage == "inside":
                tl, tr, bl, br = box
                self.in_dam = True
                self.wander(tl[0] + 1, tr[0] - 1, tl[1] + 1, bl[1] - 1)

            elif self.stage == "tailrace":
                self.in_dam = False
                self.wander(tailrace_boundary + 1, self.w - len(RIGHT) - 1, y_min_dam, y_max_dam)

    def draw(self, stdscr):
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
                
        pair = 1 + self.id % len(FISH_COLORS) if self.curr_alive else DEAD_PAIR
        stdscr.addstr(self.y, self.x, self.pic, curses.color_pair(pair))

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
    events = {}
    
    df = pd.read_json("/home/grace/Develop/cs610_ms/project2/trace/trace.log", lines=True)
    df_sorted = df.sort_values(by="time")
    df["frame"] = (df["time"] / dt).round().astype(int)
    frame_list = [g for _, g in df.groupby("frame")]
    return frame_list
        


def main(stdscr):
    
    frames = load_trace(.1) # half an hour

    curses.curs_set(0)        # hide cursor
    init_colors()
    stdscr.timeout(100)       # ~10 fps; also makes getch() non-blocking
    h, w = stdscr.getmaxyx()
    x, y, dx, dy = w // 2, h // 2, 1, 0
    time = 0
    top = 0

    left = w // 2 - 10
    dam_bottom = top + len(names) * (SLOT_H + 1)    # same formula as draw_dam
    y_min, y_max = top + 1, dam_bottom - 1          # rows inside the dam's outline
    
    y_fish = y
    x_fish = 1
    
    existing_fish_keys = []
    existing_fish = {}
    finishing_fish = {}
    
    for frame in frames:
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
        stdscr.refresh()
        # time += 1

    while stdscr.getch() != ord("q"):               # replay finished; wait for q
        pass
    

curses.wrapper(main)