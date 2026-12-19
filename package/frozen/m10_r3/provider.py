"""Offline response delivery with full-visible-input binding and transparent failure fallback."""
import hashlib
import json
import time
from pathlib import Path

FIELDS={"uid","nature_language","days","people_number","start_city","target_city"}


def input_hash(q):
    if set(q)!=FIELDS: raise ValueError("Unexpected visible fields")
    data=json.dumps(q,ensure_ascii=False,sort_keys=True,separators=(",",":"),allow_nan=False).encode("utf8")
    return hashlib.sha256(data).hexdigest()


def failed(q,reason):
    from m10_r1.model_ir import failed_tree
    return failed_tree(q["nature_language"],reason)


def parse(q,response,catalog,version="R3"):
    start=time.monotonic()
    receipt=dict(input_sha256=input_hash(q),parser=version,model_calls=0)
    if response is None:
        return failed(q,"response_unavailable"),dict(receipt,status="response_unavailable",events=[],seconds=time.monotonic()-start)
    if not isinstance(response,dict):
        return failed(q,"response_payload_invalid"),dict(receipt,status="response_payload_invalid",events=[],seconds=time.monotonic()-start)
    if response.get("input_sha256")!=receipt["input_sha256"]:
        return failed(q,"response_input_mismatch"),dict(receipt,status="response_input_mismatch",events=[],seconds=time.monotonic()-start)
    raw=response.get("raw_text")
    if not isinstance(raw,str):
        return failed(q,"response_payload_invalid"),dict(receipt,status="response_payload_invalid",events=[],seconds=time.monotonic()-start)
    receipt["raw_sha256"]=hashlib.sha256(raw.encode("utf8")).hexdigest()
    receipt["source"]=response.get("source","offline_receipt")
    if version=="R2":
        from m10_r2.repair import repair
    elif version=="R3":
        from m10_r3.parser import repair
    else: raise ValueError("Unexpected parser version")
    try:
        tree,events=repair(q,raw,catalog)
        status="parsed"
    except (ValueError,TypeError,KeyError,IndexError) as error:
        tree=failed(q,"parse_exception_"+type(error).__name__)
        events=[dict(reason=type(error).__name__)]
        status="parse_exception"
    return tree,dict(receipt,status=status,events=events,seconds=time.monotonic()-start)


def prepare(root,work,q,env):
    from m6_release.io_utils import write,read
    path=root/"m10-responses"/(q["uid"]+".json")
    try:
        response=read(path) if path.exists() else None
    except (OSError,ValueError):
        response=None
    frame=env.attractions.data[q["target_city"]]
    catalog=dict(names=[str(v) for v in frame["name"].dropna().unique()],types=[str(v) for v in frame["type"].dropna().unique()])
    version=(root/"m10-parser.txt").read_text().strip()
    tree,receipt=parse(q,response,catalog,version)
    write(work/"parse.json",dict(receipt,tree=tree))
    if response is not None:write(work/"raw-response.json",response)
    return tree,receipt
