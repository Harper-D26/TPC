"""Run one E03/E09 search in its release environment and persist timing at safe candidate boundaries."""
import ctypes
import hashlib
import json
import os
import random
import resource
import signal
import sys
import time
from pathlib import Path
from unittest.mock import patch

from .io_utils import atomic, encode, read, write
from .provider import from_service, public_translation
from .scheduler import boot

def run(root,work,deadline):
    from .bootstrap import dependencies
    dependencies(root)
    sys.path.insert(0,str(root/"frozen"))
    import numpy as np
    import e03_m4 as prefix
    import e03_m4_round2 as layout
    import e03_m5_repair as repair
    from e03_m5_gain import gain_first_search
    from e03_dsl import CompiledClauses
    from e03_m2 import environment,environment_issues
    from e03_m2_final import fallback
    from e03_m2_local import itinerary_validator
    from e03_meal_replay import NoModel
    from chinatravel.agent.utils import decode_numpy_dict
    from chinatravel.environment.world_env import WorldEnv
    from chinatravel.symbol_verification.concept_func import set_concept_func_lang
    from offline import solve as basic

    task=read(work/"task.json")
    cfg,q=task["config"],task["query"]
    random.seed(cfg["seed"]);np.random.seed(cfg["seed"])
    environment._set_tool_lang("en");set_concept_func_lang("en")
    env=WorldEnv(lang="en");env.reset()
    validator=itinerary_validator()

    def checkpoint(plan,source):
        if not plan:return False
        plan=decode_numpy_dict(plan)
        if environment_issues(q,plan,validator):return False
        payload=json.dumps(plan,ensure_ascii=False,allow_nan=False)
        record=dict(binding=task["binding"],source=source,payload=payload,sha256=hashlib.sha256(payload.encode()).hexdigest())
        write(work/"verified.json",record)
        if not (work/"first.json").exists():write(work/"first.json",dict(epoch=time.time(),source=source,sha256=record["sha256"]))
        return True

    valid_base=checkpoint(basic(q,env),"public_base")
    cap=task["grant"]["cap"]
    stats=dict(binding=task["binding"],candidate=task["candidate"],preference_arm="C",source="public_text",
               search_ceiling=cap,repair_search=0,preference_search_C=0,returned_frozen_candidate=False,
               requests=0,seed=cfg["seed"],legacy_slice_cutoff=False)
    if valid_base and (cap<.1 or deadline-time.monotonic()<1):
        write(work/"engine.json",dict(stats,stop="reserved_tail_base",search_wall=0,peak_rss_kib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss))
        return
    tr=public_translation(q)
    if cfg["translation"]=="loopback":
        def valid(data):
            names=lambda:set(str(x) for t in (env.attractions,env.accommodations,env.restaurants) for x in t.data[q["target_city"]]["name"])
            return CompiledClauses(data,names).ready
        tr,stats["source"],attempts=from_service(q,cfg,work,deadline-8,valid)
        stats["requests"]=len(attempts)
    raw=encode(tr);digest=hashlib.sha256(raw).hexdigest()
    atomic(work/"replay-translations"/(q["uid"]+".json"),raw)
    env.reset()
    agent=NoModel(work)
    def gain(*args,**kwargs):
        stats["preference_search_C"]+=1
        return gain_first_search(*args,**kwargs)
    class Traced(repair.RepairSearch):
        def search(self,*args,**kwargs):
            stats["repair_search"]+=1
            return super().search(*args,**kwargs)

    start=time.monotonic()
    window=work/"search-window.json"
    if not window.exists():
        stop=min(deadline,start+cap)
        write(window,dict(start_epoch=time.time(),deadline_epoch=time.time()+max(0,stop-start),
                          deadline_mono=stop,boot=task["boot"]))
    w=read(window)
    end=min(deadline,start+w["deadline_epoch"]-time.time())
    if w["boot"]==task["boot"]:end=min(end,w["deadline_mono"])
    remaining=min(cap,max(0,end-time.monotonic()))
    # Keep the registered nominal cap intact on the first launch. The absolute
    # boundary also applies inside refinement and across a retry.
    effective=cap if task["launch"]==1 else remaining
    plan=None
    if remaining>.1:
        item=dict(source=stats["source"],sha256=digest,search_seconds=effective)
        job=dict(read(root/"release.json")["frozen_configuration"],uids=[q["uid"]],replay_constraints={q["uid"]:item})
        if job["preference_arm"]!="C":raise ValueError("Unexpected frozen preference arm")
        with patch.object(prefix,"ReviewedSearch",Traced),patch.object(layout,"search",gain):
            plan=layout.Release(job,end)(q,agent,env,work,effective)
    finished=time.time()
    write(work/"search-finished.json",dict(epoch=finished))
    checked=checkpoint(plan,"frozen_C")
    if not checked and not (work/"verified.json").exists():
        alt,_=fallback(q,env,min(deadline,end)-.25,"release_final_check")
        checkpoint(alt,"local_recovery")
    if not (work/"verified.json").is_file():raise RuntimeError("No verified itinerary")
    status_path=work/"e03-status"/(q["uid"]+".json")
    status=read(status_path) if status_path.is_file() else {}
    write(work/"engine.json",dict(stats,translation_sha256=digest,returned_frozen_candidate=checked,
        search_seconds=status.get("search_seconds"),search_wall=max(0,finished-w["start_epoch"]),
        stop=status.get("stop","retained_base"),search_timed_out=status.get("timed_out",False),
        **{"legacy_slice_cutoff":bool(status.get("legacy_slice_timed_out"))},
        peak_rss_kib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss))

if __name__=="__main__":
    parent=int(sys.argv[3])
    if ctypes.CDLL(None,use_errno=True).prctl(1,signal.SIGKILL,0,0,0)!=0:raise OSError(ctypes.get_errno(),"prctl")
    if os.getppid()!=parent:raise SystemExit(71)
    run(Path.cwd(),Path(sys.argv[1]),float(sys.argv[2]))
