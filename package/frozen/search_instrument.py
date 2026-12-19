"""Install audit taps in a private extracted copy, requiring an exact source match at each site."""
import hashlib
from pathlib import Path

def install(root):
    evidence={}
    def edit(name, changes):
        p=root/name
        raw=p.read_bytes()
        text=raw.decode()
        for old,new in changes:
            if text.count(old)!=1: raise ValueError(f"Unexpected {name} site {old[:70]} ({text.count(old)})")
            text=text.replace(old,new)
        p.write_bytes(text.encode())
        evidence[name]={"before":hashlib.sha256(raw).hexdigest(),"after":hashlib.sha256(text.encode()).hexdigest()}
    imp="import search_hooks as hook\n"
    edit("m6_release/engine.py",[
        ("import ctypes",imp+"import ctypes"),
        ("    tr=public_translation(q)","    recorder.prepare(env)\n    tr=public_translation(q)"),
        ('env=WorldEnv(lang="en");env.reset()', 'env=WorldEnv(lang="en");env.reset()\n    recorder=hook.initialize(root,work,q)'),
        ('write(work/"verified.json",record)', 'write(work/"verified.json",record)\n        hook.checkpointer(plan,source)'),
        ('checked=checkpoint(plan,"frozen_C")','checked=checkpoint(plan,"frozen_C")'),
        ('if not (work/"verified.json").is_file():raise', 'recorder.save()\n    if not (work/"verified.json").is_file():raise')
    ])
    edit("frozen/e03_m4.py",[
        ("import argparse",imp+"import argparse"),
        ("public = Requirements(q,env)","public = hook.CURRENT.main(Requirements,q,env)")
    ])
    edit("frozen/e03_m3_ir.py",[
        ("        activities = [a for d in plan[\"itinerary\"] for a in d[\"activities\"]]\n        money = fee_ledger(activities) if self.focus else {}",
        "        import search_hooks as hook\n        hook.audit(self,'evaluate')\n        activities = [a for d in plan[\"itinerary\"] for a in d[\"activities\"]]\n        money = fee_ledger(activities) if self.focus else {}")
    ])
    edit("frozen/e03_m3_close_worker.py",[
        ("        try:\n            v=self.req.evaluate(plan)", "        try:\n            import search_hooks as hook\n            hook.audit(self.req,'legacy_partial_rank')\n            v=self.req.evaluate(plan)")
    ])
    edit("frozen/e03_m4_search.py",[
        ("from collections import Counter",imp+"from collections import Counter"),
        ('        if self.first is None:\n            self.first =', '        hook.capture(plan,None,"prefix_confirmed",source,True,environment_checked=True)\n        if self.first is None:\n            self.first ='),
        ('        self.rows[key] = dict(source=source', '        hook.capture(plan,key,"prefix",source,verdict["status"]=="PASS" and issues is not None and not issues,verdict,environment_checked=issues is not None,issues=issues)\n        self.rows[key] = dict(source=source')
    ])
    edit("frozen/e03_m3_v2_places.py",[
        ("from math import ceil",imp+"from math import ceil"),
        ("    branch=req.branches[idx]\n    limits=amounts(branch)","    hook.propose('compact_plans',req,idx)\n    branch=req.branches[idx]\n    limits=amounts(branch)"),
        ("    branch=req.branches[branch_index]","    hook.propose('build_skeleton',req,branch_index)\n    branch=req.branches[branch_index]")
    ])
    edit("frozen/e03_m3_v2_routes.py",[
        ("    rows = activities(plan)\n    limits = amounts(req.branches[branch])","    import search_hooks as hook\n    hook.propose('reroute',req,branch)\n    rows = activities(plan)\n    limits = amounts(req.branches[branch])")
    ])
    edit("frozen/e03_m5_repair.py",[
        ("import argparse",imp+"import argparse"),
        ("public = Evidence(self.reviewed)", "public = hook.CURRENT.evidence(Evidence,self.reviewed)"),
        ("        self.seen.add(key)", "        self.seen.add(key)\n        hook.capture(plan,key,'e08_offer',source,None)"),
        ("        self.events.append(dict(hash=key", "        hook.capture(plan,key,'e08_frontier',source,True,v,environment_checked=True,incumbent=self.selected['key'])\n        self.events.append(dict(hash=key")
    ])
    edit("frozen/e03_m5_gain.py",[
        ("from collections import Counter",imp+"from collections import Counter"),
        ("        records[k] = row","        hook.capture(plan,k,'e09_beam',move,valid,verdict,reason=reason,parent=parent,environment_checked=valid or reason.startswith('environment:'))\n        records[k] = row")
    ])
    edit("frozen/e03_m4_transport.py",[
        ("        result[name]=(trial,", "        if trial:\n            import search_hooks as hook\n            hook.capture(trial,None,'transport',name,name=='safe',rejected=reason)\n        result[name]=(trial,")
    ])
    return evidence

