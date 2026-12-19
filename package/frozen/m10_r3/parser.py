"""Source-grounded recovery of logical grouping and explicit omitted travel requirements."""
from copy import deepcopy
import json
import re

from m10_r1.model_ir import failed_tree, read_output
from m10_r2.repair import node_repair, norm, quote_in

OR_CUE = re.compile(r"\b(?:any one|at least one|either|one complete option|one of (?:these|the following)|one complete package)\b", re.I)
SHARED = re.compile(r"\b(?:in both cases|in either case|regardless of (?:the )?(?:option|choice)|independently of the chosen option|in all cases|in every case|common (?:conditions|requirements)|shared (?:conditions|requirements))\b",re.I)
MARKER = re.compile(r"(?<!\w)(?:([1-8])[.)](?=\s)|\(([a-h])\)|(?:option|alternative)\s+([a-h1-8])\s*[:.)])",re.I)


def occurrence(source, evidence):
    quote=quote_in(source,evidence)
    if quote is None: return None
    return next(re.finditer(re.escape(quote),source,re.I)).span()


def bracket_end(source, start):
    depth=0
    for i in range(start,len(source)):
        if source[i]=="(": depth+=1
        elif source[i]==")":
            depth-=1
            if depth==0:return i
    return None


def regions(source):
    """Identify one explicit disjunction. Unrecognized or overlapping grammars remain unresolved."""
    cues=list(OR_CUE.finditer(source))
    if not cues:return None
    first=cues[0]
    if re.search(r"\b(?:exactly one|only one|but not both|if|unless)\b",source[first.start():],re.I):
        return None
    tail=SHARED.search(source,first.end())
    finish=tail.start() if tail else len(source)
    marks=list(MARKER.finditer(source,first.end(),finish))
    if len(marks)>=2:
        values=[int(m[1] or m[3]) if (m[1] or m[3] or "").isdigit()
                else ord((m[2] or m[3]).lower())-96 for m in marks]
        if values!=list(range(1,len(values)+1)):return None
        return [(m.end(),marks[i+1].start() if i+1<len(marks) else finish) for i,m in enumerate(marks)]
    either=re.search(r"\beither\s*",source[first.start():finish],re.I)
    if not either:return None
    start=first.start()+either.end()
    if start<finish and source[start]=="(":
        end=bracket_end(source,start)
        if end is None:return None
        connector=re.match(r"\s+or\s+\(",source[end+1:finish],re.I)
        if not connector:return None
        next_start=end+connector.end()
        last=bracket_end(source,next_start)
        if last is None or last>finish:return None
        if OR_CUE.search(source[last+1:finish]):return None
        return [(start+1,end),(next_start+1,last)]
    text=source[start:finish]
    separators=list(re.finditer(r"\s+or\s+",text,re.I))
    if len(separators)!=1:return None
    marker=separators[0]
    return [(start,start+marker.start()),(start+marker.end(),finish)]


def region_of(span, spans):
    hits=[i for i,(a,b) in enumerate(spans) if a<=span[0] and span[1]<=b]
    if len(hits)==1:return hits[0]
    if all(span[1]<=a or span[0]>=b for a,b in spans):return -1
    return None


def grouped(tree):
    yield -1,tree["common"]
    yield from enumerate(tree["alternatives"])


def recover_grouping(tree,source,audit):
    try:
        read_output(json.dumps(tree),source)
        return tree
    except (ValueError,TypeError,KeyError,IndexError):
        pass
    if (not isinstance(tree,dict) or not isinstance(tree.get("common"),list) or
        not isinstance(tree.get("alternatives"),list) or tree.get("disjunctive") is not True or
        not all(isinstance(g,list) for g in tree["alternatives"])):
        return None
    spans=regions(source)
    if not spans:return None
    fixed=dict(common=[],alternatives=[[] for _ in spans],disjunctive=True)
    for _,nodes in grouped(tree):
        for n in nodes:
            if not isinstance(n,dict):return None
            hit=occurrence(source,n.get("evidence"))
            if hit is None:return None
            role=region_of(hit,spans)
            if role is None:return None
            (fixed["common"] if role<0 else fixed["alternatives"][role]).append(n)
    if any(not g for g in fixed["alternatives"]):return None
    audit.append(dict(reason="source_disjunction_rebuilt",source_spans=spans,before=tree,after=deepcopy(fixed)))
    return fixed


def budget_value(text):
    low=norm(text)
    low=re.sub(r"\bover the (?:whole |entire )?trip\b","for the whole trip",low)
    if re.search(r"\b(?:no budget|without (?:a )?budget|do not (?:set|impose|cap)|not required|at least|minimum|greater than|exceeding)\b",low):return None
    if re.search(r"\b(?:daily|per day|each day|a day|minimum|at least|more than|over|less than|under)\b",low):
        # "no more than" is the only excluded phrase that describes a supported inclusive cap.
        cleaned=re.sub(r"\bno more than\b","",low)
        if re.search(r"\b(?:daily|per day|each day|a day|minimum|at least|more than|over|less than|under)\b",cleaned):
            return None
    if not re.search(r"\bbudget\b|\bcap\b|\bceiling\b|\bno more than\b|\bat most\b|\bup to\b|\bwithin\b",low):
        return None
    numbers=re.findall(r"(?<![\w:])\d+(?:,\d{3})*(?:\.\d+)?(?![\w:])",low)
    if len(numbers)!=1:return None
    sectors=[]
    for k,pattern in (("dining",r"\b(?:dining|food|meals?|restaurants?)\b"),
                      ("accommodation",r"\b(?:lodging|accommodation|hotels?)\b"),
                      ("sightseeing",r"\b(?:sightseeing|attractions?|admission)\b"),
                      ("intercity",r"\b(?:inter[- ]?city|cross[- ]city)\b|between cit"),
                      ("transport",r"\b(?:intra[- ]?city|local transport|local transit|city transport)\b")):
        if re.search(pattern,low):sectors.append(k)
    if len(sectors)>1:return None
    if not sectors:
        if re.search(r"\b(?:total|overall|entire trip|whole trip|all .*trip|trip expenses)\b",low):sectors=["total"]
        else:return None
    person=bool(re.search(r"\b(?:per person|per traveler|per traveller|each person|each traveler|each traveller)\b",low))
    if re.search(r"\b(?:per room|per night|each night|a night|per meal|each meal)\b",low):return None
    return dict(sector=sectors[0],basis="person_trip" if person else "party_trip",amount=float(numbers[0].replace(",","")))


def transport_atoms(source):
    mode=r"(?P<mode>airplane|plane|flight|air|train|rail)"
    direct=(
        (r"(?P<verb>fly|flying)\s+(?:back\s+home|back|home)","return","airplane"),
        (r"(?:return|travel\s+home|go\s+home|go\s+back)\s+by\s+"+mode,"return",None),
        (r"(?:take|use)\s+(?:the\s+)?"+mode+r"\s+(?:on|for)\s+(?:the\s+)?return\s+(?:journey|trip)","return",None),
        (r"(?:fly|flying)\s+(?:to\s+)?(?:the\s+)?destination","outbound","airplane"),
        (r"(?:go|travel)\s+(?:there\s+)?by\s+"+mode+r"(?:\s+to\s+(?:the\s+)?destination)?","outbound",None),
        (r"(?:take|use)\s+(?:the\s+)?"+mode+r"\s+(?:on|for)\s+(?:the\s+)?outbound\s+(?:journey|trip)","outbound",None),
    )
    seen=set()
    for pattern,role,constant in direct:
        for match in re.finditer(pattern,source,re.I):
            span=match.span()
            if any(a<=span[0] and span[1]<=b for a,b in seen):continue
            before=source[max(0,span[0]-35):span[0]]
            if re.search(r"\b(?:prefer|would like|might|may|could|if|unless)\b[^.;:]*$",before,re.I):continue
            negative=re.search(r"\b(?:do not|don't|must not|never|avoid)\s*$",before,re.I)
            raw=constant or match.group("mode").lower()
            value="train" if raw in ("train","rail") else "airplane"
            start=span[0] if not negative else max(0,span[0]-35)+negative.start()
            node=dict(kind="direction_not" if negative else role+"_mode",
                      value=dict(which=role,mode=value) if negative else value,evidence=source[start:span[1]])
            seen.add((start,span[1]))
            yield node,(start,span[1])


def target_group(tree,source,span):
    if not tree["disjunctive"]:
        local_choice=re.search(r"\b(?:train|rail|airplane|air|flight)\s+or\b|\bor\s+(?:fly|return|travel home|go home)\b",source,re.I)
        return -1 if not OR_CUE.search(source) and not local_choice else None
    spans=regions(source)
    if not spans:return None
    role=region_of(span,spans)
    if role is None or role<0:return role
    options=set()
    for i,nodes in enumerate(tree["alternatives"]):
        for n in nodes:
            hit=occurrence(source,n.get("evidence"))
            if hit and region_of(hit,spans)==role:options.add(i)
    return next(iter(options)) if len(options)==1 else None


def repair(q,raw_text,catalog):
    source=q["nature_language"];audit=[]
    try:
        raw=json.loads(raw_text)
        tree=recover_grouping(raw,source,audit)
        if tree is None:raise ValueError("source grouping is not uniquely recoverable")
    except (ValueError,TypeError,KeyError,IndexError):
        return failed_tree(source,"invalid_model_ir"),[dict(reason="invalid_original_structure",action="preserved_unknown_fallback")]
    for group,nodes in grouped(tree):
        for index,node in enumerate(nodes):
            fixed,event=node_repair(node,source,catalog)
            if event:
                audit.append(dict(group=group,index=index,reason=event if isinstance(event,str) else event["reason"],before=node,after=fixed))
            if isinstance(fixed,dict) and fixed.get("kind")=="unparsed":
                quote=quote_in(source,fixed.get("evidence"))
                value=budget_value(quote) if quote else None
                if value is not None:
                    recovered=dict(kind="budget",value=value,evidence=quote)
                    audit.append(dict(group=group,index=index,reason="source_budget_recovered",before=fixed,after=recovered))
                    fixed=recovered
            nodes[index]=fixed
    for node,span in transport_atoms(source):
        group=target_group(tree,source,span)
        if group is None:
            audit.append(dict(reason="transport_scope_unresolved",evidence=node["evidence"],source_span=span))
            continue
        nodes=tree["common"] if group<0 else tree["alternatives"][group]
        # An equivalent obligation elsewhere in common applies to this branch as well.
        available=nodes+(tree["common"] if group>=0 else [])
        if any(n.get("kind")==node["kind"] and n.get("value")==node["value"] for n in available if isinstance(n,dict)):continue
        overlaps=[n for n in nodes if isinstance(n,dict) and (hit:=occurrence(source,n.get("evidence"))) and
                  min(hit[1],span[1])>max(hit[0],span[0])]
        if any(n.get("kind")!="unparsed" for n in overlaps):
            audit.append(dict(reason="transport_conflicting_evidence",evidence=node["evidence"],source_span=span))
            continue
        for n in overlaps:nodes.remove(n)
        nodes.append(node)
        audit.append(dict(group=group,reason="source_transport_added",after=node,source_span=span))
    try:return read_output(json.dumps(tree,ensure_ascii=False),source),audit
    except (ValueError,TypeError,KeyError,IndexError):
        return failed_tree(source,"invalid_model_ir"),audit+[dict(reason="invalid_repaired_structure")]
