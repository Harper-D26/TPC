"""Text-grounded groups and fee accounting for the first E03 M3 round."""
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import re

from e03_m2_fallback import LocalRequirements, catalog_names
from trip_requirements import normalized


MEALS = ("breakfast", "lunch", "dinner")
SERVICE = {"plane": "airplane", "airplane": "airplane", "flight": "airplane", "train": "train"}
NUMBERS = "zero one two three four five six seven eight nine ten".split()
SECTORS = {
    "total": "total", "total travel": "total", "total trip": "total", "total for travel": "total",
    "trip": "total", "travel": "total", "the trip": "total", "the travel": "total",
    "dining": "dining", "meal": "dining", "meals": "dining", "food": "dining",
    "sightseeing": "sightseeing", "attractions": "sightseeing", "attraction": "sightseeing",
    "accommodation": "accommodation", "lodging": "accommodation",
    "intercity transportation": "intercity", "inter city transportation": "intercity",
    "cross city transportation": "intercity", "intercity travel": "intercity",
    "local transportation": "transport", "local transport": "transport",
    "city transportation": "transport", "intra city travel": "transport",
    "intra city transportation": "transport", "within city travel": "transport",
    "transportation within the city": "transport", "travel within the city": "transport",
    "getting around the city": "transport",
}
AMOUNT = r"(?:[¥￥]\s*|(?:CNY|RMB)\s+)?(?P<amount>\d{1,3}(?:,\d{3})+(?:\.\d{1,2})?|\d+(?:\.\d{1,2})?)(?:\s*(?:yuan|CNY|RMB))?"
BUDGET_FORMS = (
    rf"(?:the |a |an |our )?(?P<scope>.+?) budget(?:\s+is|\s+of|\s*:)\s*{AMOUNT}",
    rf"(?:the |a |an |our )?(?P<total>total )?budget for (?P<scope>.+?)(?:\s+is|\s*:)\s*{AMOUNT}",
    rf"(?:the |a |an )?budget of {AMOUNT} for (?P<scope>.+)",
)
OR_CUE = re.compile(r"\b(?:either|at least one|any one|any of|one of the following)\b", re.I)
OR_HEADER_WORDS = set(
    "we they i the our trip itinerary plan conditions condition requirements requirement following"
    " please meet fulfill satisfy any either one at least of all is are to that must need prefer"
    " should be met satisfied meeting it and wants wants needs or for with".split()
)
BRANCH_NUMBER = re.compile(r"(?<!\S)(?:\((\d+)\)|(\d+)\.(?=\s))\s*")
SHARED_TAIL = re.compile(
    r"(?:[.;]\s+|\n+)(?:in either case|regardless of which option|for both options|for all alternatives)[,:]\s*", re.I,
)
NEW_CLAUSE = (
    r"(?:also[,\s]+)?(?:(?:we|i|our)\s+|(?:the|a|an)\s+)?"
    r"(?:do\s+not\b|must\b|need\b|want\b|hope\b|wish\b|prefer\b|only\b|take\b|stay\b|visit\b|"
    r"depart\b|arrive\b|if\b|(?:[\w-]+\s+){0,4}budget\b)"
)
BREAK = re.compile(
    rf"(?:[.;]\s+|;\s*|\n+|,\s*(?:and\s+)?|\s+and\s+)(?=\s*(?:-\s*)?{NEW_CLAUSE})", re.I,
)


def cents(value):
    amount = Decimal(str(value).replace(",", ""))
    if not amount.is_finite() or amount < 0:
        raise ValueError("invalid settled cost")
    return int(amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) * 100)


def fee_ledger(activities):
    """Settled trip costs in cents, using each transfer leg exactly once."""
    sums = dict.fromkeys(("total", "transport", "intercity", "sightseeing", "dining", "accommodation"), 0)
    for activity in activities:
        value = cents(activity["cost"])
        kind = activity["type"]
        scope = ("intercity" if kind in ("train", "airplane") else "dining" if kind in MEALS
                 else "accommodation" if kind == "accommodation" else "sightseeing" if kind == "attraction" else None)
        if scope:
            sums[scope] += value
        transfer = sum(cents(leg["cost"]) for leg in activity.get("transports", []))
        sums["transport"] += transfer
        sums["total"] += value + transfer
    return sums


def trip_intro(query):
    """Remove only a prefix that agrees with all four trip metadata fields."""
    n = query["people_number"]
    aliases = [str(n), *([NUMBERS[n]] if 0 < n < len(NUMBERS) else [])]
    amount = "(?:" + "|".join(aliases) + ")"
    people = rf"(?:(?:a |our )?group of {amount}(?: people)?|{amount}(?: people| person| of us))"
    origin, goal = (re.escape(query[k]) for k in ("start_city", "target_city"))
    days = rf"for (?:a )?{query['days']}[ -]days?(?: trip)?\b"
    tail = rf"(?:,?\s+(?:travel(?:l)?ing\s+to|to\s+travel\s+to|to)\s+{goal}\s+{days}|\s+{days}\s+to {goal}\b)"
    return re.match(rf"\s*(?:we are\s+)?{people},?\s+(?:(?:is|are)\s+)?(?:departing|travel(?:l)?ing|travel)\s+from {origin}{tail}",
                    query["nature_language"], re.I)


def tidy(text):
    return text.strip(" \t\r\n,:;.-")


def branch_sections(body):
    """Recognize numbered alternatives while retaining text outside their common heading."""
    first = next((m for m in BRANCH_NUMBER.finditer(body)
                  if int(m[1] or m[2]) == 1 and OR_CUE.search(body[:m.start()])), None)
    if first is None:
        return None
    tail = SHARED_TAIL.search(body, first.end())
    numbers = list(BRANCH_NUMBER.finditer(body, first.start(), tail.start() if tail else len(body)))
    header = body[:first.start()].rstrip()
    if len(numbers) < 2:
        return None
    if [int(m[1] or m[2]) for m in numbers] != list(range(1, len(numbers) + 1)):
        return None
    header_start = max((m.end() for m in re.finditer(r"[.;]\s+|\n+", header)), default=0)
    scope_words = set(re.findall(r"[a-z]+", header[header_start:].casefold()))
    if scope_words - OR_HEADER_WORDS or not OR_CUE.search(header[header_start:]):
        return None
    shared = [(0, header_start)] if header_start else []
    if tail:
        shared.append((tail.end(), len(body)))
    groups = [(m.end(), numbers[i + 1].start() if i + 1 < len(numbers) else tail.start() if tail else len(body))
              for i, m in enumerate(numbers)]
    return groups, shared


def group_verdict(bits, alternative=False):
    if alternative:
        return True if any(b is True for b in bits) else None if None in bits else False
    return False if any(b is False for b in bits) else None if None in bits else True


@dataclass(frozen=True)
class ConstraintIR:
    # Each alternative is an AND group. An unparsed atom remains in that group.
    alternatives: tuple[tuple[dict, ...], ...]
    disjunctive: bool
    common: tuple[dict, ...] = ()

    def as_json(self):
        typed = [dict(op="and", children=list(group)) for group in self.alternatives]
        branch_node = dict(op="or", children=typed) if self.disjunctive else typed[0]
        return dict(op="and", children=[*self.common, branch_node])


class Requirements(LocalRequirements):
    def __init__(self, query, env):
        self.question, self.env, self.city = query, env, query["target_city"]
        self.restaurants = env.restaurants.data[self.city]
        self.attractions = env.attractions.data[self.city]
        self.hotels = env.accommodations.data[self.city]
        text = query["nature_language"]
        intro = trip_intro(query)
        start = intro.end() if intro else 0
        leading = re.match(r"[\s,.;-]*(?:(?:with\s+(?:the\s+)?(?:following\s+)?)?requirements?\s*:\s*|with\s+)?",
                           text[start:], flags=re.I)[0]
        start += len(leading)
        body = text[start:]
        sections = branch_sections(body)
        external = () if intro else (dict(kind="unparsed", evidence=text[:start] or text, span=[0, start or len(text)]),)
        if sections is None and BRANCH_NUMBER.search(body) and OR_CUE.search(body):
            self.ir = ConstraintIR(((dict(kind="unparsed", evidence=body, span=[start, len(text)]),),),
                                   False, external)
        else:
            options, shared_ranges = sections or ([(0, len(body))], [])
            groups = tuple(self.read_group(body[a:b], start + a) for a, b in options)
            shared = tuple(atom for a,b in shared_ranges for atom in self.read_group(body[a:b], start + a))
            self.ir = ConstraintIR(groups, sections is not None, external + shared)
        self.branches = [dict(nodes=[a for a in (*self.ir.common, *group) if a["kind"] != "unparsed"],
                              unsupported=[a["evidence"] for a in (*self.ir.common, *group) if a["kind"] == "unparsed"])
                         for group in self.ir.alternatives]
        self.focus = self.ir.disjunctive or any(n["kind"] in ("budget", "free_attractions")
                                               for branch in self.branches for n in branch["nodes"])
        self.repairs = [i for i, branch in enumerate(self.branches)
                        if self.focus and branch["nodes"] and not branch["unsupported"]]

    def read_group(self, body, offset):
        atoms = []
        starts = [0, *(m.end() for m in BREAK.finditer(body))]
        stops = [*(m.start() for m in BREAK.finditer(body)), len(body)]
        for start, stop in zip(starts, stops):
            raw = body[start:stop]
            evidence = tidy(raw)
            evidence = re.sub(r"(?:;\s*)?\bor\s*$", "", evidence, flags=re.I).rstrip(" ;")
            if not evidence:
                continue
            loc = offset + start + raw.find(evidence)
            items = self.read_atom(evidence)
            atoms.extend(dict(kind=k, value=v, evidence=evidence, span=[loc, loc + len(evidence)])
                         for k, v in (items or [("unparsed", None)]))
        return tuple(atoms or [dict(kind="unparsed", value=None, evidence=body, span=[offset, offset + len(body)])])

    def read_atom(self, source):
        text = re.sub(r"^(?:(?:also[,\s]+|and\s+)|(?:we|i)(?:\s+also)?\s+|(?:would like|want|wish|prefer|hope|need|must)\s+(?:to\s+)?)",
                      "", source, flags=re.I)
        text = re.sub(r"^(?:(?:we|i)\s+)?(?:would like|want|wish|prefer|hope|need|must)\s+(?:to\s+)?",
                      "", text, flags=re.I)
        text = re.sub(r"^(?:have|with)\s+(?=(?:a|an|the|our)\s+.*\bbudget\b)", "", text, flags=re.I)
        for pattern in BUDGET_FORMS:
            match = re.fullmatch(pattern, text, re.I)
            if not match:
                continue
            scope = SECTORS.get(normalized(match["scope"]))
            if scope:
                limit = cents(match["amount"])
                return [("budget", dict(sector=scope, cents=limit, maximum=limit/100, basis="party_trip"))]
        if re.fullmatch(r"(?:only(?:\s+(?:want to\s+)?visit)?|visit only)\s+free attractions", text, re.I):
            return [("free_attractions", True)]
        if m := re.fullmatch(r"(?:want |prefer )?(?:the )?accommodation(?:\s+should be|\s+to be|\s+is)?\s+within\s+([\d.]+)\s*km of (.+)", text, re.I):
            center = next((name for name in (m[2], re.sub(r"^the\s+", "", m[2], flags=re.I))
                           if isinstance(self.env.poi.search(self.city, name), tuple)), None)
            if center is not None:
                return [("hotel_radius", dict(km=float(m[1]), center=center))]
        if m := re.fullmatch(r"stay (?:at|in) (?:one of (?:these|the following) hotels?\s*:?\s*|the following hotel\s*:\s*|the )?(.+)", text, re.I):
            if names := catalog_names(m[1], self.hotels):
                return [("hotel_names", names)]
        if m := re.fullmatch(r"stay (?:at|in) a hotel (?:with|that offers) (.+)", text, re.I):
            return [("hotel_feature", normalized(m[1]))]
        if re.fullmatch(r"(?:stay in (?:a )?|(?:a )?)single[- ]bed rooms?", text, re.I):
            return [("beds", 1)]
        if re.fullmatch(r"(?:stay in (?:a )?|(?:a )?)twin[- ]bed rooms?", text, re.I):
            return [("beds", 2)]
        if m := re.fullmatch(r"(?:no|(?:do not|don't) (?:want to |wish to )?(?:use|take))\s+(walk(?:ing)?|taxis?|walk(?:ing)?\s+or\s+taxis?|taxis?\s+or\s+walk(?:ing)?)(?:\s+(?:for|as means of)\s+.+)?", text, re.I):
            modes = ["taxi"] if "taxi" in m[1].lower() else []
            if "walk" in m[1].lower():
                modes.append("walk")
            return [("mode_not", mode) for mode in modes]
        pair = re.fullmatch(r"(?:travel|go) to the destination by (train|plane|airplane|flight)\s+and\s+(?:return|go back) by (train|plane|airplane|flight)", text, re.I)
        if pair is None:
            pair = re.fullmatch(r"take (?:a|an) (train|plane|airplane|flight) to the destination\s+and\s+(?:take (?:a|an) )?(train|plane|airplane|flight) back", text, re.I)
        if pair:
            return [("outbound_mode", SERVICE[pair[1].lower()]), ("return_mode", SERVICE[pair[2].lower()])]
        if m := re.fullmatch(r"take (?:a|an) (train|plane|airplane|flight) to (?:the destination|.+)", text, re.I):
            return [("outbound_mode", SERVICE[m[1].lower()])]
        if m := re.fullmatch(r"return by (train|plane|airplane|flight)", text, re.I):
            return [("return_mode", SERVICE[m[1].lower()])]
        if m := re.fullmatch(r"do not (?:want to )?take (?:a|an) (train|plane|airplane|flight) (to the destination|back)", text, re.I):
            return [("direction_not", dict(which="outbound" if m[2].lower().startswith("to") else "return",
                                           mode=SERVICE[m[1].lower()]))]
        if m := re.fullmatch(r"a stay of at least (\d+) minutes? at (.+)", text, re.I):
            return self.visit_at(m[2], "duration_min", int(m[1]))
        if m := re.fullmatch(r"stay at (.+) for at least (\d+) minutes?", text, re.I):
            return self.visit_at(m[1], "duration_min", int(m[2]))
        if m := re.fullmatch(r"(arrive at|leave) (.+) no (later|earlier) than (\d{2}:\d{2})", text, re.I):
            kind = {("arrive at", "later"): "arrive_by", ("leave", "earlier"): "leave_min",
                    ("leave", "later"): "leave_max"}.get((m[1].lower(), m[3].lower()))
            if kind:
                return self.visit_at(m[2], kind, m[4])
        if m := re.fullmatch(r"depart no earlier than (\d{2}:\d{2}) from (.+)", text, re.I):
            return self.visit_at(m[2], "leave_min", m[1])
        types = {normalized(v): v for v in self.restaurants["cuisine"]}
        if m := re.fullmatch(r"try (?:a|an) (.+?) (?:restaurant|cuisine restaurant)|try (?:a|an) restaurant serving (.+?) cuisine|try one of the following restaurant types\s*:\s*(.+)", text, re.I):
            wanted = normalized(next(v for v in m.groups() if v is not None))
            if wanted not in types and f"{wanted} cuisine" in types:
                wanted += " cuisine"
            if wanted in types:
                return [("cuisine_any", [types[wanted]])]
        if m := re.fullmatch(r"visit (?:a|an|the) ([^,]+)", text, re.I):
            classes = {normalized(v): v for v in self.attractions["type"]}
            if normalized(m[1]) in classes:
                return [("attraction_type", classes[normalized(m[1])])]
        if m := re.fullmatch(r"try one of (?:these|the following) restaurants\s*:\s*(.+)", text, re.I):
            if names := catalog_names(m[1], self.restaurants):
                return [("restaurant_any", names)]
        if m := re.fullmatch(r"do not (?:want to |wish to )?try (?:the following |the )?restaurants?\s*:?\s*(.+)", text, re.I):
            if names := catalog_names(m[1].replace(";", ","), self.restaurants):
                return [("restaurant_not", names)]
        if re.search(r"\bor\b", text, re.I) and not text.casefold().startswith("do not "):
            return []
        if m := re.fullmatch(r"try (?:the following |these )restaurants\s*:\s*(.+)", text, re.I):
            if names := catalog_names(m[1].replace(";", ","), self.restaurants):
                return [("restaurant_any", [name]) for name in names]
        if m := re.fullmatch(r"visit the (.+)", text, re.I):
            if names := catalog_names(m[1], self.attractions):
                return [("attraction_name", name) for name in names]
        # The existing exact-name rules cover the remaining simple conjunctions.
        result = super().parse_clause(text)
        if result and any(kind == "budget" for kind, _ in result):
            # Only the typed forms above establish an amount and a scope.
            return []
        return result

    def visit_at(self, name, kind, limit):
        for place_type, table in (("restaurant", self.restaurants), ("attraction", self.attractions)):
            if self.row(name, table) is not None:
                return [(kind, dict(name=name, place_type=place_type, **{("minutes" if isinstance(limit, int) else "time"):limit}))]
        return []

    def row(self, name, frame):
        rows = frame[frame["name"] == name]
        if len(rows) > 1:
            rows = rows.drop_duplicates(subset=[key for key in rows if key != "id"])
        return rows.iloc[0] if len(rows) == 1 else None

    def node_passes(self, node, activities):
        kind, v = node["kind"], node["value"]
        if kind == "budget":
            try:
                return fee_ledger(activities)[v["sector"]] <= v["cents"]
            except (TypeError, ValueError, KeyError, InvalidOperation):
                return None
        if kind == "mode_not" and v == "walk":
            return not any(a.get("transports") and all(t["mode"] == "walk" for t in a["transports"]) for a in activities)
        if kind == "direction_not":
            services = [a for a in activities if a["type"] in ("train", "airplane")]
            return len(services) == 2 and services[0 if v["which"] == "outbound" else -1]["type"] != v["mode"]
        if kind in ("duration_min", "arrive_by", "leave_min", "leave_max"):
            candidates = [a for a in activities if a.get("position") == v["name"]
                          and (a["type"] in MEALS if v["place_type"] == "restaurant" else a["type"] == "attraction")]
            if kind == "duration_min":
                from offline import mins
                return any(mins(a["end_time"])-mins(a["start_time"]) >= v["minutes"] for a in candidates)
            if kind == "arrive_by":
                return any(a["start_time"] <= v["time"] for a in candidates)
            return any((a["end_time"] >= v["time"] if kind == "leave_min" else a["end_time"] <= v["time"]) for a in candidates)
        return super().node_passes(node, activities)

    def evaluate(self, plan):
        if not plan:
            return dict(status="UNRESOLVED", branches=[], has_focus=self.focus)
        activities = [a for d in plan["itinerary"] for a in d["activities"]]
        money = fee_ledger(activities) if self.focus else {}
        branches = []
        options = []
        def flag(value):
            return "PASS" if value is True else "FAIL" if value is False else "UNRESOLVED"
        def check_group(group):
            checks = []
            for atom in group:
                kind = atom["kind"]
                actual = money[atom["value"]["sector"]] if kind == "budget" else None
                result = None if kind == "unparsed" else actual <= atom["value"]["cents"] if kind == "budget" else self.node_passes(atom, activities)
                checks.append(dict(**atom, passed=None if result is None else bool(result), actual_cents=actual))
            return checks, group_verdict([check["passed"] for check in checks])
        for group in self.ir.alternatives:
            checks, verdict = check_group(group)
            options.append(verdict)
            branches.append(dict(status=flag(verdict), checks=checks))
        common, verdict = check_group(self.ir.common)
        overall = group_verdict([group_verdict(options, True), verdict])
        return dict(status=flag(overall), branches=branches, has_focus=self.focus, ledger_cents=money,
                    outside_groups=common)
