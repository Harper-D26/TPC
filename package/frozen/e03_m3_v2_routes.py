"""Public route alternatives and itinerary quality for E03."""
from copy import deepcopy
from math import ceil

from e03_m3_ir import MEALS, cents, fee_ledger
from e03_m3_repair import amounts
from offline import clock, mins


def activities(plan):
    return [a for day in plan["itinerary"] for a in day["activities"]]


def walk_stats(plan):
    days = plan["itinerary"]
    walks, daily, minutes, chains, visits, meals = [], [], 0, 0, 0, 0
    for day in days:
        total = 0
        for a in day["activities"]:
            visits += a["type"] == "attraction"
            meals += a["type"] in MEALS
            legs = a.get("transports", [])
            chains += bool(legs)
            for leg in legs:
                minutes += mins(leg["end_time"]) - mins(leg["start_time"])
                if leg["mode"] == "walk":
                    walks.append(leg["distance"])
                    total += leg["distance"]
        daily.append(total)
    pref = [min(1, visits/(4*len(days))), max(0, min(1, 8/7-minutes/(105*chains))) if chains else 0,
            min(1, meals/(3*len(days)))]
    return dict(over10=sum(x>10 for x in walks), over20=sum(x>20 for x in walks), max_leg=max(walks,default=0),
                max_day=max(daily,default=0), total_km=sum(walks), preference=pref, visits=visits, meals=meals)


def quality(m):
    return (sum(m["preference"]) - .30*m["over20"] - .10*m["over10"] -
            .015*max(0, m["max_leg"]-5) - .006*max(0, m["max_day"]-15))


class RouteBook:
    def __init__(self, query, env):
        self.q, self.env = query, env
        self.cache = {}

    def get(self, start, end, depart, mode):
        key = (start, end, depart, mode)
        if key not in self.cache:
            self.cache[key] = self.fetch(start, end, depart, mode)
        return self.cache[key]

    def fetch(self, start, end, depart, mode):
        if start == end:
            return [], depart, 0
        if not 0 <= depart < 1440:
            return None
        try:
            raw = self.env.transportation.goto(self.q["target_city"], start, end, clock(depart), mode)
            expected = ["walk", "metro", "walk"] if mode == "metro" else [mode]
            if not isinstance(raw, list) or [leg["mode"] for leg in raw] != expected:
                return None
            legs = [dict(t) for t in raw]
            arrival = mins(legs[-1]["end_time"])
            if not depart <= arrival <= 1440:
                return None
            for leg in legs:
                price = float(leg["cost"])
                leg["price"] = price
                if leg["mode"] == "taxi":
                    leg["cars"] = ceil(self.q["people_number"]/4)
                    leg["cost"] = round(price*leg["cars"], 2)
                if leg["mode"] == "metro":
                    leg["tickets"] = self.q["people_number"]
                    leg["cost"] = round(price*leg["tickets"], 2)
            return legs, arrival, sum(cents(t["cost"]) for t in legs)
        except (ValueError, KeyError, TypeError):
            return None

    def options(self, start, end, depart, allowed):
        if start == end:
            return [([], depart, 0)]
        return [r for mode in allowed if (r := self.get(start, end, depart, mode)) is not None]


def burden(route):
    legs, arrival, _ = route
    duration = arrival - mins(legs[0]["start_time"]) if legs else 0
    walk = sum(t["distance"] for t in legs if t["mode"]=="walk")
    return duration + 3*walk + 12*max(0, walk-1.5) + 35*max(0, walk-5)


def reroute(plan, req, branch, book, check_time):
    """Choose modes under a single trip-wide allowance, preserving every existing activity and time."""
    rows = activities(plan)
    limits = amounts(req.branches[branch])
    ledger = fee_ledger(rows)
    limit = min(limits.get("transport", float("inf")),
                limits.get("total", float("inf")) - ledger["total"] + ledger["transport"])
    allowed = req.policy(branch)["allowed"]
    groups = []
    for i, a in enumerate(rows):
        old = a["transports"]
        if not old:
            continue
        check_time()
        opts = book.options(old[0]["start"], old[-1]["end"], mins(old[0]["start_time"]), allowed)
        opts = [r for r in opts if r[1] <= mins(a["start_time"])]
        if not opts:
            return None
        groups.append((i, opts))
    selected = [min(opts, key=lambda r:(r[2], burden(r))) for _,opts in groups]
    remaining = limit - sum(r[2] for r in selected)
    if remaining < 0:
        return None
    while True:
        choices = []
        for g, (_, opts) in enumerate(groups):
            old = selected[g]
            for option in opts:
                extra = option[2]-old[2]
                gain = burden(old)-burden(option)
                if gain > 1e-8 and extra <= remaining:
                    choices.append((gain/max(extra, 1), gain, g, option))
        if not choices:
            break
        _, _, idx, option = max(choices, key=lambda c:c[:2])
        remaining -= option[2]-selected[idx][2]
        selected[idx] = option
    updated = deepcopy(plan)
    new = activities(updated)
    for (idx, _), (legs, _, _) in zip(groups, selected):
        new[idx]["transports"] = legs
    return updated
