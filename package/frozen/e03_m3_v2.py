"""Offline E03 entry. Each replacement is checked against the public environment and the visible request."""
import argparse
from functools import partial
import json
import os
from pathlib import Path
import sys
import time
from unittest.mock import patch

if __name__ == "__main__":
    sys.path[:0] = [str(Path(__file__).parent), os.getcwd()]

import e03_m2_final as replay
from chinatravel.agent.utils import decode_numpy_dict
from e03_m2 import environment_issues
from e03_m2_search import Round2E03
from e03_m3_ir import Requirements as OldRequirements
from e03_m3_repair import RepairDeadline, repair
from e03_m3_v2_ir import Requirements
from e03_m3_v2_places import compact_plans
from e03_m3_v2_routes import RouteBook, quality, reroute, walk_stats
from e03_meal_replay import NoModel
from model_methods import save_json


class CurrentSearch(Round2E03):
    def __init__(self, *args, requirements, **kwargs):
        super().__init__(*args, **kwargs)
        self.req = requirements

    def search(self, q, cap, env):
        start = time.monotonic()
        end = start + cap - .15
        req = self.req
        book = RouteBook(q, env)
        best = old_best = None
        best_rank = old_rank = None
        best_source = None
        examined = 0
        errors = []
        cutoff = end

        def check():
            if time.monotonic() >= cutoff:
                raise RepairDeadline()

        def consider(candidate, source):
            nonlocal best, old_best, best_source, best_rank, old_rank, examined
            if not candidate:
                return
            check()
            candidate = decode_numpy_dict(candidate)
            result = req.evaluate(candidate)
            examined += 1
            if result["status"] != "PASS":
                return
            m = walk_stats(candidate)
            total = result["ledger_cents"]["total"]
            passed_branches = [req.branches[i] for i,b in enumerate(result["branches"]) if b["status"]=="PASS"]
            minimize_access = all("walk" in req.nodes(b,"mode_not") for b in passed_branches)
            access_cost = .7*max(0,m["max_leg"]-.8) if minimize_access else 0
            rank = (quality(m)-access_cost, -m["max_day"], -total)
            reference = (m["visits"]+m["meals"], -total)
            if (best_rank is None or rank>best_rank or reference>old_rank) and not environment_issues(q,candidate,self.validator):
                if best_rank is None or rank>best_rank:
                    best,best_rank,best_source = candidate,rank,source
                if old_rank is None or reference>old_rank:
                    old_best,old_rank = candidate,reference

        def nearby():
            for idx in req.repairs:
                try:
                    for c in compact_plans(q,req,idx,book,check):
                        consider(c,"nearby_branch")
                        consider(reroute(c,req,idx,book,check),"nearby_with_trip_fare_allocation")
                except (ValueError, KeyError, TypeError, IndexError) as error:
                    errors.append(f"{type(error).__name__}: {error}")

        kinds = {n["kind"] for b in req.branches for n in b["nodes"]}
        direct = not req.ir.disjunctive and bool(
            kinds & {"outbound_mode","return_mode","beds"} or {"hotel_names","mode_not"} <= kinds)
        if direct:
            cutoff = min(end, start+min(10, cap*.12))
            try:
                nearby()
            except RepairDeadline:
                pass
        cutoff = end
        if best is not None and direct:
            legacy = None
            status = dict(stop="bound_requirements_satisfied",search_nodes=0,timed_out=False,
                          final_environment_pass=True,final_environment_checks={})
        else:
            original_req = OldRequirements(q, env)
            reserve = min(24., cap*.22)
            first_round = min(8., cap/10) if original_req.repairs else 0.
            legacy, status = super().search(q,max(.01,end-time.monotonic()-reserve-first_round),env)
            status["legacy_stop"] = status["stop"]
            status["legacy_slice_timed_out"] = status["timed_out"]
            first = None
            try:
                consider(legacy, "current_search")
                if original_req.repairs and original_req.evaluate(legacy)["status"] != "PASS":
                    found, trace = repair(q,env,self.validator,original_req,legacy,
                                          min(end,time.monotonic()+first_round))
                    status["first_round_repair"]=trace
                    if found:
                        first, tag = found
                        consider(first,tag)
                for c in (legacy,first):
                    if c:
                        for idx in req.repairs:
                            consider(reroute(c,req,idx,book,check),"same_activities_new_modes")
                metric = walk_stats(best) if best else None
                if metric is None or metric["max_leg"]>5 or sum(metric["preference"])<2.4:
                    nearby()
            except RepairDeadline:
                pass
            except (KeyError, ValueError, TypeError, IndexError) as error:
                errors.append(f"{type(error).__name__}: {error}")
        selected = best or legacy
        if best is not None:
            passed = self.clauses.evaluate(best,protect_plan=True)
            status.update(stop="bound_requirements_satisfied", selected_source=best_source,
                          final_environment_pass=True,final_environment_checks={},timed_out=False,
                          generated_clause_passes=passed,all_generated_clauses_satisfied=self.clauses.ready and all(passed),
                          unsatisfied_generated_clauses=[i for i,v in enumerate(passed) if v is False])
        status.update(search_seconds=time.monotonic()-start,search_limit_seconds=cap,
                      candidate_checks=examined, candidate_errors=errors[:4],
                      same_pool_quality_on=walk_stats(best) if best else None,
                      same_pool_quality_off=walk_stats(old_best) if old_best else None)
        return selected,status


class Replay(replay.Replay):
    def __call__(self, query, model, env, work, search_seconds=300):
        req=Requirements(query,env)
        with patch.object(replay,"Round2E03",partial(CurrentSearch,requirements=req)):
            plan=super().__call__(query,model,env,work,search_seconds)
        verdict=req.evaluate(plan)
        save_json(work/"semantic-check"/f"{query['uid']}.json",
                  dict(ir=req.ir.as_json(),result=verdict,conclusion=verdict["status"]))
        return plan


if __name__ == "__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("--split",required=True)
    split=parser.parse_args().split
    work=Path(os.environ["TPC_BATCH_DIR"])
    config=json.loads((work/"job.json").read_text("utf-8"))
    import worker
    worker.Model=NoModel
    worker.nesy=Replay(config,float(os.environ["TPC_E03_DEADLINE"]))
    worker.entry(work,"E03",split)
