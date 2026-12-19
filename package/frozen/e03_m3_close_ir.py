"""Read E04 model answers without completing their meaning from the original question."""
from collections import defaultdict
from functools import lru_cache
from math import isfinite
import json
import re

from e03_m3_ir import ConstraintIR, cents
from e03_m3_v2_ir import Requirements
from trip_requirements import normalized

TIME_KINDS = {"arrive_by","leave_min","leave_max","duration_min"}
CATEGORIES = {"restaurant_any":"restaurants","restaurant_not":"restaurants","hotel_names":"hotels",
              "attraction_name":"attractions","attraction_not":"attractions"}
LIST_KINDS = {"restaurant_any","restaurant_not","hotel_names","cuisine_any","cuisine_not"}
SECTORS = {"total","transport","intercity","accommodation","sightseeing","dining"}

def atom_key(n):
    return n["kind"], json.dumps(n.get("value"),sort_keys=True,ensure_ascii=False)

def locate(source, quoted):
    quote = re.sub(r'^[\s"“]+|[\s"”]+$',"",str(quoted)).strip()
    if not quote:
        return "",[-1,-1]
    match = re.search(r"\s+".join(map(re.escape,quote.split())),source,re.I)
    if not match:
        return "",[-1,-1]
    return match[0],list(match.span())

def unknown(reason, evidence="", span=None):
    return dict(kind="unparsed",value=None,evidence=evidence,span=span or [-1,-1],reason=reason)

def number(v):
    if isinstance(v,bool):
        raise ValueError("not a numeric quantity")
    n=float(str(v).replace(",",""))
    if not isfinite(n) or n<0:
        raise ValueError("invalid quantity")
    return n

class Bound(Requirements):
    """Every enforcement and search branch is supplied by the arm, including the legacy repair."""
    def __init__(self,q,env,ir=None):
        self.question,self.env,self.city=q,env,q["target_city"]
        self.hotels=env.accommodations.data[self.city]
        self.attractions=env.attractions.data[self.city]
        self.restaurants=env.restaurants.data[self.city]
        self.tables={}
        self.bound_service=lru_cache(maxsize=128)(self._bound_service)
        self.lookup=lru_cache(maxsize=256)(self._lookup)
        self.focus=True
        if ir is not None:
            self.install(ir)

    def install(self,ir):
        self.ir=ir
        self.branches=[]
        for group in ir.alternatives:
            nodes=(*ir.common,*group)
            self.branches.append(dict(nodes=[n for n in nodes if n["kind"]!="unparsed"],
                                      unsupported=[n.get("reason",n["evidence"]) for n in nodes if n["kind"]=="unparsed"]))
        self.repairs=[i for i,b in enumerate(self.branches) if b["nodes"] and not b["unsupported"]]
        return self

    def _lookup(self,name,table,col):
        frame=getattr(self,table)
        vals=frame[col].dropna().unique()
        if name in vals:
            return name
        key=normalized(name)
        names=[v for v in vals if normalized(v)==key]
        if col=="cuisine" and not names:
            allowed={key+" cuisine",key.removesuffix(" cuisine")}
            if key in ("cafe","cafes","coffee"):
                allowed.add("coffee shop")
            names=[v for v in vals if normalized(v) in allowed]
        if len(names)!=1:
            raise ValueError("unbound "+col+": "+name)
        return names[0]

    def value(self,k,v):
        if k=="budget":
            basis=v["basis"]; sector=v["sector"]; amount=cents(number(v["amount"]))
            if sector not in SECTORS or basis not in {"party_trip","person_trip"}:
                raise ValueError("unsupported budget basis or sector: "+str(v))
            effective=amount*(self.question["people_number"] if basis=="person_trip" else 1)
            return dict(sector=sector,cents=effective,maximum=effective/100,basis=basis)
        if k in CATEGORIES:
            items=v if k in LIST_KINDS else [v]
            if not isinstance(items,list) or not items:
                raise ValueError("empty names")
            bound=[self.lookup(str(s),CATEGORIES[k],"name") for s in items]
            return bound if k in LIST_KINDS else bound[0]
        if k in ("cuisine_any","cuisine_not"):
            if not isinstance(v,list) or not v:
                raise ValueError("expected cuisine list")
            return [self.lookup(str(s),"restaurants","cuisine") for s in v]
        if k in ("attraction_type","attraction_type_not"):
            name=self.lookup(str(v),"attractions","type")
            return normalized(name) if k=="attraction_type_not" else name
        if k in TIME_KINDS:
            name=None
            for table,tpe in (("attractions","attraction"),("restaurants","restaurant")):
                try:
                    name=self.lookup(v["name"],table,"name"); break
                except ValueError:
                    continue
            if name is None:
                raise ValueError("unbound timed place")
            if k=="duration_min":
                val=number(v["minutes"])
                if val!=int(val): raise ValueError("fractional minutes")
                return dict(name=name,place_type=tpe,minutes=int(val))
            if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d|24:00",str(v["time"])):
                raise ValueError("invalid time")
            return dict(name=name,place_type=tpe,time=v["time"])
        if k=="hotel_radius":
            if not isinstance(self.env.poi.search(self.city,v["center"]),tuple):
                raise ValueError("unbound radius center")
            return dict(center=v["center"],km=number(v["km"]))
        if k=="hotel_feature" and isinstance(v,str) and v.strip(): return normalized(v)
        if k=="beds" and number(v) in (1,2): return int(number(v))
        if k=="taxi_above": return number(v)
        if k in ("free_attractions","no_walk_legs") and v is True: return True
        if k=="mode_not" and v in ("walk","metro","taxi"): return v
        if k in ("outbound_mode","return_mode") and v in ("train","airplane"): return v
        if k=="direction_not" and v["mode"] in ("train","airplane") and v["which"] in ("outbound","return"):
            return dict(which=v["which"],mode=v["mode"])
        raise ValueError("unsupported or invalid "+str(k))

    def prose(self,meaning):
        s=meaning.strip().strip('"').rstrip(".").strip()
        s=re.sub(r"^(?:(?:the |all )?(?:travell?ers?|party|group|visitors?|they|you|we|i)\s+)(?:(?:must|should|will|would like to|wants? to|needs? to|prefers? to|plan to|can only|may)\s+)?","",s,flags=re.I)
        s=re.sub(r"^(?:must|should|please)\s+","",s,flags=re.I)
        low=s.casefold()
        # Budget defaults are explicit in the shared competition task. An expressed
        # per-person or daily qualifier must survive the reader.
        if re.search(r"\bbudget\b|\bspend(?:ing)?\b|\bcost\b|\bcap(?:ped)?\b",low) and not re.search(r"\b(?:free|if)\b",low):
            nums=re.findall(r"(?<![\w:])\d+(?:,\d{3})*(?:\.\d+)?(?![\w:])",s)
            scopes=[k for k,pat in (("intercity",r"inter[- ]?city|cross[- ]city|between cit"),
                     ("transport",r"intra[- ]city|within (?:the )?city|local (?:travel|transport)|around (?:the )?city|city transport"),
                     ("accommodation",r"lodging|accommodation|hotel"),("sightseeing",r"sightseeing|attraction"),
                     ("dining",r"food|dining|meal|restaurant")) if re.search(pat,low)]
            if "intercity" in scopes and "transport" in scopes: scopes.remove("transport")
            if not scopes and re.search(r"total|overall|trip|travel|entire",low): scopes=["total"]
            if len(nums)==1 and len(scopes)==1:
                basis=("person" if re.search(r"per (?:person|travell?er)|each person",low) else "party")
                basis+="_day" if re.search(r"daily|per day|each day",low) else "_trip"
                return [("budget",self.value("budget",dict(sector=scopes[0],amount=nums[0],basis=basis)))]
        direct=self.read_atom(s)
        if direct: return direct
        denied=bool(re.search(r"\b(?:no|not|never|avoid|without|prohibited|forbidden|exclude|cannot|mustn't)\b",low))
        if re.search(r"\bif\b|\b(?:over|exceeds?|longer than|greater than)\b",low) and "taxi" in low:
            m=re.search(r"(\d+(?:\.\d+)?)\s*(?:km|kilomet)",low)
            if m and not denied: return [("taxi_above",float(m[1]))]
        if denied and re.search(r"\btaxis?\b|\bwalk(?:ing)?\b|\bmetro\b",low):
            if re.search(r"every segment|at all|including (?:metro|access)|whatsoever",low) and "walk" in low and "taxi" not in low:
                return [("no_walk_legs",True)]
            return [("mode_not",m) for m,p in (("walk","walk"),("taxi","taxi"),("metro","metro")) if p in low]
        travel = re.search(r"\b(?:flight|fly|flying|airplane|plane|air|train|rail)\b",low)
        if travel and re.search(r"return|back|outbound|destination|outward|outgoing|journey there|outbound",low):
            role="return" if re.search(r"return|back",low) else "outbound"
            mode="train" if travel[0] in ("train","rail") else "airplane"
            return [("direction_not",dict(which=role,mode=mode))] if denied else [(role+"_mode",mode)]
        if re.search(r"single[- ]bed|one bed|one-bed|one single bed",low): return [("beds",1)]
        if re.search(r"twin[- ]bed|two beds|twin room|twin[- ]room",low): return [("beds",2)]
        if "free" in low and re.search(r"attraction|admission|visit",low) and not denied: return [("free_attractions",True)]
        radius=re.search(r"within\s+(\d+(?:\.\d+)?)\s*(?:km|kilometers?)\s+(?:of|from)\s+(.+)",s,re.I)
        if radius and re.search(r"hotel|lodg|accommod|stay",low): return [("hotel_radius",self.value("hotel_radius",dict(center=radius[2].strip("."),km=radius[1])))]
        times=re.search(r"\b(\d{2}:\d{2})\b",s)
        duration=re.search(r"(?:at least|minimum of|minimum)\s+(\d+)\s*min",s,re.I)
        if times or duration:
            kind=("duration_min" if duration else "arrive_by" if re.search(r"arriv|reach|get to",low) else
                  "leave_min" if re.search(r"no earlier|not before|at or after|no sooner",low) else "leave_max" if re.search(r"no later|by |before",low) else None)
            if kind:
                for t in ("attractions","restaurants"):
                    names=self.names_in(s,getattr(self,t))
                    if len(names)==1:
                        return [(kind,self.value(kind,dict(name=names[0],minutes=int(duration[1])) if duration else dict(name=names[0],time=times[1])))]
        for table,expr,yes,no in (("hotels",r"hotel|stay|accommod","hotel_names",None),
                ("restaurants",r"dine|eat|try|restaurant|meal","restaurant_any","restaurant_not"),
                ("attractions",r"visit|attraction|avoid|include|exclude","attraction_name","attraction_not")):
            if not re.search(expr,low): continue
            names=self.names_in(s,getattr(self,table))
            k=no if denied else yes
            if names and k:
                if k=="restaurant_any" and len(names)>1 and re.search(r"\band\b",low) and not re.search(r"one of|either|\bor\b",low):
                    return [(k,[n]) for n in names]
                return [(k,names)] if k in LIST_KINDS else [(k,n) for n in names]
        for col,table,k in (("cuisine",self.restaurants,"cuisine"),("type",self.attractions,"attraction_type")):
            if col=="cuisine" and not re.search(r"cuisine|restaurant|food|meal|dine|eat|try",low): continue
            if col=="type" and not re.search(r"visit|attraction|museum|park|area",low): continue
            text=" "+normalized(s)+" "
            vals=[n for n in table[col].unique() if " "+normalized(n)+" " in text]
            if col=="cuisine" and re.search(r"\bcaf[eé]\b",low) and "coffee shop" not in {normalized(v) for v in vals}:
                try: vals.append(self.lookup("cafe","restaurants","cuisine"))
                except ValueError: pass
            if vals:
                return [(k+("_not" if denied else "_any"),vals)] if col=="cuisine" else [(k+("_not" if denied else ""),normalized(v) if denied else v) for v in vals]
        feature=re.search(r"(?:hotel|accommodation)\s+(?:that (?:offers|has|provides)|with|featuring)\s+(.+)",s,re.I)
        if feature and not denied: return [("hotel_feature",normalized(feature[1]))]
        return []

def read(q,env,arm,reply):
    req=Bound(q,env); source=q["nature_language"]; sections=defaultdict(list); trace=[]
    def add(group,meaning,quote,data=None):
        evidence,span=locate(source,quote)
        try:
            if not evidence: raise ValueError("missing or unaligned evidence")
            if data is not None: pairs=[(data[0],req.value(*data))]
            else: pairs=req.prose(meaning)
            if not pairs: raise ValueError("unrecognized English explanation")
            atoms=[dict(kind=k,value=v,evidence=evidence,span=span) for k,v in pairs]
        except (ValueError,KeyError,TypeError,AttributeError,IndexError) as exc:
            atoms=[unknown(str(exc),evidence,span)]
        sections[group].extend(atoms)
        trace.append(dict(group=group,meaning=meaning,quote=quote,atoms=atoms))
    try:
        reply=(reply or "").strip()
        if arm=="B":
            clean=re.sub(r"^" + chr(96)*3 + r"(?:json)?\s*|\s*" + chr(96)*3 + r"$","",reply,flags=re.I)
            obj=json.loads(clean)
            if not isinstance(obj,dict) or set(obj)!={"options","shared"} or not isinstance(obj["options"],list) or not 1<=len(obj["options"])<=8:
                raise ValueError("invalid branch tree")
            for idx,group in [(-1,obj["shared"]),*enumerate(obj["options"])]:
                if not isinstance(group,list): raise ValueError("invalid AND group")
                sections[idx]
                for raw in group:
                    if not isinstance(raw,list) or len(raw)!=3: add(idx,str(raw),"")
                    else: add(idx,json.dumps(raw[:2],ensure_ascii=False),raw[2],(raw[0],raw[1]))
        else:
            group=-1
            for line in reply.splitlines():
                s=line.strip().strip("*").strip()
                if not s or s.startswith(chr(96)*3): continue
                head=re.match(r"^(?:#+\s*)?(all(?: conditions)?|shared(?: conditions)?|common(?: conditions)?|(?:option|alternative|branch)\s+(\d+))\s*:(?:\*\*)?\s*(.*)$",s,re.I)
                if head:
                    group=int(head[2])-1 if head[2] else -1
                    if group>=8: raise ValueError("invalid branch number")
                    sections[group];s=head[3]
                    if not s: continue
                s=re.sub(r"^(?:[-*•]|\d+[.)])\s+","",s)
                meaning,sep,quote=s.partition("||")
                add(group,meaning.strip(),quote.strip() if sep else "")
        groups=[sections[i] for i in sorted(k for k in sections if k>=0)]
        common=sections[-1]
        if not groups: groups=[common];common=[]
        elif len(groups)==1:
            groups=[common+groups[0]];common=[]
        if not any(groups) and not common: raise ValueError("empty interpretation")
        ir=ConstraintIR(tuple(tuple(g) if g else (unknown("empty option"),) for g in groups),len(groups)>1,tuple(common))
    except (ValueError,TypeError,KeyError,AttributeError) as exc:
        ir=ConstraintIR(((unknown(str(exc)),),),False)
        trace.append(dict(error=str(exc)))
    return req.install(ir),trace

def reconcile(original,checker):
    """Repair only source-supported spans. Unmatched claims outside understood spans stay unresolved."""
    changes=[]
    def indexed(ir):
        return [(i,n) for i,g in [(-1,ir.common),*enumerate(ir.alternatives)] for n in g]
    seen=indexed(original.ir)
    fixed=defaultdict(list)
    used=set()
    ground=indexed(checker.ir)
    for target,correct in ground:
        if correct["kind"]=="unparsed":
            fixed[target].append(correct);continue
        span=correct["span"]
        overlap=[i for i,(_,n) in enumerate(seen) if i not in used and min(n["span"][1],span[1])>max(n["span"][0],span[0])]
        match=next((i for i in overlap if atom_key(seen[i][1])==atom_key(correct)),None)
        if match is not None:
            used.add(match);fixed[target].append(seen[match][1])
            if seen[match][0]!=target: changes.append(dict(action="regroup",evidence=correct["evidence"]))
        else:
            fixed[target].append(correct)
            changes.append(dict(action="add_grounded",kind=correct["kind"],evidence=correct["evidence"]))
    for i,(group,n) in enumerate(seen):
        if i in used: continue
        overlap=[(g,a) for g,a in ground if a["kind"]!="unparsed" and min(a["span"][1],n["span"][1])>max(a["span"][0],n["span"][0])]
        if overlap:
            changes.append(dict(action="remove_or_replace",kind=n["kind"],evidence=n["evidence"]))
        else:
            # Ungrounded extra claims cannot constrain selection after source checking.
            changes.append(dict(action="unsubstantiated",kind=n["kind"],evidence=n["evidence"]))
            if any(a["kind"]=="unparsed" for _,a in ground):
                fixed[-1].append(unknown("source coverage unresolved",n["evidence"],n["span"]))
    groups=tuple(tuple(fixed[i]) for i in range(len(checker.ir.alternatives)))
    return Bound(original.question,original.env,ConstraintIR(groups,checker.ir.disjunctive,tuple(fixed[-1]))),changes
