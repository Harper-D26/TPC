"""Time-bounded local edits to a complete, already feasible E03 itinerary."""
from collections import Counter
from copy import deepcopy
from functools import lru_cache
from math import ceil, cos, radians
import time

import numpy as np
from e03_m2 import environment_issues
from e03_m3_close_worker import hashed, rank as prior_rank
from e03_m3_ir import MEALS
from e03_m3_v2_routes import RouteBook, walk_stats
from e03_m4_transport import moving
from offline import clock, mins
from plan_compile import MEAL_WINDOWS

LOCAL_SECONDS = 30.
CAP_SHARE = .15
FINAL_RESERVE = 7.
MAX_DEPTH = 5


def allowance(cap, remaining):
    return max(0.,min(LOCAL_SECONDS, CAP_SHARE*(cap or 0), remaining-FINAL_RESERVE))


def stop_name(act, arriving=False):
    return act.get("position") or act["end" if arriving else "start"]


def meal_fits(kind, start, end):
    low,high=MEAL_WINDOWS.get(kind,(0,1440))
    return low<=start<end<=high


def passed_branches(verdict):
    return {i for i,b in enumerate(verdict["branches"]) if b["status"]=="PASS"}


class Neighborhood:
    def __init__(self,q,req,env,seed_verdict,deadline):
        self.q,self.req,self.env,self.deadline=q,req,env,deadline
        self.book=RouteBook(q,env)
        self.branches=passed_branches(seed_verdict)
        nodes=seed_verdict["outside_groups"]+[n for i in sorted(self.branches) for n in seed_verdict["branches"][i]["checks"]]
        self.locked=set()
        for n in nodes:
            k,v=n["kind"],n["value"]
            if k in ("arrive_by","leave_min","leave_max","duration_min"): self.locked.add(v["name"])
            elif k=="attraction_name": self.locked.add(v)
            elif k=="restaurant_any": self.locked.update(v)
        banned={n["value"] for n in nodes if n["kind"]=="mode_not"}
        self.modes=[v for v in ("walk","metro","taxi") if v not in banned]
        self.zero_walk=any(n["kind"]=="no_walk_legs" for n in nodes)
        self.threshold=min((n["value"] for n in nodes if n["kind"]=="taxi_above"),default=None)
        self.tight=any(n["kind"]=="budget" and n["value"]["sector"] in ("total","transport") for n in nodes)
        self.free=any(n["kind"]=="free_attractions" for n in nodes)
        self.catalog={}
        self.xy=lru_cache(maxsize=2048)(lambda name:env.poi.search(q["target_city"],name))
        self.nearest=lru_cache(maxsize=2048)(self._nearest)
        self.rejects=Counter()

    def check(self):
        if time.monotonic()>=self.deadline: raise TimeoutError("local search deadline")

    def table(self, family):
        if family not in self.catalog:
            frame=self.req.attractions if family=="attraction" else self.req.restaurants
            frame=frame.drop_duplicates("name",keep="first").dropna(subset=["name","lat","lon","price"])
            if family=="attraction" and self.free: frame=frame[frame.price==0]
            self.catalog[family]=(frame.to_dict("records"),frame.lat.to_numpy(dtype=float),frame.lon.to_numpy(dtype=float),
                                  frame.price.to_numpy(dtype=float),frame["type" if family=="attraction" else "cuisine"].to_numpy())
        return self.catalog[family]

    def _nearest(self,family,start,end,category):
        records,lat,lon,price,types=self.table(family)
        a,b=self.xy(start),self.xy(end)
        if not isinstance(a,tuple) or not isinstance(b,tuple): return ()
        scale=cos(radians(.5*(a[0]+b[0])))
        dist=np.hypot(lat-a[0],(lon-a[1])*scale)+np.hypot(lat-b[0],(lon-b[1])*scale)
        indices=np.flatnonzero(types==category) if category is not None else np.arange(len(price))
        order=indices[np.argsort(dist[indices],kind="stable")[:30]]
        budget=sorted(order,key=lambda i:(round(float(dist[i]),2),float(price[i]),str(records[i]["name"])))
        # One geographic and one cost-sensitive ordering with deterministic ties.
        return tuple(records[i] for i in dict.fromkeys(v for pair in zip(order,budget) for v in pair))

    def edge(self,start,end,depart,latest,cheap):
        self.check()
        modes=self.modes
        if self.threshold is not None and start!=end:
            from geopy.distance import geodesic
            a,b=self.xy(start),self.xy(end)
            if not isinstance(a,tuple) or not isinstance(b,tuple): return None
            if geodesic(a,b).km>self.threshold: modes=[m for m in modes if m=="taxi"]
        opts=[r for r in self.book.options(start,end,depart,modes) if r[1]<=latest and
              all(t["mode"]!="walk" or t["distance"]<= (0 if self.zero_walk else 10) for t in r[0])]
        if not opts: return None
        return min(opts,key=(lambda r:(r[2],moving(r[0]),r[1])) if cheap else (lambda r:(moving(r[0]),r[2],r[1])))

    def catalog_activity(self,row,kind,start,end):
        op,cl=mins(row["opentime"]),mins(row["endtime"])
        if cl<=op: cl+=1440
        if not (op<=start<end<=cl and meal_fits(kind,start,end)): return None
        price=float(row["price"])
        act=dict(type=kind,position=row["name"],start_time=clock(start),end_time=clock(end),price=price,
                 cost=round(price*self.q["people_number"],2),transports=[])
        if kind=="attraction": act["tickets"]=self.q["people_number"]
        return act

    def previous(self,plan,di,ix):
        if ix:
            act=plan["itinerary"][di]["activities"][ix-1]
            return stop_name(act,True),mins(act["end_time"])
        if di:
            hotel=plan["itinerary"][di-1]["activities"][-1]
            return stop_name(hotel,True),360
        return None

    def slots(self,plan,metric):
        slots=[]
        for di,day in enumerate(plan["itinerary"]):
            acts=day["activities"]
            meals={a["type"] for a in acts if a["type"] in MEALS}
            for ix,act in enumerate(acts):
                prev=self.previous(plan,di,ix)
                if prev is None: continue
                now=prev[1]; latest=mins(act["start_time"])
                if latest-now>=30:
                    for kind,window in MEAL_WINDOWS.items():
                        room=min(latest,window[1])-max(now,window[0])
                        if kind not in meals and room>=30:
                            slots.append((2.0+min(room,180)/1000,di,ix,"insert",kind))
                    if metric["preference"][0]<1 and min(latest,1260)-max(now,480)>=45:
                        slots.append((1.65+min(latest-now,200)/1000,di,ix,"insert","attraction"))
                if ix+1==len(acts) or act["type"] not in (*MEALS,"attraction") or act["position"] in self.locked:
                    continue
                following=acts[ix+1]
                cost=moving(act["transports"])+moving(following["transports"])
                if cost>0 and metric["preference"][1]<1:
                    slots.append((1+min(cost,240)/180,di,ix,"replace",act["type"]))
                    if (ix+2<len(acts) and following["type"] in (*MEALS,"attraction")
                            and following["position"] not in self.locked):
                        slots.append((.92+min(cost,240)/180,di,ix,"swap",act["type"]))
        return sorted(slots,key=lambda s:(-s[0],*s[1:]))

    def alternatives(self,plan,di,ix,operation,kind,used):
        acts=plan["itinerary"][di]["activities"]
        start,depart=self.previous(plan,di,ix)
        old=acts[ix]
        count={"insert":0,"replace":1,"swap":2}[operation]
        following=acts[ix+count]
        dest=stop_name(following)
        latest=mins(following["start_time"])
        if operation=="swap":
            for cheap in ([False,True] if self.tight else [False]):
                mid=[];here,now=start,depart
                for donor,slot in zip((acts[ix+1],old),(old,acts[ix+1])):
                    op,cl=mins(slot["start_time"]),mins(slot["end_time"])
                    row=self.req.row(donor["position"],self.req.attractions if donor["type"]=="attraction" else self.req.restaurants)
                    if row is None: break
                    activity=self.catalog_activity(row,donor["type"],op,cl)
                    edge=self.edge(here,donor["position"],now,op,cheap) if activity else None
                    if edge is None: break
                    mid.append(dict(activity,transports=edge[0]))
                    here,now=donor["position"],cl
                if len(mid)==2:
                    final=self.edge(here,dest,now,latest,cheap)
                    if final is not None: yield mid,dict(following,transports=final[0])
            return
        family="attraction" if kind=="attraction" else "meal"
        category=None
        if operation=="replace":
            row=self.req.row(old["position"],self.req.attractions if family=="attraction" else self.req.restaurants)
            if row is None: return
            category=row["type" if family=="attraction" else "cuisine"]
        offered=0
        for row in self.nearest(family,start,dest,category):
            self.check()
            name=row["name"]
            if name in used: continue
            if operation=="replace":
                op,cl=mins(old["start_time"]),mins(old["end_time"])
                if self.catalog_activity(row,kind,op,cl) is None: continue
            else:
                low,high=MEAL_WINDOWS.get(kind,(480,1260))
                duration=max(45,ceil(60*float(row["recommendmintime"]))) if family=="attraction" else 30
                op=max(depart,low,mins(row["opentime"]))
                if op+duration>min(high,latest) or self.catalog_activity(row,kind,op,op+duration) is None: continue
            success=False
            for cheap in ([False,True] if self.tight else [False]):
                edge=self.edge(start,name,depart,op if operation=="replace" else latest,cheap)
                if edge is None: continue
                begin=op if operation=="replace" else max(op,edge[1])
                end=cl if operation=="replace" else begin+duration
                activity=self.catalog_activity(row,kind,begin,end)
                if not activity or end>latest: continue
                final=self.edge(name,dest,end,latest,cheap)
                if final is not None:
                    success=True
                    yield [dict(activity,transports=edge[0])],dict(following,transports=final[0])
            offered+=success
            if offered>=2: break

    def proposals(self,plan,metric):
        used={a.get("position") for day in plan["itinerary"] for a in day["activities"]}
        slots=self.slots(plan,metric)
        # Try the best slots of every operation before spending time on its tail.
        by_type={op:[s for s in slots if s[3]==op] for op in ("insert","replace","swap")}
        for depth in range(max(map(len,by_type.values()),default=0)):
            for group in by_type.values():
                if depth>=len(group): continue
                self.check()
                _,di,ix,op,kind=group[depth]
                count={"insert":0,"replace":1,"swap":2}[op]
                any_candidate=False
                for middle,end in self.alternatives(plan,di,ix,op,kind,used):
                    any_candidate=True
                    days=list(plan["itinerary"]); acts=days[di]["activities"]
                    days[di]=dict(days[di],activities=acts[:ix]+middle+[end]+acts[ix+count+1:])
                    yield dict(plan,itinerary=days),dict(operation=op,kind=kind,day=di+1,index=ix)
                if not any_candidate: self.rejects[op+"_no_timed_route"]+=1


def objective(metric,verdict):
    return (round(sum(metric["preference"]),12),-verdict["ledger_cents"]["total"],-metric["total_km"])


def search(q,seed,env,req,validator,seconds,algorithm,archive=False):
    started=time.monotonic()
    deadline=started+seconds
    initial=req.evaluate(seed); initial_metrics=walk_stats(seed)
    key=hashed(seed)
    first_score=objective(initial_metrics,initial)
    best,best_key,best_score=seed,key,first_score
    records={}; plans={} if archive else None
    reasons=Counter()
    def keep(k,p,why,metric,verdict,valid,move,parent):
        record=dict(key=k,source=move,parent=parent,reason=why,seconds=time.monotonic()-started,
                    preference=metric["preference"],walking=metric["total_km"],max_walk=metric["max_leg"],eligible=valid)
        if verdict:
            record.update(text=verdict["status"],cents=verdict["ledger_cents"]["total"])
            if valid: record.update(new_rank=objective(metric,verdict),old_rank=prior_rank(req,verdict,metric))
        records[k]=record
        if plans is not None: plans[k]=p
        reasons[why]+=1
    keep(key,seed,"incumbent",initial_metrics,initial,True,"prefix",None)
    width={"greedy":1,"bounded":3}[algorithm]
    frontier=[(key,seed,initial_metrics)]
    first_gain=None;best_at=0.;levels=0;cutoff=False
    local=Neighborhood(q,req,env,initial,deadline)
    try:
        if initial["status"]=="PASS":
            for level in range(MAX_DEPTH):
                children=[]
                for parent,p,metric in frontier:
                    for child,move in local.proposals(p,metric):
                        local.check()
                        k=hashed(child)
                        if k in records: continue
                        met=walk_stats(child)
                        if met["over10"]:
                            keep(k,child,"long_walk",met,None,False,move,parent);continue
                        v=req.evaluate(child)
                        if v["status"]!="PASS" or not local.branches<=passed_branches(v):
                            keep(k,child,"public_constraint",met,v,False,move,parent);continue
                        errors=environment_issues(q,child,validator)
                        if errors:
                            keep(k,child,"environment:"+",".join(errors),met,v,False,move,parent);continue
                        if time.monotonic()>=deadline:
                            keep(k,child,"arrived_after_deadline",met,v,False,move,parent)
                            raise TimeoutError("validation exceeded local deadline")
                        value=objective(met,v)
                        keep(k,child,"accepted",met,v,True,move,parent)
                        if value>best_score:
                            best,best_key,best_score=child,k,value
                            best_at=time.monotonic()-started
                            if first_gain is None and value[0]>first_score[0]: first_gain=best_at
                        if value>=first_score: children.append((value,k,child,met))
                levels=level+1
                if not children: break
                children.sort(key=lambda c:(c[0],c[1]),reverse=True)
                frontier=[(k,p,m) for _,k,p,m in children[:width]]
    except TimeoutError:
        cutoff=True
    eligible=[r for r in records.values() if r["eligible"]]
    old=max(eligible,key=lambda r:r["old_rank"])
    return best,dict(algorithm=algorithm,limit=seconds,seconds=time.monotonic()-started,deadline_reached=cutoff,
                     prefix=key,selected=best_key,old_selection=old["key"],first_gain=first_gain,best_at=best_at,
                     levels=levels,eligible=len(eligible),unique=len(records),rejections=dict(reasons),
                     skipped_slots=dict(local.rejects),records=list(records.values()),plans=plans)
