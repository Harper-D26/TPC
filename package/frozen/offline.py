"""Frozen engineering control D00. Uses visible trip metadata and the English WorldEnv only."""
from math import ceil


def mins(clock):
    h, m = map(int, clock.split(":"))
    return 60 * h + m


def clock(m):
    return f"{m // 60:02}:{m % 60:02}"


def transport(env, city, origin, dest, when, people):
    if origin == dest:
        return [], when
    legs = env.transportation.goto(city, origin, dest, clock(when), "taxi")
    for leg in legs:
        leg["price"] = leg["cost"]
        leg["cars"] = ceil(people / 4)
        leg["cost"] = round(leg["price"] * leg["cars"], 2)
    return legs, mins(legs[-1]["end_time"])


def route(env, a, b, people, outbound):
    candidates = []
    for mode, key in (("train", "TrainID"), ("airplane", "FlightID")):
        try:
            data = env.intercitytransport.select(a, b, mode).to_dict("records")
        except TypeError:
            continue  # The official train tool returns None for some city pairs.
        for r in data:
            start, end = mins(r["BeginTime"]), mins(r["EndTime"])
            if end <= start or end >= 24 * 60:
                continue
            if isinstance(env.poi.search(b if outbound else a, r["To" if outbound else "From"]), str):
                continue
            penalty = max(0, end - 15*60) if outbound else max(0, 17*60 - start)
            candidates.append(((penalty, r["Cost"], end if outbound else -start),
                dict(type=mode, start=r["From"], end=r["To"], price=r["Cost"],
                     cost=r["Cost"] * people, tickets=people, start_time=r["BeginTime"],
                     end_time=r["EndTime"], transports=[], **{key: r[key]})))
    if not candidates:
        raise ValueError("no same-day grounded intercity option")
    return min(candidates, key=lambda x: x[0])[1]


def solve(q, env):
    people, days, a, city = (q[k] for k in ("people_number","days","start_city","target_city"))
    go = route(env, a, city, people, True)
    back = route(env, city, a, people, False)
    hotels = env.accommodations.select(city, "price", lambda p: p > 0).copy()
    hotels["total"] = hotels.apply(lambda r: r.price * ceil(people / r.numbed), axis=1)
    hotel = hotels.sort_values(["total","name"]).iloc[0]
    beds = int(hotel.numbed)
    rooms = ceil(people / beds)
    name = hotel["name"]
    attractions = env.attractions.select(city, "price", lambda p: p >= 0).sort_values(["price","name"])
    seen = set()
    itinerary = []
    for d in range(1, days + 1):
        acts = []
        if d == 1:
            acts.append(go)
            location, now = go["end"], mins(go["end_time"])
        else:
            location, now = name, 7 * 60
            if d < days or mins(back["start_time"]) >= 10*60:
                acts.append(dict(type="breakfast", position=name, start_time="07:00", end_time="07:30",
                                 price=0, cost=0, transports=[]))
                now += 30
        destination = back["start"] if d == days else name
        latest = mins(back["start_time"]) if d == days else 23*60+50
        # One grounded visit per day, with a look-ahead for the terminal or hotel.
        for r in attractions.head(16).to_dict("records"):
            poi = r["name"]
            if poi in seen or not isinstance(env.poi.search(city, poi), tuple):
                continue
            legs, reached = transport(env, city, location, poi, now, people)
            start = max(mins(r["opentime"]), reached, 8*60)
            end = start + max(30, ceil(60 * float(r["recommendmintime"])))
            if end > min(latest, mins(r["endtime"])) or reached < now:
                continue
            _, onward = transport(env, city, poi, destination, end, people)
            if not end <= onward <= latest:
                continue
            price = float(r["price"])
            acts.append(dict(type="attraction", position=poi, start_time=clock(start), end_time=clock(end),
                             price=price, tickets=people, cost=price*people, transports=legs))
            seen.add(poi)
            location, now = poi, end
            break
        legs, arrival = transport(env, city, location, destination, now, people)
        if d < days:
            acts.append(dict(type="accommodation", position=name, start_time=clock(arrival),
                             end_time="24:00", price=float(hotel.price), cost=float(hotel.price)*rooms,
                             room_type=beds, rooms=rooms, transports=legs))
        else:
            back["transports"] = legs
            acts.append(back)
        itinerary.append(dict(day=d, activities=acts))
    return dict(people_number=people, start_city=a, target_city=city, itinerary=itinerary)
