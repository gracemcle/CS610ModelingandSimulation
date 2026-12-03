"""Build the PNNL-derived default configs from the PNNL-29052 report JSON.

Regenerates the "species" block of config/passage_default.json and the
"handling" block (Table 3.2) of config/facility_default.json. Every other key
in those files is kept as it is, so hand edits there survive. The barge defaults are written by hand because the
report has no barge data.

Run this again only if the report extraction changes; edit a copy of the output
(not this script) to set up an experiment.

    python build_default_configs.py [report.json] [passage_out.json] [facility.json]
"""

import json
import sys
from pathlib import Path

CONFIG_DIR = Path(__file__).resolve().parent.parent / "config"
REPORT_PATH = CONFIG_DIR / "pnnl29052_full_report.json"
OUT_PATH = CONFIG_DIR / "passage_default.json"
FACILITY_PATH = CONFIG_DIR / "facility_default.json"

SPECIES_FIGURE = {"CH1": "4.6", "STH": "4.8"}  # day/night passage share figures

# Passage names used in the figure data -> row names in Table ES.3
SURVIVAL_KEY = {
    "Spillway": "Unmodified Spill Bay",
    "RSW": "Removable Spillway Weir",
    "JBS": "Juvenile Bypass System",
    "Turbine": "Turbine",
}
SURVIVAL_MODEL = "VIPRE"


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
                    table[period][passage] = round(
                        table[period].get(passage, 0) + share, 4)
    return table


def time_dist(d):
    return {"min": d["range_h"]["min"], "median": d["median"],
            "mean": d["mean"], "max": d["range_h"]["max"]}


def build(report):
    tables, figures = report["tables"], report["figures"]
    handled = tables["3.2"]["data"]

    species = {}
    for sp, fig in SPECIES_FIGURE.items():
        survival = tables["ES.3"]["data"][sp]
        times = tables["4.3"]["data"][sp]
        species[sp] = {
            "passage_share": build_passage_table(figures[fig]["data"]),
            "passage_survival": {p: survival[key][SURVIVAL_MODEL]
                                 for p, key in SURVIVAL_KEY.items()},
            "forebay_time_h": time_dist(times["forebay"]),
            "tailrace_time_h": time_dist(times["tailrace"]),
            "pit_tag_rate": round(handled["previously_tagged"][sp]
                                  / handled["total_handled"][sp], 4),
            "published_efficiency": tables["4.2"]["data"][sp],
        }

    return {
        "_notes": {
            "source": report["metadata"]["source"],
            "passage_share": "Figures 4.6 (CH1) and 4.8 (STH), percent of fish by "
                             "passage, day and night; normalized when drawn",
            "passage_survival": f"Table ES.3, {SURVIVAL_MODEL} estimate and SE",
            "forebay_time_h / tailrace_time_h": "Table 4.3 (hours)",
            "pit_tag_rate": "Table 3.2: fish already tagged / fish handled at LGR",
            "published_efficiency": "Table 4.2, for validation only",
            "predation_hazard_per_h": "PLACEHOLDER, to calibrate",
            "daylight_hours": "PLACEHOLDER",
            "pool_collection": "PLACEHOLDER rate: share of fish entering the forebay that are collected in the LGR pool and barged (barge_default.json direct and delayed survival apply)",
            "jbs": "PLACEHOLDER",
            "arrivals": "PLACEHOLDER run settings; CLI flags override",
        },
        "species": species,
        "sample_survival_uncertainty": True,
        "predation_hazard_per_h": {"forebay": 0.002, "tailrace": 0.05},
        "daylight_hours": {"start": 6, "end": 20},
        "pool_collection": {"rate": 0.05},
        "jbs": {
            "n_gatewells": 18,
            "n_orifices": 2,
            "search_rate_per_h": 0.5,
            "crowding_k": 0.001,
            "pass_time_h": 5 / 3600,
            "channel_time_h": 0.1,
            "flume_time_h": 0.15,
        },
        "arrivals": {
            "species": "CH1",
            "n_fish": 1000,
            "mean_interarrival_h": 0.01,
            "start_hour": 0.0,
        },
    }


def build_handling(report):
    """Per-species handling probabilities for sampled fish, from Table 3.2.

    PNNL's handling steps for fish collected at the LGR facility, in order:
    previously tagged -> wrong size -> excluded for condition -> tagged
    -> post-tagging death -> PIT tag lost. Each probability is conditional on
    the fish reaching that step, so the counts divide by the step before.
    """
    d = report["tables"]["3.2"]["data"]
    size_key = "fork_length_more_than_175mm_CH_or_300mm_STH"
    handling = {}
    for sp in d["total_handled"]:
        total = d["total_handled"][sp]
        prev = d["previously_tagged"][sp]
        wrong_size = d["fork_length_less_than_95mm"][sp] + d[size_key][sp]
        met = d["met_all_acceptance_criteria"][sp]
        excluded = d["excluded_for_condition"][sp]
        tagged = d["number_tagged_for_live_release"][sp]
        handling[sp] = {
            "previously_tagged": round(prev / total, 4),  # validation only
            "size_ineligible": round(wrong_size / (total - prev), 4),
            "condition_excluded": round(excluded / met, 4),
            "tagged": round(tagged / (met - excluded), 4),
            "tagging_mortality": round(d["post_tagging_mortality"][sp] / tagged, 4),
            "pit_tag_loss": round(d["pre_release_PIT_tag_loss"][sp] / tagged, 4),
        }
    return handling


def update_facility(report, path):
    with open(path) as f:
        facility = json.load(f)
    facility["handling"] = build_handling(report)
    facility.setdefault("_notes", {})["handling"] = (
        "Table 3.2, per species, applied to sampled fish; each step is conditional "
        "on the one before: size_ineligible = wrong size / (handled - previously "
        "tagged); condition_excluded = excluded / met criteria; tagged = tagged / "
        "(met - excluded); tagging_mortality and pit_tag_loss = count / tagged. "
        "previously_tagged is the published share of handled fish already tagged, "
        "used only to check the simulation (the tags themselves are set when fish "
        "are generated, from pit_tag_rate in passage_default.json)")
    with open(path, "w") as f:
        json.dump(facility, f, indent=2)
        f.write("\n")


if __name__ == "__main__":
    report_path = Path(sys.argv[1]) if len(sys.argv) > 1 else REPORT_PATH
    out_path = Path(sys.argv[2]) if len(sys.argv) > 2 else OUT_PATH
    facility_path = Path(sys.argv[3]) if len(sys.argv) > 3 else FACILITY_PATH
    with open(report_path) as f:
        report = json.load(f)
    passage = build(report)
    if out_path.exists():
        # Keep hand-set settings (placeholders, run settings); only the
        # PNNL-derived species data and its notes are regenerated.
        with open(out_path) as f:
            old = json.load(f)
        for key, value in old.items():
            if key not in ("species", "_notes"):
                passage[key] = value
    with open(out_path, "w") as f:
        json.dump(passage, f, indent=2)
        f.write("\n")
    print(f"Wrote {out_path}")
    update_facility(report, facility_path)
    print(f"Updated the handling block in {facility_path}")
