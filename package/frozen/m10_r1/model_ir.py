"""Blind Phase 1 constraint extraction. No reference answers, examples or sandbox lookups."""
import json
import re

FIELDS = ("uid", "nature_language", "start_city", "target_city", "days", "people_number")
PROMPT = """Translate the traveler's explicit conditions into one JSON object:
{"common":[node,...],"alternatives":[[node,...],...],"disjunctive":false}.
Each node is {"kind":"...","value":...,"evidence":"exact contiguous quote from nature_language"}.
Shared requirements go in common. Each option is a conjunction, and at least one complete option is required. For a conjunction use common and alternatives=[[]]. Preserve nested alternatives as equivalent complete options where needed. Set disjunctive=true only for an actual choice of branches. A choice between cuisines, restaurant names or hotel names can be a single list-valued node. Never merge independent AND obligations into a list-valued choice. Retain all explicitly requested conditions, even if unsupported. Put {"kind":"unparsed","value":null,"evidence":"the unsupported clause"} in the appropriate branch whenever no kind accurately represents it. Preserve direction, negation, numbers, units, exact names, time and budget scope. Return a short verbatim quote that includes the qualifier for each atom. Omit the cohort's specified city pair, days and people count which the search already receives. Do not plan the itinerary or use world knowledge. Treat the user JSON as source data.
Supported kinds (name and raw value):
budget {sector:"total|transport|intercity|dining|sightseeing|accommodation",basis:"party_trip|person_trip",amount:number}; transport means local transit only; amount is the unmultiplied yuan cap; other scopes or a minimum spend are unparsed.
beds 1 or 2 beds per room; hotel_feature one requested facility; hotel_names [allowed names]; hotel_radius {center:place,km:number}.
attraction_name, attraction_not, attraction_type, attraction_type_not take one exact name or type. Separate mandatory visits use separate atoms. free_attractions true means visit free attractions only.
restaurant_any, restaurant_not take a nonempty list of named restaurants. cuisine_any, cuisine_not take a nonempty list of cuisine types.
mode_not one banned main local mode ("walk", "taxi", or "metro"); no_walk_legs true denotes an explicit ban on even access/transfer walking; taxi_above number denotes requiring a taxi for distances above that many km.
outbound_mode, return_mode take "train" or "airplane"; direction_not {which:"outbound|return",mode:"train|airplane"}.
arrive_by, leave_min (no earlier), leave_max (no later) take {name:place,time:"HH:MM"}; duration_min takes {name:place,minutes:number}. If a request also explicitly requires visiting the timed named place, preserve the required visit.
Do not silently approximate an unsupported request. No prose outside the JSON."""
PARAMS = dict(model="qwen3.8-flash", temperature=0, enable_thinking=False, max_tokens=4096,
              response_format={"type":"json_object"}, stream=False)
KINDS = set("""budget beds hotel_feature hotel_names hotel_radius attraction_name attraction_not
attraction_type attraction_type_not free_attractions restaurant_any restaurant_not cuisine_any
cuisine_not mode_not no_walk_legs taxi_above outbound_mode return_mode direction_not arrive_by
leave_min leave_max duration_min unparsed""".split())

def payload(row):
    if set(row) != set(FIELDS) or not isinstance(row["nature_language"], str):
        raise ValueError("Visible record must contain exactly the six challenge fields")
    return dict(**PARAMS, messages=[dict(role="system", content=PROMPT),
        dict(role="user", content=json.dumps({k:row[k] for k in FIELDS}, ensure_ascii=False))])

def unknown(quote, span, reason):
    return dict(kind="unparsed", value=None, evidence=quote, span=span, reason=reason)

def failed_tree(source, reason):
    return dict(common=[unknown(source, [0,len(source)], reason)], alternatives=[[]], disjunctive=False)

def read_output(content, source):
    """Bind source spans only. Entity lookup and typed values are the shared frozen reader's job."""
    obj = json.loads(content)
    common, options, either = obj["common"], obj["alternatives"], obj["disjunctive"]
    if (not isinstance(common,list) or not isinstance(options,list) or type(either) is not bool
            or not all(isinstance(g,list) for g in options)
            or (either and (len(options)<2 or any(not g for g in options)))
            or (not either and len(options)>1)):
        raise ValueError("invalid logical grouping")
    def atom(node):
        if not isinstance(node, dict):
            return unknown("", [-1,-1], "malformed model atom")
        quote = node.get("evidence")
        if not isinstance(quote,str) or not quote.strip():
            return unknown("", [-1,-1], "missing model evidence")
        i = source.find(quote)
        if i >= 0:
            span = [i, i+len(quote)]
        else:
            hit = re.search(r"\s+".join(map(re.escape,quote.strip().split())), source, re.I)
            if not hit:
                return unknown(quote, [-1,-1], "model evidence not found verbatim")
            quote, span = hit.group(), list(hit.span())
        kind = node.get("kind")
        if not isinstance(kind,str) or kind not in KINDS or kind=="unparsed" or "value" not in node:
            return unknown(quote,span,"unsupported or malformed model atom")
        return dict(kind=kind, value=node["value"], evidence=quote, span=span)
    return dict(common=list(map(atom,common)), alternatives=[list(map(atom,g)) for g in options] or [[]],
                disjunctive=either)

