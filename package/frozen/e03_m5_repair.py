"""Repair E03's unknown-branch path within the frozen per-case prefix budget."""
import argparse
from collections import Counter
from copy import deepcopy
from functools import partial
import json
import os
from pathlib import Path
import sys
import time
from unittest.mock import patch

if __name__ == "__main__":
    sys.path[:0] = [str(Path(__file__).parent), os.getcwd()]

from chinatravel.agent.utils import decode_numpy_dict
from e03_m2 import environment_issues
from e03_m2_search import Round2E03
from e03_m3_close_worker import hashed
from e03_m3_repair import RepairDeadline
from e03_m3_v2_places import compact_plans
from e03_m3_v2_routes import RouteBook, reroute, walk_stats, quality
import e03_m4 as prefix
from e03_m4_round2 import Release
from e03_m4_search import ReviewedSearch, round_robin
from e03_m5_evidence import Evidence
from e03_meal_replay import NoModel


BRANCH_CAPACITY = 3


def evidence_sets(checks):
    return (frozenset(i for i,n in enumerate(checks) if n["passed"] is True),
            frozenset(i for i,n in enumerate(checks) if n["passed"] is False))


def dominates(left, right):
    return left != right and left[0] >= right[0] and left[1] <= right[1]


def signatures(verdict):
    return [evidence_sets(verdict["outside_groups"] + b["checks"]) for b in verdict["branches"]]


def invariant_unknown(bank):
    # Evidence.branches includes the common requirements in every alternative.
    branches = bank.req.branches
    return (bank.seed is not None and bank.seed["status"] == "UNRESOLVED"
            and bool(branches)
            and all(branch["unsupported"] and not branch["nodes"] for branch in branches))


class CandidateBank:
    def __init__(self, query, evidence, validator, cache, started, deadline):
        self.query, self.req, self.validator, self.cache = query, evidence, validator, cache
        self.started, self.deadline = started, deadline
        self.seen = set()
        self.fronts = [[] for b in evidence.branches]
        self.seed = self.full = self.selected = None
        self.counters, self.sources = Counter(), Counter()
        self.events = []
        self.first_valid = self.first_full = None
        self.shadow_passes = 0

    def offer(self, plan, source):
        if not plan:
            return
        plan = decode_numpy_dict(plan)
        key = hashed(plan)
        self.counters["offers"] += 1
        self.sources[source] += 1
        if key in self.seen:
            return
        self.seen.add(key)
        if time.monotonic() >= self.deadline:
            self.counters["late"] += 1
            return
        v = self.req.evaluate(plan)
        masks = signatures(v)
        full = v["status"] == "PASS"
        eligible = [i for i,mask in enumerate(masks)
                    if not any(old["masks"][i] == mask or dominates(old["masks"][i],mask) for old in self.fronts[i])]
        if self.seed is not None and not full and not eligible:
            self.counters["same_or_dominated_evidence"] += 1
            return
        issues = environment_issues(self.query,plan,self.validator)
        if issues:
            self.counters["environment_rejected"] += 1
            return
        cache_bits = self.cache.evaluate(plan,protect_plan=True) if self.cache is not None else []
        preference = quality(walk_stats(plan))
        elapsed = time.monotonic() - self.started
        if self.started + elapsed >= self.deadline:
            self.counters["late"] += 1
            return
        item = dict(key=key,plan=deepcopy(plan),masks=masks,status=v["status"],source=source,
                    time=elapsed,cache_hits=sum(x is True for x in cache_bits),quality=preference)
        self.counters["validated"] += 1
        old_selected = self.selected
        if self.seed is None:
            self.seed = self.selected = item
            self.first_valid = elapsed
        if full:
            if self.full is None or preference > self.full["quality"]:
                self.full = item
            if self.first_full is None:
                self.first_full = elapsed
        for i in eligible:
            front = self.fronts[i]
            front[:] = [old for old in front if not dominates(masks[i],old["masks"][i])]
            if len(front) < BRANCH_CAPACITY:
                front.append(item)
            else:
                self.counters["branch_capacity"] += 1
        if self.full:
            self.selected = self.full
        else:
            # A switch requires new public evidence on a live branch. Unknown/cache-only
            # gains never replace the protected seed or remove an incumbent's confirmed facts.
            improved = []
            for i,front in enumerate(self.fronts):
                for candidate in front:
                    if dominates(candidate["masks"][i],self.selected["masks"][i]):
                        improved.append((len(candidate["masks"][i][0]), -len(candidate["masks"][i][1]),
                                         candidate["cache_hits"], candidate["quality"],candidate["key"],candidate))
            if improved:
                self.selected = max(improved,key=lambda row:row[:-1])[-1]
        self.events.append(dict(hash=key,source=source,seconds=elapsed,status=v["status"],
                                branches=[dict(yes=sorted(y),no=sorted(n)) for y,n in masks],
                                cache_passes=item["cache_hits"],selected=self.selected["key"],
                                changed=self.selected is not old_selected))

    def report(self):
        return dict(unique=len(self.seen),counts=dict(self.counters),sources=dict(self.sources),
                    first_environment=self.first_valid,first_text=self.first_full,
                    seed=self.seed["key"] if self.seed else None,
                    selected=self.selected["key"] if self.selected else None,
                    selected_status=self.selected["status"] if self.selected else None,
                    branch_fronts=[[v["key"] for v in b] for b in self.fronts],events=self.events)


class CachedProposals(Round2E03):
    def __init__(self, *args, bank, **kwargs):
        super().__init__(*args, **kwargs)
        self.bank = bank

    def consider(self, query, plan, source):
        _, candidate = super().consider(query,plan,source)
        self.bank.offer(candidate, "cached_"+source)
        return self.bank.full is not None, candidate


def branch_proposals(q, req, book, check):
    def stream(i):
        for candidate in compact_plans(q,req,i,book,check):
            yield "public_branch",candidate
            check()
            trial = reroute(candidate,req,i,book,check)
            if trial:
                yield "public_route",trial
    yield from round_robin(stream(i) for i in req.repairs)


class RepairSearch(ReviewedSearch):
    def __init__(self, clauses, validator, *, reviewed, trace, adaptive=False, **kwargs):
        super().__init__(clauses,validator,reviewed=reviewed,trace=trace,adaptive=adaptive,**kwargs)
        self.cache_agent = partial(CachedProposals,clauses,validator,**kwargs)

    def search(self, query, cap, env):
        if self.reviewed.repairs:
            return super().search(query,cap,env)
        started = time.monotonic()
        end = started + cap - .25
        seed, status = super().search(query,cap,env)
        if not seed or time.monotonic() >= end:
            return seed,status
        public = Evidence(self.reviewed)
        bank = CandidateBank(query,public,self.validator,self.archived_clauses,self.trace.started,end)
        bank.offer(seed,"r2_seed")
        no_progress_possible = invariant_unknown(bank)
        view = public.proposal_view()
        local_end = min(end,time.monotonic()+min(16.,cap*.15))
        def check():
            if time.monotonic() >= local_end:
                raise RepairDeadline()
        cache_status = None
        local_cut = False
        errors = []
        if not no_progress_possible and bank.full is None and view.repairs:
            book = RouteBook(query,env)
            try:
                for source,candidate in branch_proposals(query,view,book,check):
                    check()
                    bank.offer(candidate,source)
                    if bank.full is not None:
                        break
            except RepairDeadline:
                local_cut = True
            except (KeyError,ValueError,TypeError,IndexError) as exc:
                errors.append(f"{type(exc).__name__}: {exc}")
        if not no_progress_possible and bank.full is None and self.archived_clauses.ready and end-time.monotonic() > .5:
            agent = self.cache_agent(bank=bank)
            remaining = end-time.monotonic()-.15
            if remaining > .25:
                _, cache_status = agent.search(query,remaining,env)
        chosen = bank.selected
        selected = chosen["plan"] if chosen else seed
        receipt = bank.report()
        receipt.update(ir=public.ir.as_json(),local_cutoff=local_cut,errors=errors,
                       original_ready=False,cache_ready=self.archived_clauses.ready,
                       cache_search=cache_status,original_stop=status["stop"],
                       invariant_unknown=no_progress_possible)
        timed_out = bool(cache_status and cache_status.get("timed_out")) or time.monotonic() >= end
        status.update(e08=receipt,stop="deadline_with_incumbent" if timed_out else
                      "evidence_invariant" if no_progress_possible else
                      "text_verified" if bank.full else "proposal_pool_exhausted",
                      timed_out=timed_out,selected_source=chosen["source"] if chosen else "basic_itinerary",
                      search_seconds=time.monotonic()-started,search_limit_seconds=cap,
                      final_environment_pass=True,search_nodes=(cache_status or {}).get("search_nodes",0),
                      completed_search_candidates=(cache_status or {}).get("completed_search_candidates",0))
        return selected,status


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--split", required=True)
    split = parser.parse_args().split
    work = Path(os.environ["TPC_BATCH_DIR"])
    job = json.loads((work/"job.json").read_text("utf-8"))
    import worker
    worker.Model = NoModel
    import e03_m4_round2 as layout_entry
    from e03_m5_gain import gain_first_search
    entry = Release if "replay_constraints" in job else layout_entry.LocalReplay
    worker.nesy = entry(job,float(os.environ["TPC_E03_DEADLINE"]))
    layout_search = gain_first_search if job["preference_arm"] == "C" else layout_entry.search
    with patch.object(prefix,"ReviewedSearch",RepairSearch), patch.object(layout_entry,"search",layout_search):
        worker.entry(work,"E03",split)
