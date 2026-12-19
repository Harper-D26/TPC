"""Passive E03 observations plus a single parser treatment for the two external-IR arms."""
import gzip
import json
from collections import Counter
from copy import deepcopy
from pathlib import Path

CURRENT = None

def tree(req):
    return dict(common=req.ir.common, alternatives=req.ir.alternatives, disjunctive=req.ir.disjunctive)

def slim(verdict):
    return dict(status=verdict["status"], common=[n["passed"] for n in verdict["outside_groups"]],
                alternatives=[[n["passed"] for n in b["checks"]] for b in verdict["branches"]])

class Recorder:
    def __init__(self,root,work,q):
        global CURRENT
        self.work,self.uid,self.root=work,q["uid"],root
        self.arm=(root/"m10-arm.txt").read_text().strip()
        self.rows,self.branches,self.audits={}, {}, {}
        self.last_ir=self.evidence_ir=self.raw=None
        self.chosen=None
        self.q=q
        CURRENT=self

    def prepare(self, env):
        from m11.provider import prepare
        self.prepared,self.parse_receipt=prepare(self.root,self.work,self.q,env)

    def main(self, original, q, env):
        if self.arm=="A":
            req=original(q,env)
            self.raw=tree(req)
        else:
            from e03_m3_close_ir import Bound, locate, unknown
            from e03_m3_ir import ConstraintIR
            req=Bound(q,env)
            raw=self.prepared
            self.raw=raw
            def bind(nodes):
                result=[]
                for node in nodes:
                    k,v=node["kind"],node["value"]
                    evidence,span=locate(q["nature_language"],node["evidence"])
                    try:
                        if not evidence: raise ValueError("missing or unaligned evidence")
                        if k=="unparsed": raise ValueError(node.get("reason","explicit unresolved"))
                        result.append(dict(kind=k,value=req.value(k,v),evidence=evidence,span=span))
                    except (ValueError,KeyError,TypeError,AttributeError,IndexError) as exc:
                        result.append(unknown(str(exc),evidence,span))
                return tuple(result)
            options=tuple(bind(g) for g in raw["alternatives"])
            if not options:
                options=((),)
            common=bind(raw["common"])
            if not any(options) and not common:
                options=((unknown("empty interpretation"),),)
            req.install(ConstraintIR(options,raw["disjunctive"],common))
        self.last_ir=tree(req)
        self.save(True)
        return req

    def evidence(self, typ, req):
        if self.arm=="A":
            view=typ(req)
        else:
            view=typ.__new__(typ)
            view.__dict__.update(req.__dict__)
            view.repairs=[i for i,b in enumerate(view.branches) if b["nodes"]]
        self.evidence_ir=tree(view)
        return view

    def candidate(self,plan,key,stage,source,eligible=None,verdict=None,**extra):
        if not plan: return
        from e03_m3_close_worker import hashed
        from chinatravel.agent.utils import decode_numpy_dict
        if key is None:
            plan=decode_numpy_dict(plan)
            key=hashed(plan)
        row=self.rows.get(key)
        if row is None:
            row=self.rows[key]=dict(hash=key,plan=deepcopy(plan),stages=[])
        item=dict(stage=stage,source=source,eligible=eligible,**extra)
        if verdict: item["checks"]=slim(verdict)
        if item not in row["stages"]: row["stages"].append(item)
        return key

    def propose(self,stage,req,idx):
        br=req.branches[idx]
        key=(stage,idx,id(br["nodes"]))
        if key not in self.branches:
            self.branches[key]=dict(stage=stage,branch=idx,nodes=br["nodes"],count=0)
        self.branches[key]["count"]+=1

    def audit(self,req,operation):
        ir=req.ir
        key=(id(ir),operation)
        if key not in self.audits:
            self.audits[key]=dict(stage=operation,ir=tree(req),count=0)
        self.audits[key]["count"]+=1

    def save(self,partial=False):
        trace=dict(uid=self.uid,arm=self.arm,parse_receipt=getattr(self,"parse_receipt",None),extracted=self.raw,bound_ir=self.last_ir,evidence_ir=self.evidence_ir,
                   proposal_branches=list(self.branches.values()),audit_events=list(self.audits.values()),
                   selected_hash=self.chosen,candidates=list(self.rows.values()),partial=partial)
        p=self.work/"m10-trace.json.gz"
        tmp=p.with_suffix(".tmp")
        with gzip.open(tmp,"wt",encoding="utf-8",compresslevel=1) as fp:
            json.dump(trace,fp,ensure_ascii=False,separators=(",",":"),allow_nan=False)
        tmp.replace(p)

def initialize(root,work,q):
    return Recorder(root,work,q)

def capture(*args,**kwargs):
    return CURRENT.candidate(*args,**kwargs)

def checkpointer(plan,source):
    CURRENT.chosen=capture(plan,None,"checkpoint",source,True,environment_checked=True)
    if source=="public_base": CURRENT.save(True)

def propose(stage,req,idx):
    if CURRENT: CURRENT.propose(stage,req,idx)

def audit(req,stage):
    if CURRENT: CURRENT.audit(req,stage)

