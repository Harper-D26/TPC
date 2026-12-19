"""Compile a draft using visible trip metadata and public sandbox facts only."""
from copy import deepcopy
from decimal import Decimal
import hashlib
import json
from math import ceil, isfinite
import re

from jsonschema import Draft7Validator
from offline import clock, mins
from trip_requirements import TripRequirements


ENV_RULES = (
    "Is_activity_grounded", "Is_intercity_transport_correct", "Is_attractions_correct",
    "Is_hotels_correct", "Is_restaurants_correct", "Is_transport_correct",
    "Is_time_correct", "Is_space_correct",
)
INTERCITY = {"train", "airplane"}
MEALS = {"breakfast", "lunch", "dinner"}
POIS = {"attraction", "accommodation"} | MEALS
MEAL_WINDOWS = {"breakfast": (360, 540), "lunch": (660, 840), "dinner": (1020, 1200)}


def amount(price, quantity):
    return float((Decimal(str(price)) * quantity).quantize(Decimal("0.01")))


def number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and isfinite(value) and value >= 0


def positive_integer(value):
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def minute(value):
    if not isinstance(value, str) or not re.fullmatch(r"\d{2}:\d{2}", value):
        raise ValueError("clock must use HH:MM")
    hours, minutes = map(int, value.split(":"))
    if hours > 24 or minutes > 59 or hours == 24 and minutes:
        raise ValueError("clock is outside one day")
    return mins(value)


def json_value(value):
    from chinatravel.data.load_datasets import NpEncoder
    return json.loads(json.dumps(value, cls=NpEncoder, allow_nan=False))


def changes(before, after, path=""):
    """Record values and presence separately, including reordered list entries."""
    if before == after:
        return []
    if isinstance(before, dict) and isinstance(after, dict):
        rows = []
        for key in sorted(before.keys() | after.keys()):
            child = path + "/" + str(key).replace("~", "~0").replace("/", "~1")
            if key in before and key in after:
                rows.extend(changes(before[key], after[key], child))
            else:
                rows.append(dict(path=child, before_present=key in before, before=before.get(key),
                                 after_present=key in after, after=after.get(key)))
        return rows
    if isinstance(before, list) and isinstance(after, list) and len(before) == len(after):
        return [row for i, (a, b) in enumerate(zip(before, after)) for row in changes(a, b, path+"/"+str(i))]
    return [dict(path=path or "/", before_present=True, before=before, after_present=True, after=after)]


def mode_policy(question):
    text = question["nature_language"]
    forbidden_taxi = re.search(
        r"\b(?:do not|don't|must not|never|avoid|without|no)\s+(?:want to\s+)?(?:use\s+)?taxis?\b",
        text, re.IGNORECASE)
    return dict(allowed=["walk", "metro"] if forbidden_taxi else ["walk", "metro", "taxi"],
                evidence=forbidden_taxi.group(0) if forbidden_taxi else None,
                scope="Explicit taxi prohibitions only. Full natural-language semantics remain with the planner.")


def validate_plan(question, plan, schema, requirements=None, policy=None):
    schema_errors = [dict(path="/"+"/".join(map(str, e.absolute_path)), message=e.message)
                     for e in Draft7Validator(schema).iter_errors(plan)]
    contract_errors = []
    allowed_modes = (policy or mode_policy(question))["allowed"]
    if isinstance(plan, dict):
        for field in ("people_number", "start_city", "target_city"):
            if plan.get(field) != question[field]:
                contract_errors.append(field+" must match the visible query")
        days = plan.get("itinerary", [])
        if isinstance(days, list):
            if len(days) != question["days"]:
                contract_errors.append("day count must match the query")
            for index, day in enumerate(days):
                if not isinstance(day, dict) or day.get("day") != index+1 or not day.get("activities"):
                    contract_errors.append(f"day {index+1} must be populated and consecutively numbered")
                if not isinstance(day, dict) or not isinstance(day.get("activities"), list):
                    continue
                for activity in day["activities"]:
                    if not isinstance(activity, dict):
                        continue
                    kind = activity.get("type")
                    label = kind if isinstance(kind, str) else "activity"
                    if not isinstance(kind, str):
                        contract_errors.append("activity type must be a string")
                        continue
                    for key in ("price", "cost"):
                        if not number(activity.get(key)):
                            contract_errors.append(label+" requires finite nonnegative "+key)
                    required = ["tickets"] if kind in INTERCITY | {"attraction"} else []
                    if kind == "accommodation":
                        required = ["room_type", "rooms"]
                    for key in required:
                        if not positive_integer(activity.get(key)):
                            contract_errors.append(f"{kind} requires positive {key}")
                    if kind == "accommodation" and all(positive_integer(activity.get(k)) for k in required):
                        if activity["rooms"]*activity["room_type"] < question["people_number"]:
                            contract_errors.append("room capacity must cover the group")
                    legs = activity.get("transports", [])
                    if not isinstance(legs, list):
                        continue
                    for leg in legs:
                        if not isinstance(leg, dict):
                            continue
                        if not isinstance(leg.get("mode"),str):
                            contract_errors.append("transport mode must be a string")
                            continue
                        key = {"taxi": "cars", "metro": "tickets"}.get(leg.get("mode"))
                        if key and not positive_integer(leg.get(key)):
                            contract_errors.append(leg["mode"]+" requires positive "+key)
                        if leg.get("mode") == "taxi" and positive_integer(leg.get("cars")) and leg["cars"] < ceil(question["people_number"]/4):
                            contract_errors.append("taxi capacity must cover the group")
                        for field in ("price", "cost", "distance"):
                            if not number(leg.get(field)):
                                contract_errors.append("transport requires finite nonnegative "+field)
                        if leg.get("mode") not in allowed_modes:
                            contract_errors.append("transport mode violates an explicit query prohibition")
    states = {}
    if schema_errors:
        states = {name: dict(status="SKIPPED", reason="schema failure") for name in ENV_RULES}
    else:
        from chinatravel.symbol_verification import commonsense_constraint as rules
        rules._set_tool_lang("en")
        for name in ENV_RULES:
            try:
                table, messages = getattr(rules, name)(question, plan)
                flags = [str(key) for key, value in table.iloc[0].items() if value]
                states[name] = dict(status="FAIL" if flags else "PASS", flags=flags, messages=messages)
            except Exception as exc:
                states[name] = dict(status="ERROR", error_type=type(exc).__name__, message=str(exc))
    request = None
    if requirements is not None:
        request = (dict(status="UNRESOLVED",branches=[],reason="schema failure") if schema_errors
                   else requirements.evaluate(plan))
    passed = (not schema_errors and not contract_errors and all(s["status"] == "PASS" for s in states.values())
              and (request is None or request["status"] == "PASS"))
    return dict(schema_pass=not schema_errors, schema_errors=schema_errors,
                contract_errors=sorted(set(contract_errors)), checks=states, passed=passed, request=request)


def rank(validation):
    states = validation["checks"].values()
    request = validation.get("request")
    return (not validation["schema_pass"], bool(request and request["status"] != "PASS"), not validation["passed"],
            sum(s["status"] == "ERROR" for s in states),
            sum(s["status"] != "PASS" for s in states) + len(validation["contract_errors"]))


class PlanCompiler:
    def __init__(self, question, env, schema, complete=True, requirements=None, branch=None, flexible=False):
        self.question = question
        self.env = env
        self.schema = schema
        self.records = {}
        self.evidence = []
        self.unresolved = []
        self.requirements = requirements or TripRequirements(question,env)
        self.branch = branch
        self.complete = complete
        self.flexible = flexible
        self.policy = self.requirements.policy(branch)
        self.route_cache = {}

    def issue(self, path, code, message):
        self.unresolved.append(dict(path=path, code=code, message=message))

    def lookup(self, activity, day, index, days):
        kind = activity.get("type")
        path = f"/itinerary/{day}/activities/{index}"
        city = self.question["target_city"]
        hotel_breakfast = False
        if not isinstance(kind, str):
            self.issue(path, "activity_type", "activity type must be a string")
            return
        try:
            if kind in INTERCITY:
                first = day == 0 and index == 0
                last = day == len(days)-1 and index == len(days[-1]["activities"])-1
                if not (first or last):
                    self.issue(path, "intercity_position", "intercity activity must be a trip boundary")
                    return
                origin, destination = (self.question["start_city"], city) if first else (city, self.question["start_city"])
                frame = self.env.intercitytransport.select(origin, destination, kind)
                key = "TrainID" if kind == "train" else "FlightID"
                if frame is not None:
                    frame = frame[frame[key] == activity.get(key)]
            elif kind in POIS:
                tool = {"attraction": self.env.attractions, "accommodation": self.env.accommodations}.get(kind, self.env.restaurants)
                frame = tool.select(city, "name", lambda name: name == activity.get("position"))
                if kind == "breakfast" and frame.empty:
                    frame = self.env.accommodations.select(city, "name", lambda name: name == activity.get("position"))
                    hotel_breakfast = True
            else:
                self.issue(path, "activity_type", "unsupported activity type")
                return
            if frame is None or len(frame) != 1:
                self.issue(path, "catalog_binding", "requires one exact record in the requested city, category and direction")
                return
            record = json_value(frame.iloc[0].to_dict())
        except (KeyError, TypeError, ValueError) as exc:
            self.issue(path, "catalog_error", str(exc))
            return
        self.records[day, index] = dict(record=record, hotel_breakfast=hotel_breakfast, source_path=path)
        self.evidence.append(dict(path=path, rule="unique exact catalog record", record=record,
            record_sha256=hashlib.sha256(json.dumps(record, sort_keys=True).encode()).hexdigest()))
        if kind in INTERCITY:
            for field, key in (("start", "From"), ("end", "To"), ("price", "Cost"),
                               ("start_time", "BeginTime"), ("end_time", "EndTime")):
                activity[field] = record[key]
            activity.pop("position", None)
            activity.pop("FlightID" if kind == "train" else "TrainID", None)
        else:
            activity["price"] = 0 if hotel_breakfast else record["price"]
            if kind == "accommodation":
                activity["room_type"] = int(record["numbed"])

    def quantities(self, activity, path):
        people = self.question["people_number"]
        kind = activity.get("type")
        if not isinstance(kind, str):
            kind = ""
        if number(activity.get("price")):
            if kind in INTERCITY | {"attraction"}:
                activity["tickets"] = people
                activity["cost"] = amount(activity["price"], people)
            elif kind in MEALS:
                activity["cost"] = amount(activity["price"], people)
            elif kind == "accommodation" and positive_integer(activity.get("room_type")):
                rooms = activity.get("rooms")
                rooms = rooms if positive_integer(rooms) else 0
                activity["rooms"] = max(rooms, ceil(people/activity["room_type"]))
                activity["cost"] = amount(activity["price"], activity["rooms"])
        else:
            self.issue(path+"/price", "price", "requires a finite nonnegative unit price")
        activity.setdefault("transports", [])
        if not isinstance(activity["transports"], list):
            self.issue(path+"/transports", "transport_shape", "transports must be a list")
            return
        for leg in activity["transports"]:
            if not isinstance(leg, dict):
                self.issue(path+"/transports", "transport_shape", "transport legs must be objects")
                continue
            mode = leg.get("mode")
            if mode == "walk":
                leg["cost"] = 0
            elif mode in ("taxi", "metro"):
                key, quantity = ("cars", ceil(people/4)) if mode == "taxi" else ("tickets", people)
                leg[key] = quantity
                if number(leg.get("price")):
                    leg["cost"] = amount(leg["price"], quantity)

    def routes(self, start, end, departure):
        if start == end:
            return [([], departure, 0)]
        result = []
        modes = self.policy["allowed"]
        for threshold in self.active("taxi_above"):
            from geopy.distance import geodesic
            a = self.env.poi.search(self.question["target_city"],start)
            b = self.env.poi.search(self.question["target_city"],end)
            if isinstance(a,tuple) and isinstance(b,tuple) and geodesic(a,b).km > threshold:
                modes = [m for m in modes if m=="taxi"]
        for mode in modes:
            key = (start, end, departure, mode)
            if key not in self.route_cache:
                try:
                    legs = self.env.transportation.goto(
                        self.question["target_city"], start, end, clock(departure), mode)
                    expected = ["walk", "metro", "walk"] if mode == "metro" else [mode]
                    if not isinstance(legs, list) or [leg.get("mode") for leg in legs] != expected:
                        legs = None
                    if legs:
                        legs = json_value(legs)
                        for leg in legs:
                            leg["price"] = leg["cost"]
                            if leg["mode"] == "taxi":
                                leg["cars"] = ceil(self.question["people_number"]/4)
                                leg["cost"] = amount(leg["price"], leg["cars"])
                            elif leg["mode"] == "metro":
                                leg["tickets"] = self.question["people_number"]
                                leg["cost"] = amount(leg["price"], leg["tickets"])
                        minute(legs[-1]["end_time"])
                except (KeyError, TypeError, ValueError):
                    legs = None
                self.route_cache[key] = legs
            legs = self.route_cache[key]
            if legs:
                arrival = minute(legs[-1]["end_time"])
                if departure <= arrival <= 1440:
                    result.append((deepcopy(legs), arrival, sum(leg["cost"] for leg in legs)))
        return result

    def active(self, kind):
        if self.branch is not None:
            return self.requirements.nodes(self.requirements.branches[self.branch],kind)
        if len(self.requirements.branches)==1:
            return self.requirements.nodes(self.requirements.branches[0],kind)
        return []

    def validate(self, plan):
        return validate_plan(self.question,plan,self.schema,self.requirements,self.policy)

    def schedule(self, canonical):
        candidate = deepcopy(canonical)
        previous = None
        for day_index, day in enumerate(candidate["itinerary"]):
            entries = [(a, self.records[day_index, index]) for index, a in enumerate(day["activities"])]
            hotels = [entry for entry in entries if entry[0]["type"] == "accommodation"]
            if len(hotels) != (1 if day_index < len(candidate["itinerary"])-1 else 0):
                raise ValueError("each non-final day needs exactly one unambiguous lodging event")
            entries = [entry for entry in entries if entry[0]["type"] != "accommodation"] + hotels
            states = [dict(time=360, location=previous, cost=0, activities=[])]
            for activity_index, (template, binding) in enumerate(entries):
                kind = template["type"]
                if day_index == 0 and activity_index == 0:
                    if kind not in INTERCITY or minute(template["end_time"]) <= minute(template["start_time"]):
                        raise ValueError("requires a bound same-day outbound service")
                    states = [dict(time=minute(template["end_time"]), location=template["end"],
                                   cost=0, activities=[deepcopy(template)])]
                    continue
                next_states = []
                for state in states:
                    place = template.get("position", template.get("start"))
                    for legs, arrival, fare in self.routes(state["location"], place, state["time"]):
                        activity = deepcopy(template)
                        if kind in INTERCITY:
                            if arrival > minute(activity["start_time"]) or minute(activity["end_time"]) <= minute(activity["start_time"]):
                                continue
                            location = activity["end"]
                        elif kind == "accommodation":
                            if arrival >= 1440:
                                continue
                            activity["start_time"], activity["end_time"] = clock(arrival), "24:00"
                            location = place
                        else:
                            duration = minute(activity["end_time"]) - minute(activity["start_time"])
                            if duration <= 0:
                                continue
                            record = binding["record"]
                            lower, upper = ((360, 540) if binding["hotel_breakfast"] else
                                            (minute(record["opentime"]), minute(record["endtime"])))
                            if upper <= lower:
                                upper += 1440
                            if kind in MEALS:
                                meal_start, meal_end = MEAL_WINDOWS[kind]
                                lower, upper = max(lower, meal_start), min(upper, meal_end)
                            for value in self.active("leave_min"):
                                if place==value["name"]:
                                    lower=max(lower,minute(value["time"])-duration)
                            for value in self.active("leave_max"):
                                if place==value["name"]:
                                    upper=min(upper,minute(value["time"]))
                            preferred = lower if self.flexible else minute(activity["start_time"])
                            start = max(arrival, preferred, lower)
                            if start + duration > min(upper, 1440):
                                continue
                            activity["start_time"], activity["end_time"] = clock(start), clock(start+duration)
                            location = place
                        activity["transports"] = legs
                        next_states.append(dict(time=minute(activity["end_time"]), location=location,
                            cost=state["cost"]+fare, activities=state["activities"]+[activity]))
                if not next_states:
                    raise ValueError("no feasible transfer and time window at "+binding["source_path"])
                # Earlier arrival and lower fare dominate for the same fixed activity order.
                frontier = []
                for state in sorted(next_states, key=lambda s: (s["cost"], s["time"])):
                    if not any(s["time"] <= state["time"] and s["cost"] <= state["cost"] for s in frontier):
                        frontier.append(state)
                states = frontier[:8]
            best = min(states, key=lambda s: (s["cost"], s["time"]))
            day["activities"] = best["activities"]
            previous = best["location"]
        return candidate

    def compile(self, draft):
        original = deepcopy(draft)
        baseline = self.validate(original)
        if baseline["passed"]:
            return original, dict(status="validated", selected="original", changes=[], evidence=[],
                                  unresolved=[], validation=baseline, transport_policy=self.policy,
                                  requirements=self.requirements.branches)
        canonical = deepcopy(original)
        days = canonical.get("itinerary") if isinstance(canonical, dict) else None
        if not isinstance(days, list) or not days or any(
                not isinstance(day, dict) or not isinstance(day.get("activities"), list) or
                any(not isinstance(a, dict) for a in day["activities"]) for day in days):
            return original, dict(status="needs_replanning", selected="original", changes=[], evidence=[],
                unresolved=[dict(path="/itinerary", code="missing_draft", message="requires a populated itinerary")],
                validation=baseline, transport_policy=self.policy)
        for key in ("people_number", "start_city", "target_city"):
            canonical[key] = self.question[key]
        for day_index, day in enumerate(days):
            day["day"] = day_index+1
            for index, activity in enumerate(day["activities"]):
                self.lookup(activity, day_index, index, days)
                self.quantities(activity, f"/itinerary/{day_index}/activities/{index}")
        candidates = [("canonical", canonical, self.validate(canonical))]
        if not self.unresolved and len(days) == self.question["days"]:
            try:
                scheduled = self.schedule(canonical)
                candidates.append(("scheduled", scheduled, self.validate(scheduled)))
            except (KeyError, TypeError, ValueError) as exc:
                self.issue("/itinerary", "schedule_conflict", str(exc))
        attempts = []
        reports = {}
        if self.complete and any(item["code"]=="catalog_binding" for item in self.unresolved):
            from candidate_repair import complete_candidates
            attempts = complete_candidates(self.question, canonical, self.env, self.requirements)
            for attempt in attempts:
                if attempt["status"] != "generated":
                    continue
                name = f"completed-{attempt['branch']}-{attempt['strategy']}"
                compiler = PlanCompiler(self.question,self.env,self.schema,False,self.requirements,attempt["branch"],True)
                output, report = compiler.compile(attempt["plan"])
                attempt.update(validation=report["validation"],unresolved=report["unresolved"])
                reports[name] = report
                if report["validation"]["request"]["status"]=="PASS":
                    candidates.append((name,output,report["validation"]))
        selected, output, validation = min(candidates, key=lambda c: rank(c[2]))
        if rank(baseline) < rank(validation):
            selected, output, validation = "original", original, baseline
        selected_report = reports.get(selected)
        return output, dict(status="validated" if validation["passed"] else "needs_replanning",
            selected=selected, changes=changes(original, output), evidence=self.evidence,
            unresolved=selected_report["unresolved"] if selected_report else self.unresolved,
            validation=validation, transport_policy=selected_report["transport_policy"] if selected_report else self.policy,
            route_queries=len(self.route_cache), beam_width=8, requirements=self.requirements.branches,
            candidate_attempts=attempts, completion_report=selected_report)


def compile_plan(question, draft, env, schema):
    return PlanCompiler(question, env, schema).compile(draft)
