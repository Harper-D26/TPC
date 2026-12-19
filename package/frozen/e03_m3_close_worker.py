"""Isolated E04 search and paired E05 selection. Only the final chooser can access the reviewer's verdict."""
from collections import Counter
from copy import deepcopy
import gzip
import hashlib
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
import e03_m3_v2 as engine
from e03_m2 import environment,environment_issues
from e03_m2_final import fallback
from e03_m2_local import itinerary_validator
from e03_m3_close_ir import Bound,read,reconcile
from e03_m3_v2_ir import Requirements
from e03_m3_v2_routes import quality,walk_stats
from e03_meal_replay import NoModel
from model_methods import save_json
from offline import solve as basic

def bytes_of(obj):
    return json.dumps(obj,ensure_ascii=False,sort_keys=True,separators=(",",":"),allow_nan=False).encode()

def hashed(obj):
    return hashlib.sha256(bytes_of(obj)).hexdigest()

class TypedClauses:
    """The legacy partial-plan reranker uses the same checked IR as the final selector."""
    def __init__(self,req):
        self.req=req
        self.ready=bool(req.repairs)
        groups=req.ir.alternatives
        self.nodes=[*req.ir.common,*groups[0]] if len(groups)==1 else [None]
        # The NeSy interface expects a list of Python fragments. It never evaluates
        # model code here. Its evaluator is redirected to evaluate() by ReliableE03.
        self.programs=[]
        for n in self.nodes:
            names=(n or {}).get("value") if (n or {}).get("kind") in {"restaurant_any","restaurant_not","hotel_names"} else None
            self.programs.append("result = "+repr(set(names))+" <= set()" if names else "result = False")
        self.codes=self.programs
        self.rows=[dict(index=i,error=n is not None and n["kind"]=="unparsed") for i,n in enumerate(self.nodes)]
        self.errors=Counter()

    def evaluate(self,plan,*,protect_plan=False):
        if not plan: return [False]*len(self.codes)
        try:
            v=self.req.evaluate(plan)
            if len(self.req.ir.alternatives)>1: return [v["status"]=="PASS"]
            return [c["passed"] is True for c in v["outside_groups"]+v["branches"][0]["checks"]]
        except (ValueError,KeyError,TypeError,IndexError) as exc:
            self.errors[(-1,type(exc).__name__)]+=1
            return [False]*len(self.codes)

def search_query(q,req):
    # Source quotes may contain information the interpretation omitted. Neither
    # the legacy heuristics nor repairs are given the original request/quotes.
    def hint(n):
        k,v=n["kind"],n.get("value")
        if k=="budget": return "budget for "+v["sector"]+" is "+str(v["maximum"])
        if k in ("duration_min","arrive_by"):
            return ("stay at "+v["name"]+" for at least "+str(v["minutes"])+" minutes" if k=="duration_min"
                    else "arrive at "+v["name"]+" no later than "+v["time"])
        if k=="restaurant_any": return "try the following restaurants: "+", ".join(v)
        if k=="attraction_name": return "visit "+v
        if k=="free_attractions": return "only visit free attractions"
        return ""
    groups=["; ".join(filter(None,(hint(n) for n in (*req.ir.common,*g)))) for g in req.ir.alternatives]
    terms=(groups[0] if len(groups)==1 else "at least one of the following: "+" ".join(f"{i+1}. {g}" for i,g in enumerate(groups)))
    return dict(q,nature_language=f'{q["people_number"]} people traveling from {q["start_city"]} to {q["target_city"]} for {q["days"]} days. Requirements: '+terms)

class Pool:
    def __init__(self,started):
        self.started=started
        self.rows={}
        self.order=[]

    def offer(self,p):
        if p:
            key=hashed(p);self.order.append(dict(key=key,seconds=time.monotonic()-self.started))
            if key not in self.rows: self.rows[key]=deepcopy(p)

def rank(req,verdict,m):
    passing=[req.branches[i] for i,b in enumerate(verdict["branches"]) if b["status"]=="PASS"]
    protect=all("walk" in req.nodes(b,"mode_not") for b in passing)
    return quality(m)-(.7*max(0,m["max_leg"]-.8) if protect else 0),-m["max_day"],-verdict["ledger_cents"]["total"]

def choose(req,pool,valid,metrics,default):
    best=None;selected=None;ok=0
    for key,plan in pool.rows.items():
        if not valid[key]: continue
        v=req.evaluate(plan)
        if v["status"]=="PASS":
            ok+=1
            value=rank(req,v,metrics[key])
            if best is None or value>best:
                selected,best=key,value
    return (selected if selected is not None else default),ok

class Experiment:
    def __init__(self,job):
        self.job=job

    def __call__(self,q,model,env,work,search_seconds=300):
        start=time.monotonic()
        uid=q["uid"];arm=self.job["arm"]; cfg=self.job["items"][uid]
        source=json.loads((work/"answers"/(uid+".json")).read_text("utf-8"))
        assert hashed(source)==cfg["answer_hash"]
        bound,trace=read(q,env,arm,source["content"])
        original=Bound(q,env,bound.ir)
        safe_q=search_query(q,bound)
        environment._set_tool_lang("en");set_concept_func_lang("en")
        validator=itinerary_validator();pool=Pool(start)
        case_cap=cfg["cap"]
        status={}
        if case_cap is None:
            selected,status=fallback(q,env,min(start+6,self.job["deadline"]),"fixed_missing_cache_control")
        else:
            deadline=min(start+case_cap,self.job["deadline"]-2)
            solver_budget=deadline-time.monotonic()-min(7,case_cap*.07)
            if solver_budget<=.25: raise TimeoutError("batch deadline")
            agent=engine.CurrentSearch(TypedClauses(original),validator,env=env,backbone_llm=model,lang="en",
                         cache_dir=str(work/"cache"),log_dir=str(work/"logs"),debug=False,
                         early_stop=True,schedule_required=True,requirements=bound)
            def record(plan):
                pool.offer(plan)
                return original.evaluate(plan)
            # The capture point is the input to CurrentSearch's final semantic
            # selector. Internal partial DFS states are not submission candidates.
            with patch.object(bound,"evaluate",record),patch.object(engine,"OldRequirements",lambda query,env:original):
                selected,status=agent.search(safe_q,max(.01,solver_budget-(time.monotonic()-start)),env)
            if not selected:
                selected=decode_numpy_dict(basic(safe_q,env))
        pool.offer(selected)
        validator_started=time.monotonic()
        valid={k:not environment_issues(q,p,validator) for k,p in pool.rows.items()}
        if not any(valid.values()):
            emergency=decode_numpy_dict(basic(safe_q,env));pool.offer(emergency)
            valid[hashed(emergency)]=not environment_issues(q,emergency,validator)
        default=hashed(selected) if selected and valid.get(hashed(selected)) else next((k for k in pool.rows if valid[k]),None)
        metrics={k:walk_stats(p) for k,p in pool.rows.items() if valid[k]}
        independent=Requirements(q,env)
        checked,edits=reconcile(original,independent)
        out={}
        for switch,req in (("off",original),("on",checked)):
            chosen,qualify=choose(req,pool,valid,metrics,default)
            plan=pool.rows.get(chosen,{})
            save_json(work/"plans"/switch/(uid+".json"),plan)
            out[switch]=dict(key=chosen,eligible=qualify,fallback=(qualify==0 or case_cap is None),
                             visible_verdict=independent.evaluate(plan)["status"],arm_verdict=req.evaluate(plan)["status"])
        elapsed=time.monotonic()-start
        # The full pool is serialized once, with its selection order and public eligibility.
        dest=work/"pools"/(uid+".json.gz");dest.parent.mkdir(exist_ok=True)
        with gzip.open(dest,"wt",encoding="utf-8",compresslevel=3) as handle:
            json.dump(dict(plans=pool.rows,order=pool.order,environment=valid),handle,ensure_ascii=False,separators=(",",":"))
        save_json(work/"audit"/(uid+".json"),dict(uid=uid,arm=arm,ir=original.ir.as_json(),reviewed=checked.ir.as_json(),
                  trace=trace,edits=edits,choices=out,unique=len(pool.rows),submitted=len(pool.order),
                  cap=case_cap,search_seconds=status.get("search_seconds",0.),selection_seconds=elapsed-(validator_started-start),
                  seconds=time.monotonic()-start,stop=status.get("stop"),solver_error=status.get("error"),same_pool=True,
                  pool_sha256=hashlib.sha256(dest.read_bytes()).hexdigest(),answer_hash=cfg["answer_hash"]))
        return pool.rows.get(out["off"]["key"],{})

if __name__=="__main__":
    work=Path(os.environ["TPC_BATCH_DIR"])
    job=json.loads((work/"job.json").read_text("utf-8"))
    import worker
    worker.Model=NoModel
    worker.nesy=Experiment(job)
    worker.entry(work,"E03","controlled")
