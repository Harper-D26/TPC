"""Durable FIFO execution with a shared wall deadline and one search grant per visible input."""
import argparse
import hashlib
import math
import os
import platform
import subprocess
import sys
import time
from concurrent.futures import FIRST_COMPLETED,ThreadPoolExecutor,wait
from pathlib import Path

from .bootstrap import dependencies
from .io_utils import atomic,exclusive,identifier,queries,read,signature,write
from .scheduler import Ledger

def file_record(work,name):
    p=work/name
    return read(p) if p.is_file() else {}

def verified(work,binding):
    rec=file_record(work,"verified.json")
    if rec and (rec["binding"]!=binding or hashlib.sha256(rec["payload"].encode()).hexdigest()!=rec["sha256"]):
        raise ValueError("Verified checkpoint changed")
    return rec

def case(root,run_dir,output,q,cfg,candidate,ledger,grant):
    uid=q["uid"]
    binding=signature([ledger.binding,uid,grant["cap"]])
    work=run_dir/uid/binding
    work.mkdir(exist_ok=True,parents=True)
    dest=output/(uid+".json")
    end=min(ledger.end-cfg["final_seconds"],time.monotonic()+grant["case_deadline_epoch"]-time.time())
    if ledger.boot==grant["boot"]:end=min(end,grant["case_end_mono"])
    receipt=work/"complete.json"
    with exclusive(work/"case.lock"):
        if receipt.exists() and dest.exists():
            saved=read(receipt)
            if saved["sha256"]==hashlib.sha256(dest.read_bytes()).hexdigest():
                return dict(saved,resumed=True)
        rec=verified(work,binding)
        history=file_record(work,"launches.json").get("items",[])
        outcome="recovered_checkpoint" if rec else "no_time_to_start"
        code=None
        while not rec and len(history)<2 and time.monotonic()<end-.15:
            history.append(dict(ordinal=len(history)+1,epoch=time.time()))
            write(work/"launches.json",dict(items=history))
            write(work/"task.json",dict(query=q,config=cfg,binding=binding,candidate=candidate,boot=ledger.boot,
                                       grant=grant,launch=len(history)))
            env=dict(os.environ,PYTHONHASHSEED=str(cfg["seed"]),OPENBLAS_NUM_THREADS="1",OMP_NUM_THREADS="1",
                     MKL_NUM_THREADS="1",NUMEXPR_NUM_THREADS="1")
            with (work/"worker.log").open("ab") as log:
                child=subprocess.Popen([sys.executable,"-B","-m","m6_release.engine",str(work),str(end),str(os.getpid())],
                                       cwd=root,env=env,stdout=log,stderr=subprocess.STDOUT)
                write(work/"active.json",dict(pid=child.pid,launch=len(history)))
                try:
                    code=child.wait(timeout=max(0,end-time.monotonic()))
                    outcome="finished" if code==0 else "worker_error"
                except subprocess.TimeoutExpired:
                    child.kill();code=child.wait()
                    outcome="case_or_batch_deadline"
                finally:(work/"active.json").unlink(missing_ok=True)
            rec=verified(work,binding)
            if code==0:break
        first=file_record(work,"first.json");engine=file_record(work,"engine.json")
        window=file_record(work,"search-window.json");finish=file_record(work,"search-finished.json")
        attempt_file=work/"requests.json"
        attempts=read(attempt_file) if attempt_file.exists() else []
        result=dict(uid=uid,binding=binding,features=grant["features"],grant=grant,ceiling=grant["cap"],resumed=False,
                    launches=len(history),outcome=outcome,exit=code,delivered=bool(rec),requests=len(attempts),
                    engine=engine,first_epoch=first.get("epoch"),search_start_epoch=window.get("start_epoch"),
                    search_end_epoch=finish.get("epoch"),queue_seconds=max(0,grant["pickup_epoch"]-grant["enqueued_epoch"]))
        if rec:
            atomic(dest,rec["payload"].encode(),run_dir.parent/"publishing")
            result.update(sha256=rec["sha256"],selected=rec["source"])
        elif dest.exists():
            os.replace(dest,work/("previous-"+hashlib.sha256(dest.read_bytes()).hexdigest()+".json"))
        completed=time.time()
        result.update(seconds=max(0,completed-grant["pickup_epoch"]),finished_epoch=completed,
                      published_epoch=completed if rec else None)
        if rec:write(receipt,result)
        return result

def execute(root,method,split,started):
    root=root.resolve()
    cfg=read(root/"harness-config.json")
    for name in ("search_seconds","batch_seconds","startup_allowance","request_timeout","base_wave_seconds","final_seconds"):
        if not math.isfinite(cfg[name]) or cfg[name]<=0:raise ValueError("Invalid "+name)
    if (cfg["policy"] not in ("fixed","dynamic") or cfg["translation"] not in ("local","loopback")
            or not isinstance(cfg["workers"],int) or not 1<=cfg["workers"]<=16 or cfg["batch_seconds"]>18000):
        raise ValueError("Invalid configuration")
    rows=queries(root,split)
    candidate=read(root/"release.json")["candidate"]
    version=[candidate,read(root/"release.json").get("harness_version","R2"),method,split]
    run_dir=root/".harness-runs"/method/split
    output=root/"results"/method
    output.mkdir(parents=True,exist_ok=True)
    with exclusive(run_dir.parent/"publish.lock"):
        file=run_dir/"ledgers"/(signature([rows,cfg,version])+".json")
        ledger=Ledger(file,rows,cfg,version,started)
        for orphan in (run_dir.parent/"publishing").glob(".*.json.*"):orphan.unlink()
        dependencies(root)
        if "enqueued_epoch" not in ledger.data:
            ledger.data["enqueued_epoch"]=time.time();ledger.save()
        iterator=iter(rows)
        active={}
        results={}
        outstanding=len(rows)-len(ledger.data["grants"])
        with ThreadPoolExecutor(max_workers=cfg["workers"]) as pool:
            while True:
                while len(active)<cfg["workers"]:
                    q=next(iterator,None)
                    if q is None:break
                    if q["uid"] not in ledger.data["grants"]:outstanding-=1
                    grant=ledger.grant(q,outstanding)
                    f=pool.submit(case,root,run_dir,output,q,cfg,candidate,ledger,grant)
                    active[f]=q["uid"]
                if not active:break
                done,_=wait(active,return_when=FIRST_COMPLETED)
                finished=[f.result() for f in done]
                for result in sorted(finished,key=lambda r:r["finished_epoch"]):
                    ledger.finish(result);results[result["uid"]]=result
                for f in done:del active[f]
        ordered=[results[q["uid"]] for q in rows]
        delivered=sum(r["delivered"] for r in ordered)
        elapsed=time.monotonic()-ledger.origin
        summary=dict(method=method,split=split,expected=len(rows),delivered=delivered,seconds=elapsed,
              deadline_overrun=time.monotonic()>ledger.end,cases=ordered,configuration=cfg,candidate=candidate,
              seed=cfg["seed"],python=sys.version,platform=platform.platform(),logical_cpus=len(os.sched_getaffinity(0)),
              ledger=ledger.path.relative_to(run_dir).as_posix(),pool=ledger.data["pool"],issued=ledger.data["issued"],
              batch_start_epoch=ledger.data["start_epoch"],deadline_epoch=ledger.data["deadline_epoch"])
        write(run_dir/"batch.json",summary)
        return int(delivered!=len(rows) or time.monotonic()>ledger.end)

def cli(root,started):
    parser=argparse.ArgumentParser()
    parser.add_argument("--method",required=True,type=identifier);parser.add_argument("--split",required=True,type=identifier)
    args=parser.parse_args()
    return execute(root,args.method,args.split,started)
