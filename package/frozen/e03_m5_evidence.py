"""Public, span-grounded witnesses for E03 when no frozen R2 branch can drive search."""
from copy import copy
import re

from e03_m2_fallback import catalog_names, features
from e03_m3_ir import BRANCH_NUMBER, OR_CUE, ConstraintIR, SERVICE, branch_sections, trip_intro
from e03_m3_v2_ir import Requirements
from offline import mins
from trip_requirements import normalized


REQUEST = re.compile(r";\s*|(?:,\s*(?:and\s+)?|\s+and\s+)(?=request\s+(?:a|an|the)\b)", re.I)
PREFIX = re.compile(r"^(?:also\s+)?(?:(?:we|i)\s+)?(?:(?:also\s+)?(?:want|wish|hope|prefer|need|would like)\s+to\s+)?", re.I)
MODE = r"(train|airplane|plane|flight)"


def intro_end(q):
    intro = trip_intro(q)
    if intro:
        return intro.end()
    text = q["nature_language"]
    if re.match(r"There are \d+ of us\b", text, re.I):
        masked = " " * len("There are ") + text[len("There are "):]
    elif q["people_number"] == 1 and re.match(r"I am traveling alone\b", text, re.I):
        masked = "One person traveling" + text[len("I am traveling alone"):]
    else:
        return None
    match = trip_intro(dict(q, nature_language=masked))
    return match.end() if match else None


def category(label, frame):
    values = {normalized(s): s for s in frame["type"].unique()}
    key = normalized(label)
    return values.get(key) or (values.get(key[:-1]) if key.endswith("s") else None)


def window_truth(activities, value):
    kinds = ("breakfast", "lunch", "dinner") if value["place_type"] == "restaurant" else ("attraction",)
    visits = [a for a in activities if a["type"] in kinds and a.get("position") == value["name"]]
    if any((a["start_time"], a["end_time"]) == (value["start"], value["end"]) for a in visits):
        return True
    if any(a["start_time"] < value["end"] and a["end_time"] > value["start"] for a in visits):
        return None
    return False


class Evidence(Requirements):
    def __init__(self, original):
        self.__dict__.update(original.__dict__)
        text = self.question["nature_language"]
        end = intro_end(self.question)
        start = end or 0
        lead = re.match(r"[\s,.;-]*(?:(?:with\s+(?:the\s+)?(?:following\s+)?)?requirements?\s*:\s*|requires?\s*:\s*|with\s+)?", text[start:], re.I)
        start += lead.end()
        body = text[start:]
        # Only normalize grammatical words in the heading, keeping all original offsets.
        first = BRANCH_NUMBER.search(body)
        header = body[:first.start()] if first else ""
        masked = re.sub(r"\brequire\b", "need   ", header, flags=re.I) + body[len(header):]
        sections = branch_sections(masked)
        common = () if end is not None else original.ir.common
        if sections is None and first and OR_CUE.search(header):
            groups = ((dict(kind="unparsed", value=None, evidence=body, span=[start,len(text)]),),)
        else:
            ranges, shared = sections or ([(0, len(body))], [])
            groups = tuple(self.read_group(body[a:b], start+a) for a,b in ranges)
            common += tuple(atom for a,b in shared for atom in self.read_group(body[a:b], start+a))
        self.ir = ConstraintIR(groups, sections is not None, common)
        self.branches = []
        for group in groups:
            atoms = (*common, *group)
            self.branches.append(dict(nodes=[a for a in atoms if a["kind"] != "unparsed"],
                                      unsupported=[a["evidence"] for a in atoms if a["kind"] == "unparsed"]))
        self.repairs = [i for i,b in enumerate(self.branches) if b["nodes"]]

    def read_group(self, body, offset):
        atoms = []
        begin = 0
        for cut in REQUEST.finditer(body):
            atoms.extend(super().read_group(body[begin:cut.start()], offset+begin))
            begin = cut.end()
        atoms.extend(super().read_group(body[begin:], offset+begin))
        return tuple(atoms)

    def read_atom(self, source):
        text = PREFIX.sub("", source, count=1)
        if m := re.fullmatch(r"(?:request|prefer)\s+(?:a|an)\s+(single(?:[ -]bed)?|twin(?:[ -]bed)?)\s+room", text, re.I):
            return [("beds", 1 if m[1].lower().startswith("single") else 2)]
        if m := re.fullmatch(rf"take (?:a|an) {MODE} back", text, re.I):
            return [("return_mode", SERVICE[m[1].lower()])]
        if m := re.fullmatch(r"(?:stay (?:at|in) the hotel)\s+(.+)", text, re.I):
            matches = catalog_names(m[1], self.hotels)
            return [("hotel_names", matches)] if matches else []
        if m := re.fullmatch(r"(?:do not|don't) (?:want to |wish to )?stay (?:in|at) (?:the following |these )?hotels?\s*:\s*(.+)", text, re.I):
            matches = catalog_names(m[1], self.hotels)
            return [("hotel_not", matches)] if matches else []
        if m := re.fullmatch(r"(?:stay (?:in one of the hotel types\s*:|at hotels? with)|accommodation at a hotel of type)\s*(.+)", text, re.I):
            value = normalized(m[1])
            types = {normalized(s) for line in self.hotels.featurehoteltype.dropna().unique() for s in re.split(r"[,;|/]",str(line))}
            return [("hotel_feature", value)] if value in types else []
        if m := re.fullmatch(r"if (?:the )?distance between (?:two|any two) locations exceeds ([\d.]+)\s*(?:km|kilometers?),\s*(?:(?:we will|then) )?(?:use|take) a taxi(?: for that transfer)?", text, re.I):
            return [("taxi_above", float(m[1]))]
        if m := re.fullmatch(r"visit (.+) between (\d{2}:\d{2}) and (\d{2}:\d{2})", text, re.I):
            if m[2] < m[3]:
                for kind, frame in (("attraction",self.attractions), ("restaurant",self.restaurants)):
                    if self.row(m[1], frame) is not None:
                        return [("visit_window", dict(name=m[1], place_type=kind, start=m[2], end=m[3]))]
            return []
        if m := re.fullmatch(r"(?:do not|don't) (?:wish to |want to )?visit (.+)", text, re.I):
            parts = [x.strip() for x in re.split(r",\s*(?:(?:or|and)\s+)?|\s+(?:or|and)\s+",m[1],flags=re.I)]
            values = [category(x, self.attractions) for x in parts]
            if values and all(values):
                return [("attraction_type_not", normalized(v)) for v in values]
        if m := re.fullmatch(r"visit (.+)", text, re.I):
            cat = category(m[1], self.attractions)
            if cat:
                return [("attraction_type", cat)]
        if m := re.fullmatch(r"try (?:one of the restaurant types\s*:\s*|restaurants of the following type\s*:\s*)?(.+?)(?: restaurants?)?", text, re.I):
            values = self.cuisine_list(m[1])
            if values:
                return [("cuisine_any", values)]
        text = re.sub(r"\binter[- ]city transport(?= budget)", "intercity transportation", text, flags=re.I)
        return super().read_atom(text)

    def node_passes(self, node, activities):
        k, v = node["kind"], node["value"]
        if k == "hotel_not":
            names = [a["position"] for a in activities if a["type"] == "accommodation"]
            return bool(names) and all(n not in v for n in names)
        if k == "visit_window":
            return window_truth(activities, v)
        return super().node_passes(node, activities)

    def proposal_view(self):
        view = copy(self)
        view.branches = []
        for branch in self.branches:
            nodes = list(branch["nodes"])
            for node in branch["nodes"]:
                if node["kind"] == "visit_window":
                    v = node["value"]
                    for k, rule in (("arrive_by",dict(time=v["start"])), ("leave_min",dict(time=v["end"])),
                                    ("duration_min",dict(minutes=mins(v["end"])-mins(v["start"])))):
                        nodes.append(dict(node,kind=k,value=dict(name=v["name"],place_type=v["place_type"],**rule)))
            view.branches.append(dict(branch,nodes=nodes))
        return view
