"""Cloud transport adapter. Parsing and all search code are frozen M10 R3."""
import http.client
import json
import socket
import time

from m10_r3.provider import input_hash,parse

class UnixHTTP(http.client.HTTPConnection):
    def __init__(self,path,timeout=140):
        super().__init__("localhost",timeout=timeout)
        self.path=path
    def connect(self):
        self.sock=socket.socket(socket.AF_UNIX,socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.path)

def prepare(root,work,q,env):
    from m6_release.io_utils import read,write
    start=time.monotonic()
    response=None
    delivery=dict(status="unavailable",physical_calls=None)
    try:
        conn=UnixHTTP((root/"model-socket.txt").read_text().strip())
        try:
            conn.request("POST","/parse",body=json.dumps(q,ensure_ascii=False).encode(),headers={"Content-Type":"application/json"})
            http=conn.getresponse()
            if http.status!=200:raise ValueError("Gateway rejected request")
            body=json.loads(http.read())
            response=body.get("response")
            delivery=body["delivery"]
        finally:conn.close()
    except (OSError,ValueError,KeyError,http.client.HTTPException) as exc:
        delivery["error_type"]=type(exc).__name__
    frame=env.attractions.data[q["target_city"]]
    catalog=dict(names=[str(v) for v in frame["name"].dropna().unique()],types=[str(v) for v in frame["type"].dropna().unique()])
    tree,receipt=parse(q,response,catalog,"R3")
    receipt=dict(receipt,model_calls=delivery.get("physical_calls"),cloud=delivery,
                 transport_seconds=time.monotonic()-start-receipt["seconds"])
    write(work/"parse.json",dict(receipt,tree=tree))
    if response is not None:write(work/"raw-response.json",response)
    return tree,receipt

