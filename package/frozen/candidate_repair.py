"""Bounded candidate completion from public catalogues and visible requirements."""
from copy import deepcopy
from difflib import SequenceMatcher
from math import ceil

from plan_compile import amount, clock, json_value, minute, number
from trip_requirements import normalized


def records(frame):
    if frame is None:
        return []
    if "name" in frame:
        frame = frame[~frame["name"].duplicated(keep=False)]
    cleaned = frame.replace([float("inf"),float("-inf")],None).astype(object)
    cleaned = cleaned.where(frame.notna(),None)
    return json_value(cleaned.to_dict("records"))


def nearby(row, anchor):
    return (row["lat"]-anchor[0])**2+(row["lon"]-anchor[1])**2


class CandidateBuilder:
    def __init__(self, question, plan, env, requirements, branch, strategy):
        self.question = question
        self.source = plan
        self.env = env
        self.requirements = requirements
        self.branch = branch
        self.strategy = strategy
        self.nodes = requirements.branches[branch]["nodes"]
        self.decisions = []
        self.used_attractions = set()
        self.used_restaurants = set()
        self.hotel = None
        self.anchor = None

    def values(self, kind):
        return [n["value"] for n in self.nodes if n["kind"] == kind]

    def limit(self, sector):
        caps = [v["maximum"] for v in self.values("budget") if v["sector"] == sector]
        return min(caps) if caps else float("inf")

    def service(self, outbound):
        q = self.question
        origin, dest = (q["start_city"],q["target_city"]) if outbound else (q["target_city"],q["start_city"])
        requested = self.values("outbound_mode" if outbound else "return_mode")
        options = []
        for mode in requested or ["train","airplane"]:
            frame = self.env.intercitytransport.select(origin,dest,mode)
            key = "TrainID" if mode=="train" else "FlightID"
            if frame is None or frame.empty or key not in frame:
                continue
            frame = frame[~frame[key].duplicated(keep=False)]
            for row in records(frame):
                try:
                    start, end = minute(row["BeginTime"]), minute(row["EndTime"])
                except ValueError:
                    continue
                if not number(row.get("Cost")) or end <= start or not isinstance(self.env.poi.search(q["target_city"],row["To" if outbound else "From"]),tuple):
                    continue
                late = max(0,end-660) if outbound else max(0,1080-start)
                # Cost-oriented alternatives reserve time after an early arrival.
                key = (late, row["Cost"], end if outbound else -start)
                if self.strategy == "economy":
                    key = (row["Cost"]+late*2, late, end if outbound else -start)
                options.append((key,mode,row))
        if not options:
            raise ValueError("no same-day service satisfies the requested direction and mode")
        _, mode, row = min(options,key=lambda value:value[0])
        key = "TrainID" if mode=="train" else "FlightID"
        self.decisions.append(dict(kind="service",direction="outbound" if outbound else "return",record=row))
        return dict(type=mode, start=row["From"], end=row["To"], start_time=row["BeginTime"],
                    end_time=row["EndTime"], price=row["Cost"], tickets=q["people_number"],
                    cost=amount(row["Cost"],q["people_number"]),transports=[],**{key:row[key]})

    def select_hotel(self):
        q = self.question
        pool = records(self.requirements.hotels)
        requested = set(name for names in self.values("hotel_names") for name in names)
        beds = self.values("beds")
        radii = self.values("hotel_radius")
        centers = []
        for value in radii:
            center = self.env.poi.search(q["target_city"],value["center"])
            if not isinstance(center,tuple):
                raise ValueError("requested radius anchor is absent from public POIs")
            centers.append((value,center))
        from geopy.distance import geodesic
        pool = [row for row in pool if row["numbed"] > 0 and
                (not requested or row["name"] in requested) and (not beds or row["numbed"] in beds) and
                row["price"]*ceil(q["people_number"]/row["numbed"])*(q["days"]-1) <= self.limit("accommodation") and
                all(geodesic((row["lat"],row["lon"]),center).km <= value["km"] for value,center in centers)]
        if not pool:
            raise ValueError("no hotel satisfies explicit name, room type, radius and lodging budget")
        source_names = [a.get("position","") for d in self.source["itinerary"] for a in d["activities"] if a.get("type")=="accommodation"]
        exact = [row for row in pool if row["name"] in source_names]
        if exact and self.strategy == "preserve":
            self.hotel = min(exact,key=lambda row:row["price"]*ceil(q["people_number"]/row["numbed"]))
        else:
            anchors = [self.env.poi.search(q["target_city"],a.get("position",""))
                       for d in self.source["itinerary"] for a in d["activities"] if a.get("type")=="attraction"]
            anchors = [a for a in anchors if isinstance(a,tuple)]
            anchor = anchors[0] if anchors else (pool[0]["lat"],pool[0]["lon"])
            self.hotel = min(pool,key=lambda row:(
                nearby(row,anchor) if self.strategy=="nearby" else row["price"]*ceil(q["people_number"]/row["numbed"]),
                row["price"],row["name"]))
        self.anchor = (self.hotel["lat"],self.hotel["lon"])
        self.decisions.append(dict(kind="hotel",source_names=source_names,eligible=len(pool),record=self.hotel))

    def visit(self, template, target_name=None, target_type=None):
        pool = [r for r in records(self.requirements.attractions) if r["name"] not in self.used_attractions]
        if self.values("free_attractions"):
            pool = [r for r in pool if r["price"]==0]
        if target_name:
            pool = [r for r in pool if r["name"]==target_name]
        if target_type:
            pool = [r for r in pool if normalized(r["type"])==normalized(target_type)]
        if not pool:
            raise ValueError("no attraction satisfies the requested entity/type and exclusions")
        old_name = template.get("position","")
        exact = [r for r in pool if r["name"]==old_name]
        row = exact[0] if exact and self.strategy=="preserve" else min(pool,key=lambda r:(
            r["price"] if self.strategy=="economy" else 0,
            nearby(r,self.anchor), -SequenceMatcher(None,normalized(old_name),normalized(r["name"])).ratio(),r["name"]))
        self.used_attractions.add(row["name"])
        self.anchor = (row["lat"],row["lon"])
        duration = max(30,ceil(float(row["recommendmintime"])*60))
        try:
            preferred = max(480,minute(template["start_time"]))
        except (KeyError,ValueError):
            preferred = 540
        opening, closing = minute(row["opentime"]),minute(row["endtime"])
        if preferred+duration > closing:
            preferred = opening
        self.decisions.append(dict(kind="attraction",source_name=old_name,eligible=len(pool),record=row))
        return dict(type="attraction",position=row["name"],start_time=clock(preferred),
                    end_time=clock(preferred+duration),price=row["price"],tickets=self.question["people_number"],
                    cost=amount(row["price"],self.question["people_number"]),transports=[])

    def meal(self, template, cap, required=False):
        kind = template["type"]
        q = self.question
        if kind=="breakfast":
            return dict(type=kind,position=self.hotel["name"],start_time="07:00",end_time="07:30",
                        price=0,cost=0,transports=[])
        forbidden_names = set(name for values in self.values("restaurant_not") for name in values)
        forbidden_cuisines = set(normalized(c) for values in self.values("cuisine_not") for c in values)
        wanted_names = set(name for values in self.values("restaurant_any") for name in values) if required else set()
        wanted_cuisines = set(normalized(c) for values in self.values("cuisine_any") for c in values) if required else set()
        begin,end = (660,840) if kind=="lunch" else (1020,1200)
        pool = [row for row in records(self.requirements.restaurants)
                if row["name"] not in self.used_restaurants | forbidden_names and
                normalized(row["cuisine"]) not in forbidden_cuisines and
                (not wanted_names or row["name"] in wanted_names) and
                (not wanted_cuisines or normalized(row["cuisine"]) in wanted_cuisines) and
                row["price"] <= cap and
                max(minute(row["opentime"]),begin)+60 <= min(minute(row["endtime"]),end)]
        if not pool:
            raise ValueError("no unused restaurant satisfies cuisine, name, budget and opening window")
        old_name=template.get("position","")
        exact=[row for row in pool if row["name"]==old_name]
        row=exact[0] if exact and self.strategy=="preserve" else min(pool,key=lambda r:(
            r["price"] if self.strategy=="economy" else 0,nearby(r,self.anchor),r["price"],r["name"]))
        self.used_restaurants.add(row["name"])
        self.anchor=(row["lat"],row["lon"])
        start=max(minute(row["opentime"]),720 if kind=="lunch" else 1080)
        if start+60 > end:
            start=max(begin,minute(row["opentime"]))
        self.decisions.append(dict(kind=kind,source_name=old_name,eligible=len(pool),record=row))
        return dict(type=kind,position=row["name"],start_time=clock(start),end_time=clock(start+60),
                    price=row["price"],cost=amount(row["price"],q["people_number"]),transports=[])

    def build(self):
        q=self.question
        go,back=self.service(True),self.service(False)
        self.select_hotel()
        nights=q["days"]-1
        lodging=self.hotel["price"]*ceil(q["people_number"]/self.hotel["numbed"])*nights
        available_total=self.limit("total")-go["cost"]-back["cost"]-lodging
        if available_total < 0:
            raise ValueError("intercity and lodging costs already exceed total budget")
        meal_slots=sum(a.get("type") in ("lunch","dinner") for d in self.source["itinerary"] for a in d["activities"])
        dining_cap=min(self.limit("dining"),available_total)
        cap=dining_cap/max(1,meal_slots*q["people_number"])
        target_names=list(dict.fromkeys(self.values("attraction_name")+
                         [v["name"] for kind in ("leave_min","leave_max") for v in self.values(kind)]))
        target_types=list(dict.fromkeys(self.values("attraction_type")))
        food_required=bool(self.values("restaurant_any") or self.values("cuisine_any"))
        days=[]
        for di,source_day in enumerate(self.source["itinerary"]):
            acts=[deepcopy(go)] if di==0 else []
            seen_meals=set()
            for template in source_day["activities"]:
                kind=template.get("type")
                if kind in ("train","airplane","accommodation","taxi","metro","walk"):
                    continue
                if di==q["days"]-1 and (
                    kind=="attraction" and minute(back["start_time"])<600 or
                    kind=="lunch" and minute(back["start_time"])<780 or
                    kind=="dinner" and minute(back["start_time"])<1140 or
                    kind=="breakfast" and minute(back["start_time"])<420):
                    self.decisions.append(dict(kind="omit_optional_before_return",activity=kind,
                        source_name=template.get("position"),reason="fixed return departure precedes its window"))
                    continue
                if kind in ("breakfast","lunch","dinner"):
                    if kind in seen_meals:
                        continue
                    if di==0 and kind=="breakfast":
                        self.decisions.append(dict(kind="omit_optional_breakfast",
                            reason="first-day outbound travel precedes destination meals"))
                        continue
                    if di==0 and minute(go["end_time"]) >= {"breakfast":540,"lunch":840,"dinner":1200}[kind]:
                        continue
                    chosen=self.meal(template,cap,food_required and kind!="breakfast")
                    if kind!="breakfast":
                        food_required=False
                    seen_meals.add(kind)
                    acts.append(chosen)
                elif kind=="attraction":
                    chosen=self.visit(template,target_names[0] if target_names else None,
                                      target_types[0] if target_types and not target_names else None)
                    if chosen["position"] in target_names:
                        target_names.remove(chosen["position"])
                    row=self.requirements.row(chosen["position"],self.requirements.attractions)
                    target_types=[t for t in target_types if normalized(t)!=normalized(row["type"])]
                    acts.append(chosen)
                else:
                    raise ValueError("cannot infer semantics of unsupported activity")
            if di<q["days"]-1:
                rooms=ceil(q["people_number"]/self.hotel["numbed"])
                acts.append(dict(type="accommodation",position=self.hotel["name"],start_time="20:00",end_time="24:00",
                    price=self.hotel["price"],room_type=int(self.hotel["numbed"]),rooms=rooms,
                    cost=amount(self.hotel["price"],rooms),transports=[]))
            else:
                acts.append(deepcopy(back))
            days.append(dict(day=di+1,activities=acts))
        if target_names or target_types or food_required:
            raise ValueError("draft has insufficient slots for mandatory requested entities or categories")
        return dict(start_city=q["start_city"],target_city=q["target_city"],people_number=q["people_number"],itinerary=days)


def complete_candidates(question, plan, env, requirements):
    attempts=[]
    for index,branch in enumerate(requirements.branches):
        if branch["unsupported"]:
            attempts.append(dict(branch=index,status="unsupported",details=branch["unsupported"]))
            continue
        for strategy in ("preserve","economy","nearby"):
            builder=CandidateBuilder(question,plan,env,requirements,index,strategy)
            try:
                candidate=builder.build()
                attempts.append(dict(branch=index,strategy=strategy,status="generated",
                                     plan=candidate,decisions=builder.decisions))
            except (KeyError,TypeError,ValueError) as exc:
                attempts.append(dict(branch=index,strategy=strategy,status="blocked",
                                     message=str(exc),decisions=builder.decisions))
    return attempts
