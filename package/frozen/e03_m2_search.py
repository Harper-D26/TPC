"""Prioritize explicitly requested activities before the existing E03 search."""
import ast
from collections import Counter
from copy import deepcopy
from dataclasses import dataclass
from itertools import combinations, permutations, product
from math import ceil
import re
import time

from e03_m2 import ReliableE03
from offline import clock, mins
from plan_compile import MEAL_WINDOWS, PlanCompiler
from trip_requirements import TripRequirements


@dataclass(frozen=True)
class RequiredPlace:
    kind: str
    row: dict
    arrival_by: int | None = None
    duration: int = 60

    @property
    def name(self):
        return self.row["name"]


def exact_row(table, name):
    matches = table[table["name"].str.casefold() == name.casefold()]
    return matches.iloc[0].to_dict() if len(matches) == 1 else None


def required_sets(programs):
    for program in programs:
        for node in ast.walk(ast.parse(program)):
            if not (isinstance(node, ast.Compare) and len(node.ops) == 1 and isinstance(node.ops[0], ast.LtE)
                    and isinstance(node.left, ast.Set)):
                continue
            if all(isinstance(element, ast.Constant) and isinstance(element.value, str)
                   for element in node.left.elts):
                yield [element.value for element in node.left.elts]


def required_places(query, env, clauses):
    text = query["nature_language"]
    if re.search(r"\b(?:either of|any one of|at least one of) the following\b", text, re.I):
        return []
    city = query["target_city"]
    restaurants, attractions = env.restaurants.data[city], env.attractions.data[city]
    arrival = re.search(r"\barrive at (.+?) no later than (\d{2}:\d{2})\b", text, re.I)
    if arrival:
        # This reservation handles early meal deadlines. Later arrivals keep
        # their normal afternoon and dinner search choices.
        deadline = mins(arrival[2])
        if deadline >= MEAL_WINDOWS["lunch"][1]:
            return []
        row = exact_row(restaurants, arrival[1].strip())
        return [RequiredPlace("meal", row, arrival_by=deadline)] if row else []
    stay = re.search(r"\bstay at (.+?) for at least (\d+) minutes\b", text, re.I)
    if stay:
        row = exact_row(attractions, stay[1].strip())
        return [RequiredPlace("attraction", row, duration=int(stay[2]))] if row else []
    sets = list(required_sets(clauses.programs))
    meals = re.search(r"\btry the following restaurants\s*:\s*([^.!?]+)", text, re.I)
    require_intercity_budget = re.search(r"\bbudget for intercity transportation is\s+(\d+(?:\.\d+)?)", text, re.I)
    visit = re.search(r"\bvisit\s+([^.!?]+)", text, re.I)
    if meals:
        table, kind, group = restaurants, "meal", meals[1]
    elif visit and require_intercity_budget:
        table, kind, group = attractions, "attraction", visit[1]
    else:
        return []
    if re.search(r"\bor\b", group, re.I):
        return []
    for names in sets:
        if len(set(names)) != 3 or any(name.casefold() not in group.casefold() for name in names):
            continue
        rows = [exact_row(table, name) for name in names]
        if any(row is None for row in rows):
            continue
        places = [RequiredPlace(kind, row, duration=60 if kind == "meal" else
                               max(30, ceil(60 * row["recommendmintime"]))) for row in rows]
        if kind == "meal":
            # Keep the actual cached cuisine checks, including cases where the
            # requested restaurants cover only one of the cuisines in those checks.
            served = {row["cuisine"] for row in rows}
            cuisines = set(restaurants["cuisine"])
            for expected in sets:
                missing = set(expected) - served
                if len(missing) != 1 or not set(expected) <= cuisines:
                    continue
                extra = next(iter(missing))
                options = restaurants[restaurants["cuisine"] == extra].drop_duplicates("name", keep=False)
                if not options.empty:
                    choices = options.assign(
                        proximity=(options["lat"] - sum(r["lat"] for r in rows) / len(rows)) ** 2
                                  + (options["lon"] - sum(r["lon"] for r in rows) / len(rows)) ** 2
                    )
                    row = choices.sort_values(["proximity", "price", "name"]).iloc[0].to_dict()
                    places.append(RequiredPlace("meal", row))
                    break
        return places
    return []


def meal_windows(places, days):
    slots = [(day, kind) for day in range(days) for kind in ("breakfast", "lunch", "dinner")]
    for schedule in combinations(slots, len(places)):
        for order in permutations(places):
            daily = [[] for _ in range(days)]
            for (day, kind), place in zip(schedule, order):
                begin, end = MEAL_WINDOWS[kind]
                start = max(begin, mins(place.row["opentime"]))
                close = min(end, mins(place.row["endtime"]))
                if place.arrival_by is not None and start > place.arrival_by:
                    break
                duration = min(place.duration, close - start)
                if duration < 30:
                    break
                daily[day].append((kind, place, duration))
            else:
                yield daily
                if len(places) == 1 and place.arrival_by is not None:
                    # The shorter alternative can also satisfy a stricter
                    # cached deadline on the end time.
                    shorter = place.arrival_by - start
                    if 20 <= shorter < duration:
                        daily[day][0] = (kind, place, shorter)
                        yield daily


def attraction_windows(places, days):
    for assignments in product(range(days), repeat=len(places)):
        if max(Counter(assignments).values()) > 2:
            continue
        for order in permutations(zip(assignments, places)):
            daily = [[] for _ in range(days)]
            for day, place in order:
                daily[day].append(("attraction", place, place.duration))
            yield daily


def hotels(seed, env, query, places):
    city = query["target_city"]
    people = query["people_number"]
    table = env.accommodations.data[city].drop_duplicates("name", keep=False)
    seed_hotel = next((a["position"] for d in seed["itinerary"] for a in d["activities"]
                       if a["type"] == "accommodation"), None)
    names = [seed_hotel] if seed_hotel else []
    lat = sum(place.row["lat"] for place in places) / len(places)
    lon = sum(place.row["lon"] for place in places) / len(places)
    for beds, options in table.groupby("numbed", sort=True):
        row = options.assign(
            distance=(options["lat"] - lat) ** 2 + (options["lon"] - lon) ** 2,
            party_cost=options["price"] * ceil(people / beds),
        ).sort_values(["party_cost", "distance", "name"]).iloc[0]
        names.append(row["name"])
    return list(dict.fromkeys(names))


def required_draft(seed, schedule, hotel, compiler, *, optional_visits):
    days = []
    deadlines = []
    for day, entries in enumerate(schedule):
        before = seed["itinerary"][day]["activities"]
        activities = [deepcopy(before[0])] if day == 0 else []
        if day and all(kind != "breakfast" for kind, _, _ in entries):
            activities.append(dict(type="breakfast", position=hotel, start_time="07:00", end_time="07:30"))
        for kind, place, duration in entries:
            opening = mins(place.row["opentime"])
            activities.append(dict(type=kind, position=place.name, start_time=clock(opening),
                                   end_time=clock(opening + duration)))
            if place.arrival_by is not None:
                deadlines.append(dict(name=place.name, time=clock(place.arrival_by + duration)))
        if optional_visits and not entries:
            activities.extend(deepcopy(a) for a in before if a["type"] == "attraction")
        if day < len(schedule) - 1:
            activities.append(dict(type="accommodation", position=hotel, start_time="20:00", end_time="24:00"))
        else:
            activities.append(deepcopy(before[-1]))
        days.append(dict(day=day + 1, activities=activities))
    compiler.deadlines = deadlines
    compiler.records.clear()
    compiler.unresolved.clear()
    compiler.evidence.clear()
    for day, row in enumerate(days):
        for index, activity in enumerate(row["activities"]):
            compiler.lookup(activity, day, index, days)
            compiler.quantities(activity, f"{day}/{index}")
    if compiler.unresolved:
        raise ValueError("required-activity draft has an unbound record")
    return compiler.schedule(dict(seed, itinerary=days))


class RequiredActivityCompiler(PlanCompiler):
    def active(self, kind):
        existing = super().active(kind)
        return existing + self.deadlines if kind == "leave_max" else existing


def free_alternative_is_verified(query, seed):
    people = "one person|1 person" if query["people_number"] == 1 else f"{query['people_number']} people"
    origin, city = (re.escape(query[key]) for key in ("start_city", "target_city"))
    text = query["nature_language"]
    form = (
        rf"(?:we are\s+)?(?:{people}),?\s+traveling from {origin} to {city} for {query['days']} days"
        r"[,.]\s*(?:must meet at least one|and we need to satisfy either) of the following:\s*"
        r"1\.\s*only visit free attractions\s*2\.\s*(?:cross-city transportation|total travel)"
        r" budget is \d+(?:\.\d+)?\.?\s*"
    )
    if not re.fullmatch(form, text.strip(), re.I):
        return False
    visits = [act for day in seed["itinerary"] for act in day["activities"] if act["type"] == "attraction"]
    return bool(visits) and all(act["price"] == 0 for act in visits)


class Round2E03(ReliableE03):
    def __init__(self, *args, early_stop, schedule_required, **kwargs):
        super().__init__(*args, **kwargs)
        self.early_stop = early_stop
        self.schedule_required = schedule_required
        self.stage_stop = None
        self.required_attempts = 0
        self.required_names = []
        self.required_seconds = 0.0

    def schedule_requested_activities(self, query, places):
        started = time.monotonic()
        limit = min(self.deadline, started + 8)
        self.required_names = [place.name for place in places]
        seed = self.best
        env = self.env
        req = TripRequirements(query, env)
        compiler = RequiredActivityCompiler(query, env, self.validator.schema, complete=False,
                                            requirements=req, flexible=True)
        compiler.deadlines = []
        modes = compiler.policy["allowed"]
        if re.search(r"\bdistance between two locations exceeds[^.]+(?:\.\d+)?\s*km,?\s*take a taxi",
                     query["nature_language"], re.I):
            modes = [mode for mode in modes if mode == "taxi"]
        compiler.policy["allowed"] = modes
        lodging = hotels(seed, env, query, places)
        windows = meal_windows if places[0].kind == "meal" else attraction_windows
        budget_checks = [node for branch in req.branches for node in branch["nodes"] if node["kind"] == "budget"]
        first_complete = None
        try:
            for daily in windows(places, query["days"]):
                for hotel in lodging:
                    for optional in (True, False):
                        if time.monotonic() >= limit:
                            return False
                        self.required_attempts += 1
                        try:
                            candidate = required_draft(seed, daily, hotel, compiler, optional_visits=optional)
                        except (ValueError, IndexError, KeyError, TypeError):
                            continue
                        acts = [a for day in candidate["itinerary"] for a in day["activities"]]
                        if any(req.node_passes(check, acts) is not True for check in budget_checks):
                            continue
                        if not all(self.clauses.evaluate(candidate, protect_plan=True)):
                            continue
                        passed, _ = self.consider(query, candidate, "required_activities")
                        if passed:
                            first_complete = time.monotonic() - started
                            return True
            return False
        finally:
            self.required_seconds = time.monotonic() - started
            self.required_first_valid_seconds = first_complete

    def symbolic_search(self, query):
        if self.best and self.early_stop and self.best_rank[0] == len(self.clauses.codes):
            if free_alternative_is_verified(query, self.best):
                self.stage_stop = "verified_seed_early_stop"
                return True, self.best
        if self.best and self.schedule_required:
            places = required_places(query, self.env, self.clauses)
            if places and self.schedule_requested_activities(query, places):
                self.stage_stop = "required_activities_satisfied"
                return True, self.best
        return super().symbolic_search(query)

    def search(self, query, cap, env):
        plan, status = super().search(query, cap, env)
        if self.stage_stop:
            status["stop"] = self.stage_stop
        status.update(required_names=self.required_names, required_attempts=self.required_attempts,
                      required_seconds=self.required_seconds,
                      required_first_valid_seconds=getattr(self, "required_first_valid_seconds", None))
        return plan, status
