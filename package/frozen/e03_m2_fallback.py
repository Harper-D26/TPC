"""Bounded, label-free itinerary construction when no E03 translation is available."""
from copy import copy, deepcopy
from itertools import product
from math import ceil
import re
import time

from candidate_repair import CandidateBuilder
from e03_m2 import environment_issues
from e03_m2_search import RequiredPlace, attraction_windows, exact_row, meal_windows, required_draft
from offline import solve
from plan_compile import PlanCompiler
from trip_requirements import TripRequirements, normalized


FALLBACK_SECONDS = 5
SECTORS = {
    "total travel": "total", "total trip": "total", "total": "total", "trip": "total",
    "inter city transportation": "intercity", "intercity transportation": "intercity",
    "intra city travel": "transport", "intra city transportation": "transport",
    "sightseeing": "sightseeing", "dining": "dining", "accommodation": "accommodation",
}
BUDGET_FORMS = (
    r"(?:the |a )?(?P<sector>.+?) budget(?:\s+is|\s+of|\s*:)\s+(?P<amount>\d+(?:\.\d+)?)",
    r"(?:the |a )?budget for (?P<sector>.+?) is\s+(?P<amount>\d+(?:\.\d+)?)",
    r"(?:the |a )?budget of (?P<amount>\d+(?:\.\d+)?) for (?P<sector>.+)",
)
CLAUSE_BREAK = re.compile(
    r"[;\n]+|\.\s+(?=(?:total|(?:the )?budget|stay|visit|accommodation|we)\b)"
    r"|,\s+(?=(?:total|accommodation|dining|budget)\b)"
    r"|,\s+and\s+(?=(?:we\s+)?(?:do not|want|prefer)\b)", re.I,
)


def request_body(query):
    people = query["people_number"]
    party = rf"(?:{people}\s+(?:people|person)|a group of {people}|{people} of us(?: are)?"
    party += r"|one person)" if people == 1 else ")"
    origin, city = (re.escape(query[key]) for key in ("start_city", "target_city"))
    intro = (rf"(?:we are )?{party},?\s+(?:traveling|travelling|departing) from {origin}"
             rf"(?:,\s*travel(?:l)?ing)? to {city} for (?:a )?{query['days']}[ -]days?(?: trip)?\b")
    text = query["nature_language"].strip()
    prefix = re.match(intro, text, re.I)
    if prefix is None:
        return text, ["Trip introduction could not be separated from requirements"]
    return text[prefix.end():].lstrip(".,: \r\n"), []


def request_branches(body):
    numbered = re.split(r"(?<!\S)(\d+)\.\s+", body)
    header = re.fullmatch(
        r"(?:the trip must satisfy|(?:and )?(?:we )?need to meet|must meet|please satisfy)"
        r"\s+(?:any one|at least one) of the following(?:\s+(?:conditions|requirements))?\s*:\s*",
        numbered[0], re.I,
    )
    if header and len(numbered) >= 5 and numbered[1::2] == [str(i) for i in range(1, len(numbered) // 2 + 1)]:
        return numbered[2::2]
    return [body]


def catalog_names(text, frame):
    names = TripRequirements.names_in(text, frame)
    residue = text
    for name in names:
        residue = re.sub(re.escape(name), "", residue, flags=re.I)
    residue = re.sub(r"\b(?:and|or)\b", "", residue, flags=re.I)
    return names if names and not residue.strip(" ,\"'“”") else []


def features(row):
    return {normalized(part) for part in re.split(r"[,;|/]", str(row["featurehoteltype"]))}


class LocalRequirements(TripRequirements):
    """Recognize a limited set of complete clauses, retaining all other text as unresolved."""

    def __init__(self, query, env):
        self.question = query
        self.env = env
        self.city = city = query["target_city"]
        self.hotels = env.accommodations.data[city]
        self.restaurants = env.restaurants.data[city]
        self.attractions = env.attractions.data[city]
        body, prefix_issues = request_body(query)
        self.branches = []
        for text in request_branches(body):
            parsed = dict(text=text, nodes=[], unsupported=list(prefix_issues))
            clean = re.sub(r"^(?:with (?:the )?(?:following )?)?requirements?\s*:\s*", "", text.strip(), flags=re.I)
            for clause in CLAUSE_BREAK.split(clean):
                evidence = clause.strip(" -.\r\n")
                if not evidence:
                    continue
                nodes = self.parse_clause(evidence)
                if not nodes:
                    parsed["unsupported"].append(evidence)
                parsed["nodes"].extend(dict(kind=k, value=v, evidence=evidence) for k, v in nodes)
            if not parsed["nodes"] and not parsed["unsupported"]:
                parsed["unsupported"].append("No explicit requirements recognized")
            self.branches.append(parsed)

    def parse_clause(self, text):
        text = re.sub(r"^(?:we\s+)?(?:would like|want|wish|prefer)\s+to\s+", "", text, flags=re.I)
        for form in BUDGET_FORMS:
            match = re.fullmatch(form, text, re.I)
            if match and normalized(match["sector"]) in SECTORS:
                return [("budget", dict(sector=SECTORS[normalized(match["sector"])], maximum=float(match["amount"])))]
        if re.fullmatch(r"(?:we )?only (?:want to +)?visit free attractions", text, re.I):
            return [("free_attractions", True)]
        if re.fullmatch(r"stay in (?:a )?single[- ]bed rooms?", text, re.I):
            return [("beds", 1)]
        if re.fullmatch(r"stay in (?:a )?twin[- ]bed rooms?", text, re.I):
            return [("beds", 2)]
        match = re.fullmatch(
            r"stay (?:at|in) (?:one of the following hotel types\s*[:–-]\s*|"
            r"a hotel of the type\s+)(.+)|stay in (?:a )?(.+?) type hotel", text, re.I,
        )
        if match:
            return [("hotel_feature", normalized(match[1] or match[2]))]
        match = re.fullmatch(r"stay at\s+(?:the following hotel\s*:\s*)?(.+)", text, re.I)
        if match and (names := catalog_names(match[1], self.hotels)):
            return [("hotel_names", names)]
        if re.fullmatch(r"(?:we )?(?:do not|don't) (?:want to |wish to )?"
                        r"(?:use|take) taxis?(?: for (?:intra-city travel|travel within the city|"
                        r"transportation within the city))?", text, re.I):
            return [("mode_not", "taxi")]
        if re.fullmatch(r"(?:we )?(?:do not|don't) (?:want to |wish to )?"
                        r"(?:travel within the city by walking|walk(?: within the city)?)", text, re.I):
            return [("mode_not", "walk")]
        match = re.fullmatch(r"try\s+(?:(one of)\s+(?:the following\s+)?)?"
                             r"(?:the following |these |the )?restaurants?\s*:?\s*(.+)", text, re.I)
        if match and (names := catalog_names(match[2], self.restaurants)):
            return [("restaurant_any", names)] if match[1] else [("restaurant_any", [name]) for name in names]
        match = re.fullmatch(r"visit\s+(?:the following attractions\s*:\s*)?(.+)", text, re.I)
        if match and (names := catalog_names(match[1], self.attractions)):
            return [("attraction_name", name) for name in names]
        match = re.fullmatch(r"(?:we )?(?:do not|don't) (?:want to |wish to )?visit\s+(.+)", text, re.I)
        if match:
            if names := catalog_names(match[1], self.attractions):
                return [("attraction_not", name) for name in names]
            categories = {normalized(value) for value in self.attractions["type"]}
            values = [normalized(value) for value in re.split(r"\b(?:and|or)\b|,", match[1], flags=re.I)]
            values = ["university campus" if value == "university campuses" else value for value in values]
            values = [value[:-1] if value not in categories and value.endswith("s") else value for value in values]
            if all(value in categories for value in values):
                return [("attraction_type_not", value) for value in values]
        match = re.fullmatch(r"(?:we )?(?:do not|don't) (?:want to |wish to )?try (?:the following type of restaurant"
                             r"|restaurants? of the type)\s*:?\s*(.+)", text, re.I)
        if match and normalized(match[1]) in {normalized(value) for value in self.restaurants["cuisine"]}:
            return [("cuisine_not", [match[1]])]
        return []

    def node_passes(self, node, activities):
        kind, value = node["kind"], node["value"]
        if kind == "hotel_feature":
            hotels = [self.row(a["position"], self.hotels) for a in activities if a["type"] == "accommodation"]
            return bool(hotels) and all(row is not None and value in features(row) for row in hotels)
        if kind == "attraction_not":
            return all(a.get("position") != value for a in activities if a["type"] == "attraction")
        if kind == "attraction_type_not":
            visits = [self.row(a["position"], self.attractions) for a in activities if a["type"] == "attraction"]
            return all(row is not None and normalized(row["type"]) != value for row in visits)
        if kind == "budget":
            sector = value["sector"]
            if sector == "transport":
                cost = sum(t["cost"] for a in activities for t in a.get("transports", []))
                return cost <= value["maximum"] + 1e-6
            if sector in ("intercity", "sightseeing"):
                types = {"train", "airplane"} if sector == "intercity" else {"attraction"}
                cost = sum(a["cost"] for a in activities if a["type"] in types)
                return cost <= value["maximum"] + 1e-6
        return super().node_passes(node, activities)


def lodging_choices(seed, req, branch):
    party = req.question["people_number"]
    seed_hotel = next((a["position"] for d in seed["itinerary"] for a in d["activities"]
                       if a["type"] == "accommodation"), None)
    checks = [n for n in branch["nodes"] if n["kind"] in ("hotel_names", "hotel_feature", "beds")]
    rows = req.hotels.drop_duplicates("name", keep=False)
    eligible = []
    for row in rows.to_dict("records"):
        if row["numbed"] <= 0:
            continue
        hotel = dict(type="accommodation", position=row["name"])
        # Apply the same catalogue and room predicates used at verification.
        if not all(req.node_passes(node, [hotel]) for node in checks):
            continue
        eligible.append((row["price"] * ceil(party / row["numbed"]), row["name"]))
    options = [name for _, name in sorted(eligible)[:3]]
    if any(name == seed_hotel for _, name in eligible):
        options.insert(0, seed_hotel)
    return list(dict.fromkeys(options))


def schedules(req, branch):
    visits = []
    meals = []
    for name in req.nodes(branch, "attraction_name"):
        row = exact_row(req.attractions, name)
        if row is None:
            return
        visits.append(RequiredPlace("attraction", row, duration=max(30, ceil(60 * row["recommendmintime"]))))
    for names in req.nodes(branch, "restaurant_any"):
        options = [exact_row(req.restaurants, name) for name in names]
        row = next((row for row in options if row is not None), None)
        if row is None:
            return
        meals.append(RequiredPlace("meal", row, duration=45))
    days = req.question["days"]
    empty = [[] for _ in range(days)]
    # Explore visits and meals lazily under the same deadline as construction.
    for visit in attraction_windows(visits, days) if visits else [empty]:
        for meal in meal_windows(meals, days) if meals else [empty]:
            yield [sorted([*a, *b], key=lambda e: e[1].row["opentime"]) for a, b in zip(visit, meal)]


def local_plan(query, env, validator, deadline):
    # Identical hotel rows can carry distinct catalogue IDs. Collapse those in
    # the local lookup view and still check the itinerary against the raw sandbox.
    city = query["target_city"]
    rows = env.accommodations.data[city]
    tools = copy(env.accommodations)
    tools.data = dict(tools.data)
    tools.data[city] = rows.drop_duplicates(subset=[key for key in rows if key != "id"], keep="first")
    env = copy(env)
    env.accommodations = tools
    req = LocalRequirements(query, env)
    seed = solve(query, env)
    best = {}
    best_result = req.evaluate(seed)
    best_rank = (-1, 0)
    issues = environment_issues(query, seed, validator)
    attempts = 1

    def consider(plan, result, checks=None):
        nonlocal best, best_rank, best_result, issues
        possible = [b for b in result["branches"] if all(c["passed"] is not False for c in b["checks"])]
        if not possible:
            return False
        rank = (result["status"] == "PASS", max(sum(c["passed"] is True for c in b["checks"]) for b in possible))
        if rank > best_rank:
            issues = environment_issues(query, plan, validator) if checks is None else checks
            if not issues and time.monotonic() < deadline:
                best, best_rank, best_result = plan, rank, result
        return bool(best) and best_result["status"] == "PASS"

    if consider(seed, best_result, issues):
        return best, best_result, {}, attempts
    for index, branch in enumerate(req.branches):
        if time.monotonic() >= deadline:
            break
        compiler = PlanCompiler(query, env, validator.schema, complete=False, requirements=req, branch=index, flexible=True)
        if "walk" not in compiler.policy["allowed"]:
            # A metro itinerary includes two walks.
            compiler.policy["allowed"] = [m for m in compiler.policy["allowed"] if m != "metro"]
        hotels = lodging_choices(seed, req, branch)
        template = deepcopy(seed)
        optional_checks = [n for n in branch["nodes"] if n["kind"] in
                           ("free_attractions", "attraction_not", "attraction_type_not")]
        for day in template["itinerary"]:
            day["activities"] = [act for act in day["activities"] if act["type"] != "attraction" or
                                 all(req.node_passes(node, [act]) for node in optional_checks)]
        variants = [template]
        if req.nodes(branch, "budget"):
            try:
                builder = CandidateBuilder(query, template, env, req, index, "economy")
                alternate = deepcopy(template)
                alternate["itinerary"][0]["activities"][0] = builder.service(True)
                alternate["itinerary"][-1]["activities"][-1] = builder.service(False)
                variants.append(alternate)
            except (KeyError, TypeError, ValueError):
                pass
        for daily in schedules(req, branch):
            for variant, hotel, optional in product(variants, hotels, (True, False)):
                if time.monotonic() >= deadline:
                    return best, best_result, {} if best else issues, attempts
                attempts += 1
                try:
                    plan = required_draft(variant, daily, hotel, compiler, optional_visits=optional)
                except (KeyError, TypeError, ValueError):
                    continue
                if consider(plan, req.evaluate(plan)):
                    return best, best_result, {}, attempts
    return best, best_result, {} if best else issues, attempts
