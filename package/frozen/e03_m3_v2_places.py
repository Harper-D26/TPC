"""Build compact branch-specific itineraries from public E03 catalogue rows."""
from math import ceil
from copy import deepcopy

from e03_m2_fallback import features
from e03_m3_ir import cents
from e03_m3_repair import amounts, place_obligations
from e03_m3_v2_routes import burden
from offline import clock, mins
from plan_compile import MEAL_WINDOWS
from trip_requirements import normalized


def services(q, env, nodes, outbound, economy):
    role = "outbound" if outbound else "return"
    origin, dest = q["start_city"], q["target_city"]
    if not outbound:
        origin, dest = dest, origin
    modes = {"airplane", "train"}
    for node in nodes:
        kind, value = node["kind"], node["value"]
        if kind == role+"_mode":
            modes &= {value}
        if kind == "direction_not" and value["which"]==role:
            modes.discard(value["mode"])
    choices = []
    for mode in sorted(modes):
        frame = env.intercitytransport.select(origin, dest, mode)
        if frame is None or frame.empty:
            continue
        key = "FlightID" if mode=="airplane" else "TrainID"
        for r in frame.drop_duplicates(key, keep=False).to_dict("records"):
            start, end = mins(r["BeginTime"]), mins(r["EndTime"])
            if not 0 <= start < end < 1440:
                continue
            price = float(r["Cost"])
            poor_time = max(0, 390-start, end-1380)
            lost_minutes = max(0, end-600) if outbound else max(0, 1140-start)
            weight = price if economy else price*.10 + poor_time*2 + lost_minutes
            choices.append(((weight, poor_time, lost_minutes, str(r[key])),
                            dict(type=mode,start=r["From"],end=r["To"],start_time=r["BeginTime"],end_time=r["EndTime"],
                                 price=price,cost=round(q["people_number"]*price,2),tickets=q["people_number"],
                                 transports=[],**{key:r[key]})))
    for _, act in sorted(choices, key=lambda item:item[0]):
        anchor = act["end" if outbound else "start"]
        if isinstance(env.poi.search(q["target_city"], anchor), tuple):
            return act
    return None


def lodging(req, branch, anchor, limits, fixed):
    frame = req.hotels.drop_duplicates(subset=[k for k in req.hotels if k!="id"]).drop_duplicates("name", keep=False)
    frame = frame[frame.numbed > 0].copy()
    for n in branch["nodes"]:
        k, v = n["kind"], n["value"]
        if k == "hotel_names":
            frame = frame[frame.name.isin(v)]
        elif k == "beds":
            frame = frame[frame.numbed == v]
        elif k == "hotel_feature":
            frame = frame[frame.apply(lambda row: v in features(row), axis=1)]
        elif k == "hotel_radius":
            from geopy.distance import geodesic
            center = req.env.poi.search(req.city, v["center"])
            if not isinstance(center, tuple):
                return []
            frame = frame[frame.apply(lambda row: geodesic((row.lat, row.lon), center).km<=v["km"],axis=1)]
        if frame.empty:
            return []
    days = req.question["days"]
    frame["nightly"] = frame.price * frame.numbed.map(lambda beds:ceil(req.question["people_number"]/beds))
    frame = frame[(100*frame.nightly*(days-1) <= limits.get("accommodation",float("inf"))+.01) &
                  (100*frame.nightly*(days-1) <= limits.get("total",float("inf"))-fixed+.01)].copy()
    if frame.empty:
        return []
    frame["nearby"] = ((frame.lat-anchor[0])**2+(frame.lon-anchor[1])**2)**.5*100
    frame["rank"] = frame.nearby + frame.nightly*.018
    options = [frame.sort_values(["rank","name"]).iloc[0],frame.sort_values(["nightly","nearby","name"]).iloc[0]]
    return [r.to_dict() for i,r in enumerate(options) if not i or r["name"]!=options[0]["name"]]


def nearby_rows(frame, hotel, excluded, categories, free=False):
    rows=frame.drop_duplicates("name", keep="first")
    rows=rows[~rows.name.isin(excluded)]
    if categories:
        col="cuisine" if "cuisine" in rows else "type"
        rows=rows[~rows[col].map(normalized).isin(categories)]
    if free:
        rows=rows[rows.price==0]
    dist=((rows.lat-hotel["lat"])**2+(rows.lon-hotel["lon"])**2)**.5*100
    # Distance and price both matter when optional stops can be exchanged.
    rows=rows.assign(rank=dist+rows.price*.006).sort_values(["rank","name"])
    return rows.head(100).to_dict("records")


def build(q, req, branch_index, hotel, go, back, book, check_time):
    branch=req.branches[branch_index]
    nodes=branch["nodes"]
    limits=amounts(branch)
    n, days=q["people_number"],q["days"]
    rooms=ceil(n/hotel["numbed"])
    hotelcost=round(rooms*float(hotel["price"]),2)
    used_cents=cents(go["cost"])+cents(back["cost"])+(days-1)*cents(hotelcost)
    total_cap=limits.get("total",float("inf"))
    if used_cents>total_cap or cents(go["cost"])+cents(back["cost"])>limits.get("intercity",float("inf")):
        return None
    def values(kind):
        return [a["value"] for a in nodes if a["kind"]==kind]
    allowed=req.policy(branch_index)["allowed"]
    minimize_access="walk" in values("mode_not")
    bounded_transport="transport" in limits or "total" in limits
    if values("no_walk_legs"):
        allowed=[m for m in allowed if m=="taxi"]
    obligations=place_obligations(req,branch)
    mandatory={"attraction":[], "meal":[]}
    for (kind,name),time_req in obligations.items():
        row=req.row(name,req.attractions if kind=="attraction" else req.restaurants)
        if row is None:
            return None
        mandatory[kind].append((row.to_dict(),time_req))
    pools={
        "attraction":nearby_rows(req.attractions,hotel,values("attraction_not"),set(values("attraction_type_not")),
                                 bool(values("free_attractions"))),
        "meal":nearby_rows(req.restaurants,hotel,{v for ns in values("restaurant_not") for v in ns},
                           {normalized(v) for ns in values("cuisine_not") for v in ns})}
    done=set()
    spent={"transport":0,"dining":0,"sightseeing":0}
    itinerary=[]
    def choose(start,dest,now,available,latest):
        check_time()
        options=book.options(start,dest,now,allowed)
        if values("taxi_above") and start!=dest:
            from geopy.distance import geodesic
            p=req.env.poi.search(req.city,start)
            z=req.env.poi.search(req.city,dest)
            if geodesic(p,z).km>min(values("taxi_above")):
                options=[r for r in options if r[0] and r[0][0]["mode"]=="taxi"]
        options=[r for r in options if r[2]<=available and r[1]<=latest]
        if not options:
            return None
        # Reserve fare across future transfers on budgeted trips.
        money_weight=.025 if bounded_transport else .001
        return min(options,key=lambda r:burden(r)+money_weight*r[2])

    for day in range(days):
        first,last=day==0,day==days-1
        acts=[deepcopy(go)] if first else []
        now=mins(go["end_time"]) if first else 420
        here=go["end"] if first else hotel["name"]
        endplace=back["start"] if last else hotel["name"]
        deadline=mins(back["start_time"]) if last else 1438
        if not first:
            acts.append(dict(type="breakfast",position=here,price=0,cost=0,start_time="07:00",end_time="07:30",transports=[]))
            now=450
        for slot in ("attraction","lunch","attraction","attraction","dinner","attraction"):
            check_time()
            family="attraction" if slot=="attraction" else "meal"
            sector="sightseeing" if slot=="attraction" else "dining"
            low,high=MEAL_WINDOWS.get(slot,(480,1300))
            if now>=min(high,deadline):
                continue
            needed=[(r,t) for r,t in mandatory[family] if r["name"] not in done]
            current=req.env.poi.search(req.city,here)
            neighbors=[r for r in pools[family] if r["name"] not in done]
            if isinstance(current,tuple):
                neighbors.sort(key=lambda r: ((r["lat"]-current[0])**2+(r["lon"]-current[1])**2)**.5+
                               .25*((r["lat"]-hotel["lat"])**2+(r["lon"]-hotel["lon"])**2)**.5)
            optional=[(r,{}) for r in neighbors]
            # Nearby same-station pairs may have no metro service; also sample the surrounding area.
            optional=optional[:12]+optional[12:80:4]
            chosen=None
            access_rank=None
            compared=0
            required_names={r["name"] for r,_ in needed}
            for row,times in needed+optional:
                name=row["name"]
                charge=cents(float(row["price"])*n)
                if spent[sector]+charge>limits.get(sector,float("inf")):
                    continue
                free_money=total_cap-used_cents-charge
                allowance=min(limits.get("transport",float("inf"))-spent["transport"],free_money)
                if allowance<0:
                    continue
                edge=choose(here,name,now,allowance,min(high,deadline))
                if not edge:
                    continue
                duration=times.get("duration_min",max(30,ceil(60*float(row["recommendmintime"]))) if slot=="attraction" else 45)
                opening,closing=mins(row["opentime"]),mins(row["endtime"])
                if closing<=opening:
                    closing+=1440
                begin=max(low,opening,edge[1],mins(times.get("leave_min","00:00"))-duration)
                finish=begin+duration
                if begin>mins(times.get("arrive_by","24:00")) or finish>min(high,closing,deadline,mins(times.get("leave_max","24:00"))):
                    continue
                home=choose(name,endplace,finish,allowance-edge[2],deadline)
                if not home:
                    continue
                choice=(row,edge,begin,finish,charge)
                if name in required_names or not (minimize_access or bounded_transport):
                    chosen=choice
                    break
                # Catalogue proximity cannot predict station access. Compare the actual
                # incoming and onward chains before selecting an optional visit.
                longest=max((leg["distance"] for route in (edge,home) for leg in route[0]
                             if leg["mode"]=="walk"),default=0)
                rank=(max(0,longest-.65),burden(edge)+.25*burden(home),charge,name)
                if access_rank is None or rank<access_rank:
                    access_rank,chosen=rank,choice
                compared+=1
                if compared>=(8 if minimize_access else 4) or longest<=.55:
                    break
            if chosen is None:
                continue
            row,edge,begin,now,charge=chosen
            here=row["name"]
            acts.append(dict(type=slot,position=here,price=float(row["price"]),cost=charge/100,
                             start_time=clock(begin),end_time=clock(now),transports=edge[0]))
            if slot=="attraction":
                acts[-1]["tickets"]=n
            done.add(here)
            spent[sector]+=charge
            spent["transport"]+=edge[2]
            used_cents+=charge+edge[2]
        final=choose(here,endplace,now,min(limits.get("transport",float("inf"))-spent["transport"],total_cap-used_cents),deadline)
        if not final:
            return None
        if last:
            acts.append(dict(back,transports=final[0]))
        else:
            acts.append(dict(type="accommodation",position=endplace,room_type=int(hotel["numbed"]),rooms=rooms,
                             price=float(hotel["price"]),cost=hotelcost,start_time=clock(final[1]),end_time="24:00",transports=final[0]))
        used_cents+=final[2]
        spent["transport"]+=final[2]
        itinerary.append(dict(day=day+1,activities=acts))
    return dict(people_number=n,start_city=q["start_city"],target_city=q["target_city"],itinerary=itinerary)


def compact_plans(q, req, idx, book, check_time):
    branch=req.branches[idx]
    limits=amounts(branch)
    seen=set()
    for economy in (False, True):
        check_time()
        go,back=(services(q,req.env,branch["nodes"],out,economy) for out in (True,False))
        if not go or not back:
            continue
        key=(go.get("TrainID",go.get("FlightID")),back.get("TrainID",back.get("FlightID")))
        if key in seen:
            continue
        seen.add(key)
        anchor=req.env.poi.search(req.city,go["end"])
        for hotel in lodging(req,branch,anchor,limits,cents(go["cost"])+cents(back["cost"])):
            candidate=build(q,req,idx,hotel,go,back,book,check_time)
            if candidate:
                yield candidate
