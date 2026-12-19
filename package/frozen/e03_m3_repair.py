"""Small, bounded itinerary repairs for certified E03 requirements."""
from copy import copy, deepcopy
from itertools import islice, product
from math import ceil
import time

from chinatravel.agent.utils import decode_numpy_dict
from e03_m2 import environment_issues
from e03_m2_search import (RequiredActivityCompiler, RequiredPlace, attraction_windows,
                           meal_windows, required_draft)
from candidate_repair import CandidateBuilder
from offline import solve
from e03_m3_ir import MEALS, cents, fee_ledger
from trip_requirements import normalized


class RepairDeadline(Exception):
    pass


class TimedCompiler(RequiredActivityCompiler):
    def __init__(self, *args, deadline, **kwargs):
        super().__init__(*args, **kwargs)
        self.deadline = deadline
        self.deadlines = []

    def routes(self, *args):
        if time.monotonic() >= self.deadline:
            raise RepairDeadline()
        return super().routes(*args)


def activity_rows(plan):
    return [a for day in plan["itinerary"] for a in day["activities"]]


def amounts(branch):
    result = {}
    for node in branch["nodes"]:
        if node["kind"] == "budget":
            scope = node["value"]["sector"]
            result[scope] = min(result.get(scope, float("inf")), node["value"]["cents"])
    return result


def place_obligations(req, branch):
    locations = {}
    for node in branch["nodes"]:
        kind, value = node["kind"], node["value"]
        if kind in ("arrive_by", "duration_min", "leave_min", "leave_max"):
            place_type = "meal" if value["place_type"] == "restaurant" else "attraction"
            times = locations.setdefault((place_type, value["name"]), {})
            times[kind] = value.get("time", value.get("minutes"))
        elif kind == "restaurant_any":
            locations.setdefault(("meal", value[0]), {})
        elif kind == "attraction_name":
            locations.setdefault(("attraction", value), {})
        elif kind == "cuisine_any":
            options = req.restaurants[req.restaurants["cuisine"].map(normalized).isin(normalized(v) for v in value)]
            if len(options):
                row = options.sort_values(["price", "name"]).iloc[0]
                locations.setdefault(("meal", row["name"]), {})
        elif kind == "attraction_type":
            options = req.attractions[req.attractions["type"].map(normalized) == normalized(value)]
            if len(options):
                row = options.sort_values(["price","name"]).iloc[0]
                locations.setdefault(("attraction", row["name"]), {})
    return locations


def trim_discretionary(plan, branch, required):
    """Remove only optional spending needed to meet a recognized component cap."""
    draft = deepcopy(plan)
    rows = activity_rows(draft)
    limits = amounts(branch)
    if any(a["kind"] == "free_attractions" for a in branch["nodes"]):
        limits["sightseeing"] = 0
    by_kind = {
        "dining": [a for a in rows if a["type"] in MEALS and a.get("position") not in required],
        "sightseeing": [a for a in rows if a["type"] == "attraction" and a.get("position") not in required],
    }
    costs = fee_ledger(rows)
    remove = set()
    for scope, entries in by_kind.items():
        for item in sorted(entries, key=lambda a: -cents(a["cost"])):
            if costs[scope] <= limits.get(scope, float("inf")):
                break
            costs[scope] -= cents(item["cost"])
            costs["total"] -= cents(item["cost"])
            remove.add(id(item))
    optional = sorted([a for entries in by_kind.values() for a in entries if id(a) not in remove],
                      key=lambda a: -cents(a["cost"]))
    for item in optional:
        if costs["total"] <= limits.get("total", float("inf")) or cents(item["cost"]) == 0:
            break
        costs["total"] -= cents(item["cost"])
        remove.add(id(item))
    for day in draft["itinerary"]:
        day["activities"] = [a for a in day["activities"] if id(a) not in remove]
    return draft


def rebind_and_schedule(plan, compiler):
    draft = deepcopy(plan)
    days = draft["itinerary"]
    compiler.records.clear()
    compiler.unresolved.clear()
    compiler.evidence.clear()
    for day_index, day in enumerate(days):
        for index, activity in enumerate(day["activities"]):
            compiler.lookup(activity, day_index, index, days)
            compiler.quantities(activity, f"{day_index}/{index}")
    if compiler.unresolved:
        raise ValueError("some activity records could not be uniquely bound")
    return compiler.schedule(draft)


def eligible_hotels(req, branch, seed):
    rows = req.hotels.drop_duplicates("name", keep=False)
    checks = [n for n in branch["nodes"] if n["kind"] in ("hotel_names","hotel_radius","hotel_feature","beds")]
    nightly = {}
    limit = amounts(branch).get("accommodation", float("inf"))
    for row in rows.to_dict("records"):
        if row["numbed"] <= 0:
            continue
        lodging = cents(row["price"]) * ceil(req.question["people_number"]/row["numbed"])
        if lodging*(req.question["days"]-1) > limit:
            continue
        name = row["name"]
        if all(req.node_passes(node,[dict(type="accommodation",position=name)]) for node in checks):
            nightly[name] = lodging
    hotel = next((a["position"] for a in activity_rows(seed) if a["type"]=="accommodation"), None)
    choices = sorted(nightly, key=lambda x: (nightly[x], x))[:3]
    if hotel in nightly:
        choices.insert(0, hotel)
    return list(dict.fromkeys(choices))


def visit_layouts(req, obligations):
    if len(obligations) > 4:
        return
    meals, visits = [], []
    for (kind, name), limits in obligations.items():
        table = req.restaurants if kind == "meal" else req.attractions
        row = req.row(name,table)
        if row is None:
            return
        minutes = 45 if kind == "meal" else max(30,ceil(row["recommendmintime"]*60))
        place = RequiredPlace(kind,row.to_dict(),
                              arrival_by=None if "arrive_by" not in limits else parse_time(limits["arrive_by"]),
                              duration=limits.get("duration_min",minutes))
        (meals if kind == "meal" else visits).append(place)
    days = req.question["days"]
    empty = [[] for _ in range(days)]
    for daily_visits in attraction_windows(visits,days) if visits else [empty]:
        for daily_meals in meal_windows(meals,days) if meals else [empty]:
            yield [sorted([*a,*b],key=lambda n: n[1].row["opentime"]) for a,b in zip(daily_visits,daily_meals)]


def parse_time(value):
    hour, minute = map(int,value.split(":"))
    return hour*60+minute


def repair(query, env, validator, req, original, deadline):
    """Produce alternatives from current public tools. The typed tree certifies every replacement."""
    city = query["target_city"]
    tools = copy(env.accommodations)
    tools.data = dict(tools.data)
    rows = tools.data[city]
    tools.data[city] = rows.drop_duplicates(subset=[k for k in rows if k!="id"],keep="first")
    planning_env = copy(env)
    planning_env.accommodations = tools
    req.hotels = tools.data[city]

    best = None
    best_rank = (-1, -1)
    attempts = 0
    errors = []
    def consider(raw, source):
        nonlocal attempts, best, best_rank
        attempts += 1
        if time.monotonic() >= deadline:
            raise RepairDeadline()
        plan = decode_numpy_dict(raw)
        verdict = req.evaluate(plan)
        if verdict["status"] != "PASS":
            return
        rows = activity_rows(plan)
        rank = (sum(a["type"] == "attraction" or a["type"] in MEALS for a in rows),
                -verdict["ledger_cents"]["total"])
        if rank <= best_rank or environment_issues(query,plan,validator):
            return
        if time.monotonic() < deadline:
            best = plan, source
            best_rank = rank

    try:
        seed = solve(query,planning_env)
        consider(seed,"semantic_basic")
        origins = [("original", original), ("basic", seed)] if original else [("basic", seed)]
        for index in req.repairs:
            branch = req.branches[index]
            obligations = place_obligations(req,branch)
            required_names = {name for _, name in obligations}
            compiler = TimedCompiler(query,planning_env,validator.schema,complete=False,
                                     requirements=req,branch=index,flexible=True,deadline=deadline)
            for source, initial in origins:
                if time.monotonic() >= deadline:
                    raise RepairDeadline()
                trimmed = trim_discretionary(initial,branch,required_names)
                for plan in (initial,trimmed) if trimmed != initial else (initial,):
                    try:
                        candidate = rebind_and_schedule(plan,compiler)
                    except ValueError as exc:
                        errors.append(str(exc))
                        continue
                    consider(candidate,f"semantic_reschedule_{source}")
            lodging = eligible_hotels(req,branch,seed)
            skeletons = [seed]
            try:
                alternate = deepcopy(seed)
                builder = CandidateBuilder(query,seed,planning_env,req,index,"economy")
                alternate["itinerary"][0]["activities"][0] = builder.service(True)
                alternate["itinerary"][-1]["activities"][-1] = builder.service(False)
                skeletons.insert(0,alternate)
            except (KeyError,TypeError,ValueError):
                pass
            if any(n["kind"] in ("outbound_mode","return_mode") for n in branch["nodes"]):
                skeletons = skeletons[:1]
            layouts = islice(visit_layouts(req,obligations),12)
            for layout in layouts:
                for draft, hotel, optional in product(skeletons,lodging,(True,False)):
                    if time.monotonic() >= deadline:
                        raise RepairDeadline()
                    try:
                        candidate = required_draft(draft,layout,hotel,compiler,optional_visits=optional)
                    except ValueError as exc:
                        errors.append(str(exc))
                        continue
                    consider(candidate,"semantic_branch")
                if best:
                    break
    except RepairDeadline:
        pass
    return best, dict(candidates_checked=attempts,
                      schedule_errors=list(dict.fromkeys(errors))[:4],
                      elapsed_to_deadline=time.monotonic() >= deadline)
