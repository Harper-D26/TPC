"""E03 pre-search review, bounded candidate expansion and feasibility trace."""
from collections import Counter, deque
from copy import copy
from itertools import product
from types import SimpleNamespace
from unittest.mock import patch
import time

from chinatravel.agent.utils import decode_numpy_dict
import e03_m3_v2 as engine
from e03_m2 import environment_issues
from e03_m3_close_worker import TypedClauses, hashed, rank
from e03_m3_repair import RepairDeadline, amounts
from e03_m3_v2_places import build, lodging, services
from e03_m3_v2_routes import RouteBook, reroute, walk_stats


def search_state(has_solution, reached_deadline):
    if reached_deadline:
        return "deadline_with_solution" if has_solution else "deadline_without_solution"
    return "feasible" if has_solution else "scheduled_candidates_exhausted"


def round_robin(iterators):
    active = deque(iter(i) for i in iterators)
    while active:
        stream = active.popleft()
        try:
            value = next(stream)
        except StopIteration:
            continue
        yield value
        active.append(stream)


def ranked_services(query, env, nodes, outbound, economy, width, check):
    excluded = set()
    def select(origin, destination, mode):
        frame = env.intercitytransport.select(origin, destination, mode)
        key = "FlightID" if mode == "airplane" else "TrainID"
        if frame is None or frame.empty:
            return frame
        return frame[~frame[key].isin(excluded)]
    view = SimpleNamespace(poi=env.poi, intercitytransport=SimpleNamespace(select=select))
    for _ in range(width):
        check()
        act = services(query, view, nodes, outbound, economy)
        if act is None:
            break
        excluded.add(act.get("TrainID", act.get("FlightID")))
        yield act


def ranked_hotels(req, branch, anchor, limits, fixed, width, check):
    view = copy(req)
    for _ in range(width):
        check()
        rows = lodging(view, branch, anchor, limits, fixed)
        if not rows:
            break
        yield from rows
        view.hotels = view.hotels[~view.hotels.name.isin([r["name"] for r in rows])]


def extra_plans(query, req, index, book, check, width, seen, prefer_service):
    branch = req.branches[index]
    limits = amounts(branch)
    for economy in (False, True):
        go, back = [list(ranked_services(query, req.env, branch["nodes"], out, economy, width, check))
                    for out in (True, False)]
        pairs = sorted(product(range(len(go)), range(len(back))), key=lambda p:(max(p), sum(p), p))
        # Expand one axis first. Joint changes follow if neither axis suffices.
        for stage in (("service","hotel","joint") if prefer_service else ("hotel","service","joint")):
            for i, j in pairs:
                if stage == "hotel" and (i or j) or stage == "service" and not (i or j):
                    continue
                a, b = go[i], back[j]
                anchor = req.env.poi.search(req.city, a["end"])
                cost = round(a["cost"]*100) + round(b["cost"]*100)
                hotels = ranked_hotels(req, branch, anchor, limits, cost, width if stage!="service" else 1, check)
                for hotel in hotels:
                    check()
                    key = (index, a.get("TrainID", a.get("FlightID")), b.get("TrainID", b.get("FlightID")), hotel["name"])
                    if key in seen:
                        continue
                    seen.add(key)
                    plan = build(query, req, index, hotel, a, b, book, check)
                    yield index, plan


class Candidates:
    def __init__(self, query, req, validator, started):
        self.query, self.req, self.validator, self.started = query, req, validator, started
        self.rows, self.failures = {}, Counter()
        self.best, self.best_rank, self.first = None, None, None
        self.first_source, self.first_hash = None, None
        self.calls = 0

    def confirmed(self, plan, source):
        if self.first is None:
            self.first = time.monotonic() - self.started
            self.first_source, self.first_hash = source, hashed(plan)

    def offer(self, plan, source):
        plan = decode_numpy_dict(plan)
        key = hashed(plan)
        self.calls += 1
        if key in self.rows:
            return self.rows[key]["verdict"]
        verdict = self.req.evaluate(plan)
        issues = None
        if verdict["status"] == "PASS":
            issues = environment_issues(self.query, plan, self.validator)
            if not issues:
                self.confirmed(plan,source)
                value = rank(self.req, verdict, walk_stats(plan))
                if self.best_rank is None or value > self.best_rank:
                    self.best, self.best_rank = plan, value
        else:
            for branch in verdict["branches"]:
                self.failures.update(n["kind"] for n in branch["checks"] if n["passed"] is not True)
        self.rows[key] = dict(source=source, seconds=time.monotonic()-self.started,
                              verdict=verdict, environment_issues=issues)
        return verdict

    def summary(self):
        return dict(first_feasible_seconds=self.first, first_feasible_source=self.first_source,
                    first_feasible_hash=self.first_hash, unique_candidates=len(self.rows), offers=self.calls,
                    conflicts=dict(self.failures), candidates=[
                        dict(hash=k, source=v["source"], seconds=v["seconds"], text=v["verdict"]["status"],
                             environment=None if v["environment_issues"] is None else not v["environment_issues"])
                        for k,v in self.rows.items()])


class ReviewedSearch(engine.CurrentSearch):
    def __init__(self, clauses, validator, *, reviewed, trace, adaptive=False, **kwargs):
        # Archived programs can name places for the legacy scheduling heuristic.
        # Every actual constraint verdict, including partial-plan reranking, uses the reviewed tree.
        typed = TypedClauses(reviewed)
        self.archived_clauses = clauses
        self.trace, self.reviewed, self.adaptive = trace, reviewed, adaptive
        super().__init__(typed, validator, requirements=copy(reviewed), **kwargs)

    def consider(self, query, plan, source):
        passed, candidate = super().consider(query,plan,source)
        if passed:
            self.trace.confirmed(candidate,"legacy_"+source)
        return passed,candidate

    def search(self, query, cap, env):
        start = time.monotonic()
        end = start + cap - .25
        trace = self.trace
        def check():
            if time.monotonic() >= end:
                raise RepairDeadline()
        import e03_m2_search as previous
        original_places = previous.required_places
        def places(q, world, typed):
            suggested = original_places(q, world, typed)
            if suggested or self.archived_clauses is None:
                return suggested
            # Use archived names only if supported by positive obligations in a single reviewed branch.
            requested = set()
            if len(self.reviewed.branches) == 1:
                for node in self.reviewed.branches[0]["nodes"]:
                    kind, v = node["kind"], node["value"]
                    if kind == "attraction_name": requested.add(v)
                    if kind == "restaurant_any" and len(v)==1: requested.update(v)
                    if kind in ("duration_min","arrive_by"): requested.add(v["name"])
            if requested:
                archived = original_places(q, world, self.archived_clauses)
                if archived and all(p.name in requested for p in archived):
                    return archived
            return []
        fixed_budget = cap/2 if self.adaptive else cap
        with patch.object(self.req, "evaluate", lambda p:trace.offer(p,"fixed")), \
             patch.object(engine, "OldRequirements", lambda q,e:self.reviewed), \
             patch.object(previous, "TripRequirements", lambda q,e:self.reviewed), \
             patch.object(previous, "required_places", places):
            plan, status = super().search(query, fixed_budget, env)
        if plan:
            trace.offer(plan,"fixed_return")
        widths, skeletons = [], set()
        cutoff = time.monotonic() >= end
        if self.adaptive and trace.best is None and not cutoff:
            book = RouteBook(query, env)
            prefer_service = any(k in trace.failures for k in ("outbound_mode","return_mode","direction_not","arrive_by"))
            try:
                for width in (2, 4):
                    widths.append(width)
                    streams = [extra_plans(query,self.reviewed,i,book,check,width,skeletons,prefer_service)
                               for i in self.reviewed.repairs]
                    for idx, candidate in round_robin(streams):
                        check()
                        if candidate:
                            trace.offer(candidate,"expanded_skeleton")
                            if trace.best is None:
                                adjusted = reroute(candidate,self.reviewed,idx,book,check)
                                if adjusted: trace.offer(adjusted,"expanded_route")
                            if trace.best is not None: break
                    if trace.best is not None: break
            except RepairDeadline:
                cutoff = True
        selected = trace.best if trace.best is not None else plan
        status.update(search_seconds=time.monotonic()-start,search_limit_seconds=cap,
                      m4_state=search_state(trace.best is not None,cutoff or time.monotonic()>=end),
                      expanded_widths=widths,expanded_skeletons=len(skeletons),review_sha256=hashed(self.reviewed.ir.as_json()))
        if trace.best is not None:
            status.update(selected_source="reviewed_candidate",final_environment_pass=True)
        return selected, status
