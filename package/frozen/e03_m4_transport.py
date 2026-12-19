"""Paired, timetable-preserving local fare alternatives for a completed E03 itinerary."""
from collections import defaultdict
from copy import deepcopy
import time

from geopy.distance import geodesic
from e03_m2 import environment_issues
from e03_m3_ir import cents
from e03_m3_v2_routes import RouteBook, walk_stats
from offline import mins


def walk_units(legs):
    return sum(round(t["distance"]*100) for t in legs if t["mode"]=="walk")


def moving(legs):
    return sum(mins(t["end_time"])-mins(t["start_time"]) for t in legs)


def options(query, plan, env, verdict, deadline):
    book = RouteBook(query, env)
    nodes = verdict["outside_groups"] + [node for branch in verdict["branches"] if branch["status"]=="PASS"
                                         for node in branch["checks"]]
    banned = {n["value"] for n in nodes if n["kind"]=="mode_not"}
    forbid_access = any(n["kind"]=="no_walk_legs" for n in nodes)
    limits = [n["value"] for n in nodes if n["kind"]=="taxi_above"]
    available = defaultdict(list)
    for day_index, day in enumerate(plan["itinerary"]):
        for index, activity in enumerate(day["activities"]):
            if time.monotonic() >= deadline:
                return available, True
            old = activity["transports"]
            if len(old)!=1 or old[0]["mode"]!="taxi": continue
            taxi = old[0]
            start, end = taxi["start"], taxi["end"]
            if limits:
                xy, yz = (env.poi.search(query["target_city"],place) for place in (start,end))
                if not isinstance(xy,tuple) or not isinstance(yz,tuple) or geodesic(xy,yz).km>min(limits):
                    continue
            for mode in ("walk","metro"):
                if mode in banned: continue
                result = book.get(start,end,mins(taxi["start_time"]),mode)
                if result is None: continue
                legs, arrival, fare = result
                walk = walk_units(legs)
                delay = arrival-mins(taxi["end_time"])
                extra = moving(legs)-moving(old)
                saving = cents(taxi["cost"])-fare
                if (arrival<=mins(activity["start_time"]) and saving>0 and walk<=100
                        and not (forbid_access and walk) and max(delay,extra)<=10):
                    available[day_index].append((index,mode,legs,saving,delay,extra,walk))
    return available, False


def substitute(plan, candidates, strict):
    trial = deepcopy(plan)
    changes = []
    chains = [a["transports"] for d in plan["itinerary"] for a in d["activities"] if a["transports"]]
    spare = max(0,15*len(chains)-sum(map(moving,chains)))
    for di, day in enumerate(trial["itinerary"]):
        room = max(0,1000-sum(walk_units(a["transports"]) for a in day["activities"]))
        remaining = 0 if strict else 10
        used = set()
        for ai, mode, legs, saving, delay, extra, walk in sorted(
                candidates.get(di,()),key=lambda v:(-v[3],v[4],v[6],v[0],v[1])):
            if ai in used or delay>remaining or extra>min(0 if strict else 10,spare) or walk>room:
                continue
            old = day["activities"][ai]["transports"][0]
            used.add(ai)
            room -= walk
            remaining -= max(0,delay)
            spare -= max(0,extra)
            changes.append(dict(day=day["day"],activity_index=ai,start=old["start"],end=old["end"],
                                mode=mode,saving_cents=saving,walk_km=walk/100,
                                duration_delta_minutes=extra,arrival_delta_minutes=delay))
            day["activities"][ai]["transports"]=legs
    return trial, changes


def variants(query, plan, env, req, validator, deadline):
    initial = req.evaluate(plan) if plan else None
    available, truncated = ({},False)
    if initial and initial["status"]=="PASS" and not environment_issues(query,plan,validator):
        available,truncated = options(query,plan,env,initial,deadline)
    base = walk_stats(plan)["preference"] if plan else []
    result = {}
    for name in ("strict","safe"):
        trial, changes = substitute(plan,available,name=="strict") if available else (plan,[])
        reason = None
        if changes:
            v = req.evaluate(trial)
            if (v["status"]!="PASS" or any(b["status"]=="PASS" and a["status"]!="PASS"
                    for b,a in zip(initial["branches"],v["branches"]))):
                reason = "protected_branch"
            elif initial["ledger_cents"]["transport"]-v["ledger_cents"]["transport"]!=sum(c["saving_cents"] for c in changes):
                reason = "fare_ledger"
            elif any(n+1e-12<b for n,b in zip(walk_stats(trial)["preference"],base)):
                reason = "preference"
            elif environment_issues(query,trial,validator):
                reason = "environment"
            if reason:
                trial,changes = plan,[]
        result[name]=(trial,dict(changes=changes,rejected=reason,deadline_truncated=truncated))
    return result
