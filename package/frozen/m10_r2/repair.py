"""Conservative repair of recorded constraint JSON using visible evidence and public catalogues."""
from copy import deepcopy
import json
import math
import re

from m10_r1.model_ir import failed_tree, read_output

BUDGET_FIELDS = ("sector", "basis", "amount")
SECTORS = {"total", "transport", "intercity", "dining", "sightseeing", "accommodation"}
TIME_KINDS = {"arrive_by", "leave_min", "leave_max"}


def norm(text):
    return " ".join(text.casefold().split())


def quote_in(source, evidence):
    if not isinstance(evidence, str) or not evidence.strip():
        return None
    hit = re.search(r"\s+".join(map(re.escape, evidence.strip().split())), source, re.I)
    return hit.group() if hit else None


def unknown(node, reason):
    return dict(kind="unparsed", value=None, evidence=node.get("evidence", ""), reason=reason)


def temporal_kind(evidence, name, instant):
    """Infer only an explicitly qualified event, with one matching place and clock time."""
    times = re.findall(r"\b(?:[01]\d|2[0-3]):[0-5]\d\b", evidence)
    if times != [instant] or norm(name) not in norm(evidence):
        return None
    # Mask the place so words in a location name cannot look like timing instructions.
    text = re.sub(re.escape(name), "PLACE", evidence, flags=re.I)
    text = re.sub(r"\s+", " ", text).casefold()
    clock = re.escape(instant)
    lower = r"(?:no earlier than|not before|at or after|no sooner than|at least)"
    upper = r"(?:no later than|not after|at or before|by)"
    departure = r"(?:leave|depart(?: from)?)\s+(?:the\s+)?place"
    arrival = r"(?:arrive at|reach|get to|start the visit to)\s+(?:the\s+)?place"
    staying = r"(?:stay|remain)\s+(?:at|in)\s+(?:the\s+)?place"
    kinds = set()
    if re.search(departure+r"\s+"+lower+r"\s+"+clock, text):
        kinds.add("leave_min")
    if re.search(departure+r"\s+"+upper+r"\s+"+clock, text):
        kinds.add("leave_max")
    if re.search(staying+r"\s+until\s+at least\s+"+clock, text):
        kinds.add("leave_min")
    if re.search(arrival+r"\s+"+upper+r"\s+"+clock, text):
        kinds.add("arrive_by")
    if re.search(departure+r"\s+(?:at\s+)?"+clock+r"\s+or (?:later|after)", text):
        kinds.add("leave_min")
    if re.search(departure+r"\s+(?:at\s+)?"+clock+r"\s+or (?:earlier|before)", text):
        kinds.add("leave_max")
    if re.search(arrival+r"\s+(?:at\s+)?"+clock+r"\s+or (?:earlier|before)", text):
        kinds.add("arrive_by")
    if re.search(arrival+r"\s+"+lower+r"\s+"+clock, text):
        kinds.add("unsupported_arrival_lower_bound")
    if re.search(r"\b(?:not|never|avoid|don't|do not)\s+(?:leave|depart|arrive|reach|stay|remain)\b", text):
        return None
    return next(iter(kinds)) if len(kinds) == 1 else None


def node_repair(node, source, catalog):
    if not isinstance(node, dict):
        return node, None
    quote = quote_in(source, node.get("evidence"))
    if quote is None:
        return node, None
    fixed = deepcopy(node)
    kind = node.get("kind")
    reason = None
    if kind == "budget" and any(k in node for k in BUDGET_FIELDS):
        flat = {k:node[k] for k in BUDGET_FIELDS if k in node}
        nested = node.get("value")
        if nested is not None and (not isinstance(nested, dict) or
                any(k in nested and nested[k] != v for k,v in flat.items())):
            return unknown(node, "conflicting budget JSON levels"), "budget_conflict_rejected"
        merged = {**(nested or {}), **flat}
        amount = merged.get("amount")
        valid = (all(k in merged for k in BUDGET_FIELDS) and merged.get("sector") in SECTORS
                 and merged.get("basis") in {"party_trip", "person_trip"}
                 and type(amount) in (int, float) and math.isfinite(amount) and amount >= 0)
        if not valid:
            return unknown(node, "incomplete or invalid flat budget"), "budget_invalid_rejected"
        fixed["value"] = merged
        for k in BUDGET_FIELDS:
            fixed.pop(k, None)
        reason = "budget_value_object"
    elif kind in TIME_KINDS and isinstance(node.get("value"), dict):
        value = node["value"]
        if not isinstance(value.get("name"), str) or not isinstance(value.get("time"), str):
            return node, None
        event = temporal_kind(quote, value["name"], value["time"])
        if event == "unsupported_arrival_lower_bound":
            return unknown(node, "explicit arrival lower bound has no supported kind"), "unsupported_time_rejected"
        if event is not None and event != kind:
            fixed["kind"] = event
            reason = "time_event_direction"
    elif kind == "attraction_name" and isinstance(node.get("value"), str):
        value = node["value"]
        needle = norm(value)
        names = [n for n in catalog["names"] if norm(n) == needle]
        types = sorted(set(t for t in catalog["types"] if norm(t) == needle))
        if (not names and len(types) == 1 and needle in norm(quote)
                and re.search(r"\b(?:visit|include|see|explore)\b", quote, re.I)
                and not re.search(r"\b(?:named|called|specific|exact|not|never|avoid|without)\b|n't\b", quote, re.I)):
            fixed["kind"], fixed["value"] = "attraction_type", types[0]
            reason = "unique_catalog_category"
    if reason:
        return fixed, dict(reason=reason, before=node, after=fixed, evidence=quote)
    return node, None


def repair(q, raw_text, catalog):
    """Return the accepted raw IR and a repair audit. Inputs contain no scoring information."""
    source = q["nature_language"]
    audit = []
    try:
        obj = json.loads(raw_text)
        # Check grouping before any node operation, using the frozen contract.
        read_output(raw_text, source)
    except (ValueError, KeyError, TypeError, IndexError):
        return failed_tree(source, "invalid_model_ir"), [
            dict(reason="invalid_original_structure", action="preserved_unknown_fallback")]
    grouped = [("common", obj["common"])] + [
        (f"alternatives[{i}]", group) for i,group in enumerate(obj["alternatives"])]
    for group_path, nodes in grouped:
        for i,node in enumerate(nodes):
            fixed, event = node_repair(node, source, catalog)
            if event:
                detail = event if isinstance(event, dict) else dict(reason=event, before=node, after=fixed)
                audit.append(dict(path=f"{group_path}[{i}]", **detail))
                nodes[i] = fixed
    return read_output(json.dumps(obj, ensure_ascii=False), source), audit

