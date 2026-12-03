"""
Task 3: Trapping and Tagging (Juvenile Fish Facility) (Cooper) 

-This task takes fish that the Passage task sends into the bypass system and simulates what happens inside the facility. Fish are separated, sampled, scanned for tags, and then either returned 
to the river or sent to holding raceways. Raceway fish become the Transport task’s input. 

-Interface with the other tasks: 

    Potential Input from Passage: fish ID, species, size, wild/hatchery, PIT-tagged (yes/no), time fish reaches the facility. 

    Potential Input from Environment: date, operating mode (collect for transport vs. return to river), and sampling schedule. 

    Potential Output to Transport: fish ID, raceway entry time, and condition. 

    Potential Output to the river: fish ID, return time, and survival. 

-SimPy model design 

    Separator: a resource (or a service time only) that removes large fish and debris. 

    Sample room: a resource with a sampling probability. Only sampled fish incur extra handling time. 

    PIT detector and diversion gate: a detection probability per tagged fish, then a rule (return to river or hold?). 

    Raceways: a resource with a capacity, a hold time, and overflow behavior (divert to the river when full?). 

    Fish process: arrive, separator, sample, PIT scan, river/raceway ( facility mortality or descaling chance at each step) 

    Pre-merge testing: until the Passage task is ready, generate arrivals from a seasonal arrival-rate curve. 

-Data and research needed 

    2018 Lower Granite study (PNNL) for baseline route and survival numbers, have a JSON. 

    Need a daily collection and transport counts by species for an arrival curve and validation target. Potentially use USACE. 

    Need facility layout, capacities, hold times for resource sizes and service times. 

    Need sampling rate and schedule for sampling probability. 

    Need PIT-tag detection efficiency and tagging rates for detection probability 

    Need facility mortality and descaling for loss probabilities 

-Distributions and how to pick them 

    Arrivals: Use Poisson, with a daily rate from collection counts and a higher rate at night. (Binomial if variance is high?) 

    Service and handling times: Fit lognormal, gamma, and exponential candidates with data, pick using QQ plots. 

    Yes/no events: Take the probabilities from published rates, and optionally vary them ( Beta distribution?) for uncertainty. 

    Species and size mix: Distribution from published proportions. 

    Raceway hold time: Schedule set by the Transport task, with a minimum hold. 

-Validation 

    Simulated daily and seasonal collection counts vs. published counts. 

    Proportion of fish sampled, tagged, returned to the river, and sent to raceways. 

    Facility survival and descaling rates vs. published values. 

    Sanity checks: fish in = fish out (if no mortality), and queue lengths that make sense for the arrival rate. 

    Multiple replications with confidence intervals 

-Experiments 

    -Priority: 

        Sampling rate: Vary ( 5%, 10%, 20%). Measure how accurately the sample estimates total collection, plus facility delay. 

        Operating mode: Compare collect-for-transport vs. return-to-river, and early vs. late in the season. Measure fish in raceways, transported vs returned, and overall fate. 

        PIT diversion policy: Compare returning detected fish to the river vs. holding them. Measure how many tagged fish end up in each place. 

        Peak load: Compare normal vs. peak arrival rates, and small vs. large raceway capacity. Measure queue lengths, overflow, and holding time. 

    -Stretch goals: 

        Separator outage: Add random equipment failures 

        Detection drop: Reduce PIT detection efficiency and see what happens to tagged-fish counts. 

        Schedule optimization: Search for a sampling schedule that meets a tagged-fish target with minimal delay. 

        Staffing: Model sampler availability as random shifts. 

-Visualizations 

    Seasonal time series of fish in the separator and raceways. 

    A day-by-hour heatmap of queue length. 

    A flow diagram of fish fates (river, raceway, barge, truck, mortality). 

    Histograms of time spent in the facility, (by species). 

    Bar charts of experiment results (with confidence intervals). 

    Simulation vs. published values for validation. 

    Stretch: an animated fish-flow schematic (matplotlib or plotly). 
"""

#Using 1 time unit = hour 


import simpy
import numpy as np 
rng = np.random.default_rng(seed=42)

from collections import Counter

SERVICE_TIMES = {"separator": 0.05, "sample": 0.10, "pit_scan": 0.02}   # hours
PROBABILITIES = {"sampled": 0.10, "pit_detect": 0.95, "facility_mortality": 0.01}

ARRIVAL_RATE = 10 #Fish / hour

RACEWAY_CAPACITY = 150 #PLACEHOLDER
TRANSPORT_INTERVAL = 24 #PLACEHOLDER

SPECIES_LIST = ["salmon"] #Change later


PIT_DETECTED_GO_TO_RIVER = True   # PLACEHOLDER policy, confirm from facility docs
SAMPLED_GO_TO_RIVER = True        # PLACEHOLDER, confirm

def fish_arrival(env, fish_list, facility):
    fish_id = 1
    while True:
        yield env.timeout(rng.exponential(scale=1/ARRIVAL_RATE))
        
        size = rng.normal(loc=150, scale=15)
        origin = str(rng.choice(("wild", "hatchery")))
        pit_tagged = bool(rng.choice((True,False))) #Need to change how often fish are tagged
        species = str(rng.choice(SPECIES_LIST, p=[1]))
        
        fish = {"id": fish_id, "species": species, "size_mm": size, "origin": origin, "pit_tagged": pit_tagged, "arrival_time": env.now, "route": None, "destination": None, "alive": True, "fate": None, "cause_of_death": None, "wait_separator": None, "separating_time": None, "wait_sample": None, "pit_detected": None, "is_sampled": None, "raceway_in": None, "raceway_out": None}
        # Destination is where fish physically goes next, fate is the final outcome for analysis
        fish_list.append(fish)
        
        env.process(fish_journey(env, fish, facility))
        fish_id += 1
        
        
def fish_journey(env, fish, facility):
    
    yield from fish_separator(env,fish, facility)
    
    fish["is_sampled"] = rng.random() < PROBABILITIES["sampled"]
    if fish["is_sampled"]:
        yield from sampled(env, fish, facility)
    
    yield from pit_scan(env, fish, facility)
        
    
    destination(env, fish, facility)


def fish_separator(env, fish, facility):
    with facility["separator"].request() as req:
        start_wait = env.now
        yield req
        start_separate = env.now
        fish["wait_separator"] = env.now - start_wait
        
        yield env.timeout(SERVICE_TIMES["separator"])
        
        fish["separating_time"] = env.now - start_separate

def sampled(env, fish, facility):
    with facility["sample_room"].request() as req:
        start_wait = env.now
        yield req
        fish["wait_sample"] = env.now - start_wait
        
        yield env.timeout(SERVICE_TIMES["sample"])
        

def pit_scan(env, fish, facility):
    #No need for a queue im assuming
    yield env.timeout(SERVICE_TIMES["pit_scan"])
    
    detection = rng.random()
    if fish["pit_tagged"] and detection < PROBABILITIES["pit_detect"]:        
        fish["pit_detected"] = True
    else:
        fish["pit_detected"] = False
        

def destination(env, fish, facility):
    if rng.random() < PROBABILITIES["facility_mortality"]: #Dies
        fish["alive"] = False
        fish["cause_of_death"] = "facility"
        fish["destination"] = None
        fish["fate"] = "died_in_facility"
        return

    if (PIT_DETECTED_GO_TO_RIVER and fish["pit_detected"]) or (SAMPLED_GO_TO_RIVER and fish["is_sampled"]):
        fish["destination"] = "river"
        fish["fate"] = "released"
        return

    # Raceway-bound: is there room?
    raceway = facility["raceway"]
    if len(raceway) < RACEWAY_CAPACITY:
        fish["destination"] = "raceway"
        fish["fate"] = "held_for_transport"
        fish["raceway_in"] = env.now
        raceway.append(fish)
        facility["raceway_stats"]["peak"] = max(facility["raceway_stats"]["peak"], len(raceway))
    else:
        # Full: divert to river (assumption, written down so it can be changed later)
        fish["destination"] = "river"
        fish["fate"] = "overflow_released"
        facility["raceway_stats"]["overflow"] += 1
        
def transport_departures(env, facility):
    while True:
        yield env.timeout(TRANSPORT_INTERVAL)
        for fish in facility["raceway"]:
            fish["raceway_out"] = env.now
            fish["fate"] = "transported"
        facility["raceway"].clear()    # empty the SAME list object
    

def summarize(fish_list, facility):
    n = len(fish_list)
    print(f"Fish arrived: {n}")
    
    waits = [f["wait_separator"] for f in fish_list if f["wait_separator"] is not None]
    print(f"Fish through separator: {len(waits)}, still waiting: {len(facility['separator'].queue)}")
    print(f"Mean separator wait (h): {np.mean(waits):.4f}")
    
    sampled_flags = [f['is_sampled'] for f in fish_list if f["is_sampled"] is not None]
    sample_waits = [f['wait_sample'] for f in fish_list if f["wait_sample"] is not None]
    print(f"Fraction sampled: {np.mean(sampled_flags):.3f}")   # mean of booleans = fraction True
    print(f"Mean wait in sample room: {np.mean(sample_waits):.4f}")
    
    tagged = [f for f in fish_list if f["pit_tagged"] and f["pit_detected"] is not None]
    detected_count = sum(1 for f in fish_list if f["pit_detected"])
    print(f"Fraction of fish which are pit detected: {detected_count/len(tagged)}")
    print(f"Untagged fish who were pit detected (should be 0): {sum(1 for f in tagged if f['pit_detected'] and not f['pit_tagged'])}")
    
    finished = [f for f in fish_list if f["fate"] is not None]
    fates = Counter(f["fate"] for f in finished)
    print(f"Fish finished the facility: {len(finished)} of {n}")
    for fate, count in sorted(fates.items()):
        print(f"  {fate}: {count} ({count/len(finished):.3f})")
    print(f"Outcomes add up: {sum(fates.values()) == len(finished)}")

    rs = facility["raceway_stats"]
    print(f"Raceway peak: {rs['peak']} / {RACEWAY_CAPACITY}, overflow fish: {rs['overflow']}")

    hold_times = [f["raceway_out"] - f["raceway_in"] for f in fish_list if f["raceway_out"] is not None]
    if hold_times:
        print(f"Mean time in raceway (h): {np.mean(hold_times):.2f}")
    



def main():
    env = simpy.Environment()
    
    #id is a unique number per fish, starting at 1, species is a string of the species of salmon, size_mm is a float of the size of the salmon, origin is a string wild or hatchery
    #pit_tagged is a boolean, arrival time will be a float, route will be a string(int?) for the route taken, alive will be a boolean, fate will be a string, cause of death will be a string 
    #fish_dict = {"id": [], "species": [], "size_mm": [], "origin": [], "pit_tagged": [], "arrival_time": [], "route": [], "alive": [], "fate": [], "cause_of_death": []}
    
    #list of fish, each fish is a dict
    fish_list = []
    
    #Assuming sample room capacity of 1, so 1 fish sampled at a time
    facility = {"separator": simpy.Resource(env, capacity=1), "sample_room": simpy.Resource(env, capacity=1), "raceway": [], "raceway_stats": {"peak": 0, "overflow": 0}}
    
    env.process(fish_arrival(env, fish_list, facility))
    env.process(transport_departures(env, facility))
    
    env.run(until=200)
    
    summarize(fish_list, facility)
    

    
if __name__ == "__main__":
    main()