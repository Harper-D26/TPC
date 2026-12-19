"""Offline E03 worker for M4. Pressure replay and release use the same reviewed search."""
import argparse
import json
import os
from pathlib import Path
import sys
import time
from unittest.mock import patch

if __name__=="__main__":
    sys.path[:0]=[str(Path(__file__).parent),os.getcwd()]

from chinatravel.symbol_verification.concept_func import set_concept_func_lang
import e03_m2_final as release
from e03_m2 import environment, environment_issues
from e03_m2_local import itinerary_validator
from e03_m3_close_ir import read, reconcile
from e03_m3_close_worker import hashed, search_query
from e03_m3_v2_ir import Requirements
from e03_m4_search import Candidates, ReviewedSearch
from e03_m4_transport import variants
from e03_meal_replay import NoModel
from model_methods import save_json


class Run:
    def __init__(self, job, batch_deadline):
        self.job = job
        self.deadline = batch_deadline
        self.replay = release.Replay(job,batch_deadline) if "replay_constraints" in job else None

    def __call__(self, q, model, env, work, search_seconds=300):
        started = time.monotonic()
        uid = q["uid"]
        save_json(work/"active-case.json",dict(uid=uid,started=time.time()))
        environment._set_tool_lang("en")
        set_concept_func_lang("en")
        validator = itinerary_validator()
        public = Requirements(q,env)
        req = public
        trace_input = dict(kind="release",reviewed_before_search=True)
        if self.replay is None:
            item = self.job["items"][uid]
            arm = self.job["arm"]
            if arm in ("A","B"):
                source = json.loads((work/"answers"/(uid+".json")).read_text("utf-8"))
                assert hashed(source)==item["answer_hash"]
                raw,_ = read(q,env,arm,source["content"])
                req,changes = reconcile(raw,public)
                trace_input.update(kind=arm,answer_hash=item["answer_hash"],original_ir=raw.ir.as_json(),edits=changes)
            cap = item["cap"]
            adaptive = self.job["adaptive"]
        else:
            item = self.job["replay_constraints"][uid]
            cap = item["search_seconds"] if item else None
            adaptive = self.job.get("adaptive",False)
        deadline = min(self.deadline-2,started+(cap if cap is not None else release.FALLBACK_SECONDS))
        trace = Candidates(q,req,validator,started)
        settings = dict(reviewed=req,trace=trace,adaptive=adaptive)
        if self.replay is not None:
            # Keep the configured ceiling in the normal replay ledger. Reserve time
            # within that ceiling for route comparison, final checks and writing.
            def make_agent(clauses,valid,**kwargs):
                agent = ReviewedSearch(clauses,valid,**settings,**kwargs)
                original_search = agent.search
                def bounded(query,upper,world):
                    remaining = min(upper,deadline-time.monotonic()-min(7,upper*.07))
                    if remaining<=.25: raise TimeoutError("insufficient case budget")
                    chosen, result = original_search(query,remaining,world)
                    result["m4_solver_budget"]=remaining
                    result["search_limit_seconds"]=upper
                    return chosen,result
                agent.search=bounded
                return agent
            with patch.object(release,"Round2E03",make_agent):
                plan = self.replay(q,model,env,work)
            status=json.loads((work/"e03-status"/(uid+".json")).read_text("utf-8"))
        elif cap is None:
            plan,status = release.fallback(q,env,deadline,"missing_cached_constraints")
        else:
            search_q=search_query(q,req)
            agent=ReviewedSearch(None,validator,env=env,backbone_llm=model,lang="en",cache_dir=str(work/"cache"),
                     log_dir=str(work/"logs"),debug=False,early_stop=True,schedule_required=True,**settings)
            # Match the two setup charges and final-check reserve of the M3 pressure harness.
            remaining=deadline-time.monotonic()-min(7,cap*.07)-(time.monotonic()-started)
            plan,status=agent.search(search_q,max(.01,remaining),env)
            if not plan:
                plan,local=release.fallback(q,env,deadline,"no_valid_search_candidate")
                status["fallback"]=local
        if plan:
            trace.offer(plan,"returned_local" if cap is None else "returned")
        result=public.evaluate(plan) if plan else {"status":"FAIL"}
        valid=bool(plan) and not environment_issues(q,plan,validator)
        if not valid and time.monotonic()<deadline:
            plan,local=release.fallback(q,env,deadline,"final_environment_failed")
            status["fallback"]=local
            valid=bool(plan) and not environment_issues(q,plan,validator)
            result=public.evaluate(plan) if plan else {"status":"FAIL"}
            if valid: trace.offer(plan,"environment_fallback")
        if not valid: plan={}
        transport={}
        if self.replay is not None:
            save_json(work/"plans"/"off"/(uid+".json"),plan)
            for mode,(trial,record) in variants(q,plan,env,public,validator,deadline-.3).items():
                save_json(work/"plans"/mode/(uid+".json"),trial)
                transport[mode]=record
                if mode=="safe": selected=trial
            plan=selected
        info=dict(uid=uid,search_cap=cap,adaptive=adaptive,input=trace_input,reviewed_ir=req.ir.as_json(),
                  review_hash=hashed(req.ir.as_json()),public_ir=public.ir.as_json(),off_text=result,
                  text=public.evaluate(plan) if plan else {"status":"FAIL"},environment=valid,trace=trace.summary(),
                  status=status,transport=transport,seconds=time.monotonic()-started)
        save_json(work/"m4-audit"/(uid+".json"),info)
        return plan


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("--split",required=True)
    args=parser.parse_args()
    work=Path(os.environ["TPC_BATCH_DIR"])
    job=json.loads((work/"job.json").read_text("utf-8"))
    import worker
    worker.Model=NoModel
    worker.nesy=Run(job,float(os.environ["TPC_E03_DEADLINE"]))
    worker.entry(work,"E03",args.split)
