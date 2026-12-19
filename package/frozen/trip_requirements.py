"""Evidence-bearing rules parsed from the visible English request, without labels."""
import re
from math import isfinite
from geopy.distance import geodesic


def normalized(text):
    return re.sub(r"[^a-z0-9]+", " ", str(text).casefold()).strip()


class TripRequirements:
    def __init__(self, question, env):
        self.question = question
        self.env = env
        self.city = question["target_city"]
        self.hotels = env.accommodations.data[self.city]
        self.restaurants = env.restaurants.data[self.city]
        self.attractions = env.attractions.data[self.city]
        text = question["nature_language"]
        marker = re.search(r"\b(?:requirements?|following requirements)\s*:", text, re.I)
        if marker:
            body = text[marker.end():]
        else:
            marker = re.search(r"(?:requirements? that|requirements?\s+|plan must meet|we need to|must meet)", text, re.I)
            body = text[marker.start():] if marker else text
            if not marker and re.search(r"travel|visiting|trip", text, re.I) and not re.search(
                    r"\b(?:want|need|require|must|only|budget|within|not|avoid|prefer|wish|hope)\b",text,re.I):
                body = ""
        parts = re.split(r"(?<![\d.])\b[1-9]\.\s+", body)
        is_or = bool(re.search(r"\b(?:either|any one|at least one|one of the following)\b", text, re.I))
        clauses = parts[1:] if len(parts) > 1 and is_or else [body]
        self.branches = [self.parse(part.strip()) for part in clauses]

    def parse(self, text):
        nodes, spans = [], []

        def add(kind, value, match):
            nodes.append(dict(kind=kind, value=value, evidence=match.group(0)))
            spans.append(match.span())

        budget_patterns = (
            r"\b(total(?: travel| trip)?|dining|meals?|accommodation)\s+budget(?:\s+(?:is|of))?\s*(\d+(?:\.\d+)?)",
            r"\b(?:total\s+)?budget\s+for\s+(meals?|dining|accommodation|(?:the )?trip)\s+(?:is|of)\s*(\d+(?:\.\d+)?)",
        )
        for pattern in budget_patterns:
            for match in re.finditer(pattern, text, re.I):
                sector = match[1].lower()
                sector = "dining" if sector in ("dining", "meal", "meals") else (
                    "accommodation" if sector == "accommodation" else "total")
                add("budget", dict(sector=sector, maximum=float(match[2])), match)
        for match in re.finditer(r"\b(single|twin)[ -]bed\s+rooms?\b", text, re.I):
            add("beds", 1 if match[1].lower() == "single" else 2, match)
        for match in re.finditer(r"\b(?:accommodation|hotels?)\s+within\s+(\d+(?:\.\d+)?)\s*km\s+of\s+([^.;]+)", text, re.I):
            add("hotel_radius", dict(km=float(match[1]), center=match[2].strip()), match)
        for match in re.finditer(r"\bonly\s+visit\s+free\s+attractions?\b", text, re.I):
            add("free_attractions", True, match)
        for match in re.finditer(r"\bif\s+the\s+distance between any two locations exceeds\s+(\d+(?:\.\d+)?)\s*km,?\s+we\s+will\s+(?:take|use)\s+a\s+taxi", text, re.I):
            add("taxi_above", float(match[1]), match)
        for match in re.finditer(r"\bleave\s+(.+?)\s+no\s+(earlier|later)\s+than\s+(\d{2}:\d{2})", text, re.I):
            add("leave_"+("min" if match[2].lower() == "earlier" else "max"),
                dict(name=match[1].strip(), time=match[3]), match)
        for match in re.finditer(r"\b(?:do not|don't|must not|never|avoid|without|no)\s+(?:want to\s+)?(?:use\s+)?taxis?\b", text, re.I):
            add("mode_not", "taxi", match)
        for pattern, kind in (
            (r"\b(?:travel|go)(?: to (?:the )?destination)?\s+by\s+(train|airplane|plane|flight)", "outbound_mode"),
            (r"\breturn\s+by\s+(train|airplane|plane|flight)", "return_mode"),
        ):
            for match in re.finditer(pattern, text, re.I):
                add(kind, "train" if match[1].lower() == "train" else "airplane", match)

        # Consume restaurant clauses as units so lists of cuisines keep their scope.
        pattern = r"\b(?P<negative>do not|don't|must not|avoid)?\s*(?:want to\s+)?try\s+(?:(?:one of|the|these|following)\s+)*(?:types of restaurants|restaurant types|restaurants?|types)\s*:?\s*(?P<target>[^.;]+)"
        for match in re.finditer(pattern, text, re.I):
            target = match["target"].strip()
            negative = bool(match["negative"])
            if re.search(r"\b(?:not|except|without|avoid)\b",target,re.I):
                add("unresolved_restaurant",target,match)
                continue
            names = self.names_in(target, self.restaurants)
            cuisines = [value for value in self.restaurants["cuisine"].unique()
                        if re.search(r"\b"+re.escape(value)+r"\b", target, re.I)]
            if re.search(r"\bcafe\b", target, re.I):
                cuisines.append("coffee shop")
            if names:
                add("restaurant_not" if negative else "restaurant_any", names, match)
            elif cuisines:
                add("cuisine_not" if negative else "cuisine_any", sorted(set(cuisines)), match)
            else:
                add("unresolved_restaurant", target, match)

        # Explicit stay requests can include names absent from the sandbox.
        for match in re.finditer(r"\bstay\s+(?:at|in)\s+(?:(?:the|following)\s+)*(?:hotel\s*:?\s*)?([^.;]+)", text, re.I):
            target = match[1].strip()
            if re.search(r"(?:do not|don't|avoid|never)[^.;]{0,30}$",text[:match.start()],re.I):
                add("unresolved_hotel_negation",target,match)
                continue
            if re.search(r"\b(single|twin)[ -]bed\s+rooms?\b", target, re.I):
                spans.append(match.span())
                continue
            names = self.names_in(target, self.hotels)
            add("hotel_names", names or [target], match)

        if re.search(r"\bvisit\b", text, re.I):
            negated = re.search(r"\b(?:do not|don't|avoid|never)[^.;]{0,30}\bvisit\b[^.;]*",text,re.I)
            if negated:
                add("unresolved_visit_negation",negated.group(0),negated)
            remaining = text
            for start, end in spans:
                remaining = remaining[:start]+" "*(end-start)+remaining[end:]
            names = self.names_in(remaining, self.attractions)
            for name in names:
                match = re.search(re.escape(name), remaining, re.I)
                add("attraction_name", name, match)
            remaining = text
            for start, end in spans:
                remaining = remaining[:start]+" "*(end-start)+remaining[end:]
            for value in self.attractions["type"].unique():
                match = re.search(r"\b"+re.escape(value)+r"\b", remaining, re.I)
                if match:
                    add("attraction_type", value, match)
        residue = list(text)
        for start, end in spans:
            residue[start:end] = " "*(end-start)
        words = set(re.findall(r"[a-z]+", "".join(residue).lower()))
        filler = set(("we i our want wants wish hope prefer need must to would like try visit stay at in a an the "
            "following one these of and or with for is are be have only do not use as mode transportation within "
            "city intra travel from return depart destination requirements requirement satisfy meet least any "
            "either please also that plan following types restaurants hotel room rooms").split())
        filler.difference_update({"only","not"})
        unsupported = sorted(words-filler)
        if text.strip() and not nodes:
            unsupported.append("unparsed requirement text")
        if any(n["kind"].startswith("unresolved") for n in nodes):
            unsupported.append("unresolved explicit entity or category")
        return dict(text=text, nodes=nodes, unsupported=unsupported)

    @staticmethod
    def names_in(text, frame):
        result = []
        for name in sorted(frame["name"].unique(), key=len, reverse=True):
            if name.casefold() in text.casefold() and not any(name.casefold() in found.casefold() for found in result):
                result.append(name)
        return result

    @staticmethod
    def nodes(branch, kind):
        return [n["value"] for n in branch["nodes"] if n["kind"] == kind]

    def row(self, name, frame):
        if not isinstance(name,str):
            return None
        rows = frame[frame["name"] == name]
        return rows.iloc[0] if len(rows) == 1 else None

    def node_passes(self, node, activities):
        kind, value = node["kind"], node["value"]
        hotels = [a for a in activities if a.get("type") == "accommodation"]
        visits = [a for a in activities if a.get("type") == "attraction"]
        meals = [a for a in activities if a.get("type") in ("breakfast","lunch","dinner")]
        if kind == "budget":
            chosen = activities if value["sector"] == "total" else (hotels if value["sector"] == "accommodation" else meals)
            try:
                total = sum(a["cost"] for a in chosen)
                if value["sector"] == "total":
                    total += sum(t["cost"] for a in activities for t in a.get("transports",[]))
                return isfinite(total) and total <= value["maximum"]+1e-6
            except (KeyError, TypeError):
                return None
        if kind == "hotel_names":
            return bool(hotels) and all(a.get("position") in value for a in hotels)
        if kind in ("beds","hotel_radius"):
            rows = [self.row(a.get("position"),self.hotels) for a in hotels]
            if not rows or any(row is None for row in rows):
                return None
            if kind == "beds":
                return all(row["numbed"] == value for row in rows)
            center = self.env.poi.search(self.city,value["center"])
            if not isinstance(center,tuple):
                return None
            return all(geodesic((row["lat"],row["lon"]),center).km <= value["km"]+1e-6 for row in rows)
        if kind == "attraction_name":
            return value in {a.get("position") for a in visits}
        if kind in ("attraction_type","free_attractions"):
            rows = [self.row(a.get("position"),self.attractions) for a in visits]
            if any(row is None for row in rows):
                return None
            if kind == "free_attractions":
                return bool(rows) and all(row["price"] == 0 for row in rows)
            return any(normalized(row["type"]) == normalized(value) for row in rows)
        if kind in ("restaurant_any","restaurant_not"):
            chosen = {a.get("position") for a in meals}
            return bool(chosen.intersection(value)) if kind == "restaurant_any" else not chosen.intersection(value)
        if kind in ("cuisine_any","cuisine_not"):
            cuisines = set()
            for activity in meals:
                row = self.row(activity.get("position"),self.restaurants)
                if row is None:
                    if activity.get("type") == "breakfast" and self.row(activity.get("position"),self.hotels) is not None:
                        continue
                    return None
                cuisines.add(normalized(row["cuisine"]))
            targets = {normalized(v) for v in value}
            return bool(cuisines & targets) if kind == "cuisine_any" else not cuisines & targets
        if kind == "mode_not":
            return all(t.get("mode") != value for a in activities for t in a.get("transports",[]))
        if kind == "taxi_above":
            previous = None
            for activity in activities:
                place = activity.get("position",activity.get("start"))
                if previous and place and previous != place:
                    a,b = self.env.poi.search(self.city,previous),self.env.poi.search(self.city,place)
                    if not isinstance(a,tuple) or not isinstance(b,tuple):
                        return None
                    if geodesic(a,b).km > value and [t.get("mode") for t in activity.get("transports",[])] != ["taxi"]:
                        return False
                previous=activity.get("position",activity.get("end"))
            return bool(activities)
        if kind in ("outbound_mode","return_mode"):
            return bool(activities) and activities[0 if kind=="outbound_mode" else -1].get("type") == value
        if kind in ("leave_min","leave_max"):
            selected = [a for a in activities if a.get("position") == value["name"]]
            if not selected:
                return False
            return all(a.get("end_time","") >= value["time"] if kind=="leave_min"
                       else a.get("end_time","") <= value["time"] for a in selected)
        return None

    def evaluate(self, plan):
        activities = []
        days = plan.get("itinerary") if isinstance(plan,dict) else None
        for day in days if isinstance(days,list) else []:
            entries = day.get("activities") if isinstance(day,dict) else None
            if isinstance(entries,list):
                activities.extend(a for a in entries if isinstance(a,dict))
        results = []
        for branch in self.branches:
            checks = [dict(**node, passed=self.node_passes(node,activities)) for node in branch["nodes"]]
            state = "UNRESOLVED" if branch["unsupported"] or any(c["passed"] is None for c in checks) else (
                "PASS" if all(c["passed"] for c in checks) else "FAIL")
            results.append(dict(status=state, checks=checks, unsupported=branch["unsupported"]))
        status = "PASS" if any(b["status"]=="PASS" for b in results) else (
            "UNRESOLVED" if any(b["status"]=="UNRESOLVED" for b in results) else "FAIL")
        return dict(status=status, branches=results)

    def policy(self, branch_index=None):
        branches = self.branches if branch_index is None else [self.branches[branch_index]]
        forbidden = set.intersection(*[
            set(self.nodes(branch,"mode_not")) for branch in branches])
        return dict(allowed=[m for m in ("walk","metro","taxi") if m not in forbidden],
                    evidence=[n["evidence"] for b in branches for n in b["nodes"] if n["kind"]=="mode_not"],
                    branch=branch_index, scope="Parsed visible request branches")
