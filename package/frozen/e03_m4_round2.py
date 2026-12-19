"""M4 round-two E03 entry, sharing the frozen round-one search prefix."""
import argparse
from copy import deepcopy
import gzip
import json
import os
from pathlib import Path
import sys
import time
from unittest.mock import patch

if __name__=="__main__":
    sys.path[:0]=[str(Path(__file__).parent),os.getcwd()]

from chinatravel.agent.utils import decode_numpy_dict
from chinatravel.symbol_verification.concept_func import set_concept_func_lang
from e03_m2 import environment,environment_issues
from e03_m2_local import itinerary_validator
from e03_m3_close_worker import hashed
from e03_m3_v2_ir import Requirements
import e03_m4 as prefix
from e03_m4_layout import allowance, search
from e03_m4_transport import variants
from e03_meal_replay import NoModel
from model_methods import save_json


def save_pool(path,plans):
    path.parent.mkdir(exist_ok=True,parents=True)
    tmp=path.with_suffix(".tmp")
    with gzip.open(tmp,"wt",encoding="utf-8",compresslevel=1) as stream:
        json.dump(plans,stream,ensure_ascii=False,separators=(",",":"),allow_nan=False)
    tmp.replace(path)


def refine(q,plan,env,req,validator,limit,deadline,job,work,prefix_seconds,first):
    uid=q["uid"]; algorithm=job["layout"]
    allowed=min(limit,max(0.,deadline-time.monotonic()-7))
    if algorithm=="prefix" or allowed<=.02 or not plan or req.evaluate(plan)["status"]!="PASS":
        chosen=plan
        details=dict(algorithm=algorithm,limit=allowed,seconds=0.,first_gain=None,best_at=0.,
                     prefix=hashed(plan),selected=hashed(plan),old_selection=hashed(plan),eligible=int(bool(plan)),unique=int(bool(plan)),
                     records=[],deadline_reached=False,levels=0,rejections={},skipped_slots={})
    else:
        chosen,details=search(q,plan,env,req,validator,allowed,algorithm,archive=job.get("archive_pool",False))
        bodies=details.pop("plans")
        if bodies is not None: save_pool(work/"layout-pools"/(uid+".json.gz"),bodies)
    details.update(prefix_seconds=prefix_seconds,first_feasible_seconds=first)
    save_json(work/"layout-audit"/(uid+".json"),details)
    save_json(work/"plans"/"optimized"/(uid+".json"),chosen)
    return chosen


class Release:
    def __init__(self,job,deadline):
        self.job=job
        self.run=prefix.Run(job,deadline)

    def __call__(self,q,model,env,work,search_seconds=300):
        started=time.monotonic()
        uid=q["uid"]
        snapshot={}
        pilot=self.job.get("archive_prefix",False)
        class Captured(prefix.Candidates):
            def confirmed(self,plan,source):
                first=self.first is None
                super().confirmed(plan,source)
                if first:
                    snapshot.update(first=deepcopy(plan),seconds=self.first)

            def offer(self,plan,source):
                verdict=super().offer(plan,source)
                if pilot:
                    normalized=decode_numpy_dict(plan)
                    snapshot.setdefault("candidates",{})[hashed(normalized)]=deepcopy(normalized)
                return verdict

        def after_prefix(query,seed,world,req,validator,deadline):
            elapsed=time.monotonic()-started
            item=self.job["replay_constraints"][uid]
            cap=item["search_seconds"] if item else None
            limit=allowance(cap,deadline-time.monotonic())
            if "first" in snapshot:
                save_json(work/"first-feasible"/(uid+".json"),snapshot["first"])
            if pilot: save_pool(work/"prefix-pools"/(uid+".json.gz"),snapshot.get("candidates",{}))
            chosen=refine(q,seed,env,req,validator,limit,deadline,self.job,work,elapsed,snapshot.get("seconds"))
            prior=variants(q,seed,env,req,validator,deadline)
            save_json(work/"plans"/"prefix_safe"/(uid+".json"),prior["safe"][0])
            return prior if chosen is seed else variants(q,chosen,env,req,validator,deadline)
        with patch.object(prefix,"Candidates",Captured),patch.object(prefix,"variants",after_prefix):
            result=self.run(q,model,env,work,search_seconds)
        return result


class LocalReplay:
    def __init__(self,job,deadline):
        self.job,self.deadline=job,deadline

    def __call__(self,q,model,env,work,search_seconds=300):
        started=time.monotonic();uid=q["uid"]
        environment._set_tool_lang("en");set_concept_func_lang("en")
        config=self.job["items"][uid]
        plan=json.loads((work/"seeds"/(uid+".json")).read_text("utf-8"))
        assert hashed(plan)==config["seed_hash"]
        req=Requirements(q,env);validator=itinerary_validator()
        assert req.evaluate(plan)["status"]=="PASS" and not environment_issues(q,plan,validator)
        deadline=min(self.deadline-2,started+config["remaining"])
        chosen=refine(q,plan,env,req,validator,config["limit"],deadline,self.job,work,config["prefix_seconds"],config["first"])
        modes=variants(q,chosen,env,req,validator,deadline)
        for name,(candidate,details) in modes.items():
            save_json(work/"plans"/name/(uid+".json"),candidate)
        result=modes["safe"][0]
        assert req.evaluate(result)["status"]=="PASS" and not environment_issues(q,result,validator)
        return result


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("--split",required=True)
    split=parser.parse_args().split
    work=Path(os.environ["TPC_BATCH_DIR"])
    job=json.loads((work/"job.json").read_text("utf-8"))
    deadline=float(os.environ["TPC_E03_DEADLINE"])
    import worker
    worker.Model=NoModel
    worker.nesy=(Release if "replay_constraints" in job else LocalReplay)(job,deadline)
    worker.entry(work,"E03",split)
