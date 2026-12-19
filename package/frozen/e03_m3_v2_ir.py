"""E03 round two: bind the entire clause and verify the actual booked trip."""
from functools import lru_cache
from math import ceil
import re

from e03_m2_fallback import catalog_names
from e03_m3_ir import BREAK, Requirements as RoundOne, SERVICE, tidy
from trip_requirements import normalized


CONSEQUENT = re.compile(r"if (?:the )?distance between (?:two|any two) locations exceeds ([\d.]+)\s*km,\s*(?:then\s+)?take a taxi", re.I)
ADDITIONAL_BREAK = re.compile(
    r"(?:;\s*|,\s*(?:and\s+)?|\s+and\s+)(?=(?:(?:we|i)\s+)?(?:return\b|would like\b|no walking\b))", re.I)
MODE = r"(train|plane|airplane|flight)"


class Requirements(RoundOne):
    def __init__(self, query, env):
        self.tables = {}
        self.bound_service = lru_cache(maxsize=128)(self._bound_service)
        super().__init__(query, env)
        self.focus = True
        self.repairs = [i for i, b in enumerate(self.branches) if b["nodes"] and not b["unsupported"]]

    def row(self, name, frame):
        key = id(frame)
        if key not in self.tables:
            unique = frame.drop_duplicates(subset=[k for k in frame if k != "id"])
            unique = unique.drop_duplicates("name", keep=False)
            self.tables[key] = (frame, unique.set_index("name", drop=False))
        table = self.tables[key][1]
        return table.loc[name] if isinstance(name, str) and name in table.index else None

    def read_group(self, body, offset):
        conditions = [m.span() for m in CONSEQUENT.finditer(body)]
        cuts = sorted({m.span() for rule in (BREAK, ADDITIONAL_BREAK) for m in rule.finditer(body)
                       if not any(a < m.start() < b for a, b in conditions)})
        slices = []
        begin = 0
        for a, b in cuts:
            if a >= begin:
                slices.append((begin, a))
                begin = b
        slices.append((begin, len(body)))
        atoms = []
        for a, b in slices:
            raw = body[a:b]
            evidence = re.sub(r"(?:;\s*)?\bor\s*$", "", tidy(raw), flags=re.I).rstrip(" ;")
            if not evidence or evidence.lower() == "also":
                continue
            start = offset + a + raw.index(evidence)
            for kind, value in self.read_atom(evidence) or [("unparsed", None)]:
                atoms.append(dict(kind=kind, value=value, evidence=evidence, span=[start, start+len(evidence)]))
        return tuple(atoms or [dict(kind="unparsed", value=None, evidence=body, span=[offset, offset+len(body)])])

    def cuisine_list(self, source):
        types = {normalized(v): v for v in self.restaurants["cuisine"].unique()}
        types["cafe"] = types.get("coffee shop")
        words = re.split(r"\s*,\s*(?:and\s+|or\s+)?|\s+(?:and|or)\s+", source, flags=re.I)
        names = [types.get(normalized(w)) for w in words]
        return names if names and all(names) else []

    def read_atom(self, source):
        text = re.sub(r"^(?:(?:we|i)\s+)?(?:(?:would like|want|prefer|hope|wish|need) to\s+)?",
                      "", source, flags=re.I)
        if m := CONSEQUENT.fullmatch(text):
            return [("taxi_above", float(m[1]))]
        if m := re.fullmatch(rf"(?:travel|go) to the destination by {MODE}", text, re.I):
            return [("outbound_mode", SERVICE[m[1].lower()])]
        if m := re.fullmatch(r"(?:(?:do not|don't|never) (?:want to |wish to )?(?:walk|use walking)|no walking) (?:at all|whatsoever|on any (?:leg|segment))", text, re.I):
            return [("no_walk_legs", True)]
        if m := re.fullmatch(r"(?:do not|don't) (?:want to |wish to )?try (?:the following types? of restaurants?\s*:\s*(.+)|any restaurants? of the (.+?) type)", text, re.I):
            names = self.cuisine_list(m[1] or m[2])
            return [("cuisine_not", names)] if names else []
        if m := re.fullmatch(r"try one of the following (?:cuisine|restaurant) types\s*:\s*(.+)", text, re.I):
            names = self.cuisine_list(m[1])
            return [("cuisine_any", names)] if names else []
        if m := re.fullmatch(r"do not (?:want to |wish to )?visit (.+)", text, re.I):
            target = re.sub(r"^the\s+", "", m[1], flags=re.I)
            if names := catalog_names(target, self.attractions):
                return [("attraction_not", n) for n in names]
            classes = {normalized(v): v for v in self.attractions["type"].unique()}
            if normalized(target) in classes:
                return [("attraction_type_not", normalized(target))]
        if m := re.fullmatch(rf"take (?:a|an) {MODE} to (.+)", text, re.I):
            if normalized(m[2]) in ("the destination", normalized(self.city)):
                return [("outbound_mode", SERVICE[m[1].lower()])]
            # Round one's compound form also binds the return leg.
            multi = super().read_atom(source)
            return multi if any(k=="return_mode" for k, _ in multi) else []
        if m := re.fullmatch(r"visit (.+)", text, re.I):
            names = catalog_names(re.sub(r"^the\s+", "", m[1], flags=re.I), self.attractions)
            if names and not re.search(r"\bor\b", m[1], re.I):
                return [("attraction_name", n) for n in names]
        return super().read_atom(source)

    def _bound_service(self, role, mode, uid, start, end):
        origin, dest = self.question["start_city"], self.city
        if role == "return":
            origin, dest = dest, origin
        if mode not in ("train", "airplane") or not uid:
            return False
        frame = self.env.intercitytransport.select(origin, dest, mode)
        key = "TrainID" if mode=="train" else "FlightID"
        return bool(((frame[key]==uid) & (frame["From"]==start) & (frame["To"]==end)).any())

    def node_passes(self, node, activities):
        kind, value = node["kind"], node["value"]
        if kind == "beds":
            hotels = [a for a in activities if a.get("type")=="accommodation"]
            for a in hotels:
                row = self.row(a.get("position"), self.hotels)
                if row is None:
                    return None
                if (row["numbed"] != value or a.get("room_type") != value or
                        not isinstance(a.get("rooms"), int) or a["rooms"] < ceil(self.question["people_number"]/value)):
                    return False
            return len(hotels) == self.question["days"]-1 and bool(hotels)
        if kind in ("outbound_mode", "return_mode", "direction_not"):
            role = value["which"] if kind=="direction_not" else kind.split("_")[0]
            if not activities:
                return False
            act = activities[0 if role=="outbound" else -1]
            mode = act.get("type")
            wanted = value["mode"] if kind=="direction_not" else value
            match = mode != wanted if kind=="direction_not" else mode == wanted
            return match and self.bound_service(role, mode, act.get("TrainID" if mode=="train" else "FlightID"),
                                                act.get("start"), act.get("end"))
        if kind == "no_walk_legs":
            return all(t["mode"]!="walk" or t.get("distance", 0)==0 for a in activities for t in a.get("transports", []))
        return super().node_passes(node, activities)
