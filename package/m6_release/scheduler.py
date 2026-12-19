"""FIFO grants and restartable budget accounting. All mutations run on the parent dispatch thread."""
import math
import re
import time
from pathlib import Path

from .io_utils import read, signature, write

ALTERNATIVE=re.compile(r"\b(?:either|at least one of|one of the following|at least one requirement|at least one condition)\b|\b1[.)]\s.*?\b2[.)]\s",re.I|re.S)
TIME_LIMIT=re.compile(r"\b(?:before|after|by|between|until|at|earlier than|later than|from)\s*(?:about\s*)?\d{1,2}\s*(?::\d{2}|[ap]\.?m\.?)|\b(?:arriv\w*|depart\w*|leav\w*|reach\w*)\b[^.;\n]{0,75}?\b\d{1,2}:\d{2}\b",re.I)

def features(q):
    text=q["nature_language"]
    return "".join("1" if x else "0" for x in (int(q["days"])>=4,bool(ALTERNATIVE.search(text)),bool(TIME_LIMIT.search(text))))

def boot():
    return Path("/proc/sys/kernel/random/boot_id").read_text().strip()

class Ledger:
    def __init__(self,path,rows,cfg,version,started):
        self.path=path
        self.cfg=cfg
        self.ids=[q["uid"] for q in rows]
        self.binding=signature([rows,cfg,version])
        self.boot=boot()
        current=time.monotonic()
        epoch=time.time()-(current-started)
        if path.exists():
            self.data=read(path)
            if self.data["binding"]!=self.binding:
                raise ValueError("Existing batch has different public inputs, release or settings; use a fresh method")
        else:
            self.data=dict(binding=self.binding,boot=self.boot,start_mono=started,start_epoch=epoch,
                           deadline_epoch=epoch+cfg["batch_seconds"],grants={},completed={},latest={},issued=0,
                           pool=len(rows)*cfg["search_seconds"])
            self.save()
        self.origin=current-(time.time()-self.data["start_epoch"]) if self.data["boot"]!=self.boot else self.data["start_mono"]
        self.end=min(self.origin+cfg["batch_seconds"],current+self.data["deadline_epoch"]-time.time())

    def save(self):
        write(self.path,self.data)

    def grant(self,q,undispatched):
        uid=q["uid"]
        if uid in self.data["grants"]:
            return self.data["grants"][uid]
        cfg=self.cfg
        take=time.monotonic()
        flags=features(q)
        previous=self.data["latest"].get(flags,{})
        dynamic=cfg["policy"]=="dynamic"
        mean=cfg["search_seconds"]
        floor=mean*2/3 if dynamic else mean
        proposal=mean
        if dynamic:
            proposal=(2+min(flags.count("1"),2)+int(previous.get("slice_cut",False)))*mean/3
        available=max(0,self.data["pool"]-self.data["issued"]-floor*undispatched)
        left=max(0,self.end-take-cfg["final_seconds"])
        waves=math.ceil((undispatched+1)/cfg["workers"])
        reserved=min(max(0,waves-1)*cfg["base_wave_seconds"],left*(waves-1)/waves)
        slot=max(0,left-reserved)
        cap=max(0,min(proposal,available,slot-cfg["base_wave_seconds"]))
        hard=min(slot,cap+cfg["startup_allowance"])
        rec=dict(uid=uid,features=flags,previous=previous.get("uid"),feedback=bool(previous.get("slice_cut")),
                 proposal=proposal,cap=cap,queue_reserve=reserved,available=available,
                 clipped_pool=available+1e-6<proposal,clipped_wall=slot-cfg["base_wave_seconds"]+1e-6<min(proposal,available),
                 enqueued_epoch=self.data["enqueued_epoch"],pickup_epoch=time.time(),pickup_from_start=take-self.origin,
                 case_deadline_epoch=time.time()+hard,case_end_mono=take+hard,boot=self.boot)
        self.data["grants"][uid]=rec
        self.data["issued"]+=cap
        if self.data["issued"]>self.data["pool"]+1e-6: raise RuntimeError("Grant pool exceeded")
        self.save()
        return rec

    def finish(self,result):
        uid=result["uid"]
        if uid not in self.data["completed"]:
            self.data["completed"][uid]=dict(delivered=result["delivered"],outcome=result["outcome"],
                published=result.get("published_epoch"),sha256=result.get("sha256"))
            if result["delivered"]:
                self.data["latest"][result["features"]]=dict(uid=uid,slice_cut=bool(result["engine"].get("legacy_slice_cutoff") or
                                                                    result["engine"].get("search_timed_out")))
            self.save()
