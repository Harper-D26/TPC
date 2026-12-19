"""Isolated batch supervisor for cold raw-response-to-itinerary execution."""
import fcntl
import gzip
import hashlib
import json
import os
import pwd
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
import traceback
import zipfile
from pathlib import Path
from search_instrument import install

ADMIN=Path("/var/lib/tpc-e17")
BASE=Path("/srv/tpc-e17")
M6=Path("/home/runner/m6r2")
PY="/opt/tpc-python312/bin/python3.12"
ASSETS={"fixed4.zip":"7119f50bddec5619855f6a4e134ef598ab595a00589df2657c91a80fe7b9f6ce",
        "sandbox.zip":"a605827dd8c0959c47a5451a7df99a4e125e675a3c13903e2616c9a5326cfb20"}
CONFIG="6474257c5693910ab80ae0711226b6ed9ad9be7c0cf4fa23b343e7547823ed1a"
FIELDS={"uid","nature_language","days","people_number","start_city","target_city"}

def check(x,m):
    if not x:raise ValueError(m)
def read(p):return json.loads(p.read_bytes())
def digest(p):
    with p.open("rb") as f:return hashlib.file_digest(f,"sha256").hexdigest()
def write(p,x):
    tmp=p.with_suffix(".tmp")
    tmp.write_text(json.dumps(x,ensure_ascii=False,sort_keys=True,allow_nan=False))
    tmp.replace(p)

def run(lane):
    job=ADMIN/lane
    settings=read(job/"settings.json")
    ticket=read(job/"ticket.json")
    root=BASE/lane
    home=BASE/(lane+"-home")
    user="e17"+lane.replace("-","")
    cohort=read(job/"visible.json");responses=read(job/"responses.json")
    ids=[q["uid"] for q in cohort]
    check(1<=len(ids)<=100 and len(ids)==len(set(ids)),"Invalid cohort")
    check(all(set(q)==FIELDS and re.fullmatch("[A-Za-z0-9_.-]+",q["uid"]) for q in cohort),"Visible fields")
    check(set(responses)<=set(ids),"Unknown response")
    split="m11";method="e17_"+lane.replace("-","_")+"_en"
    BASE.mkdir(mode=0o711,exist_ok=True)
    subprocess.run(["useradd","-M","-d",str(home),"-s","/usr/sbin/nologin",user],check=True)
    account=pwd.getpwnam(user)
    home.mkdir(mode=0o700);os.chown(home,account.pw_uid,account.pw_gid)
    root.mkdir(mode=0o750);os.chown(root,0,account.pw_gid)
    for name,expected in ASSETS.items():
        check(digest(M6/name)==expected,"Asset hash")
        with zipfile.ZipFile(M6/name) as archive:archive.extractall(root)
    check(digest(root/"harness-config.json")==CONFIG,"Frozen config")
    check(not list((root/"chinatravel/data/en").rglob("*.json")),"Unexpected existing input")
    data=root/"chinatravel/data/en"/split;data.mkdir(parents=True)
    response_dir=root/"m10-responses";response_dir.mkdir()
    for q in cohort:
        write(data/(q["uid"]+".json"),q)
        if q["uid"] in responses:write(response_dir/(q["uid"]+".json"),responses[q["uid"]])
    parts=root/"chinatravel/evaluation/default_splits"/(split+".txt")
    parts.parent.mkdir(parents=True,exist_ok=True);parts.write_text("\n".join(ids)+"\n")
    (root/"m10-arm.txt").write_text("B")
    (root/"m10-parser.txt").write_text(settings["parser"])
    (root/"model-socket.txt").write_text("/srv/tpc-e17-gateway/"+lane+".sock")
    files=read(job/"source.json")
    for name,expected in files.items():
        source=job/"source"/name
        check(digest(source)==expected,"Runtime source mismatch")
        if name=="guest_run.py":continue
        destination=root/name;destination.parent.mkdir(parents=True,exist_ok=True)
        shutil.copyfile(source,destination)
    patches=install(root)
    cfg=read(root/"harness-config.json")
    cfg.update(startup_allowance=185,model="qwen3.8-flash",base_url="unix:///srv/tpc-e17-gateway/"+lane+".sock",batch_seconds=max(1,min(18000,ticket["deadline"]-time.time()-5)))
    write(root/"harness-config.json",cfg)
    if settings.get("fault")=="deadline":
        cfg["batch_seconds"]=20
        write(root/"harness-config.json",cfg)
    for sub in (".harness-runs","results"):
        p=root/sub;p.mkdir(mode=0o700,exist_ok=True);os.chown(p,account.pw_uid,account.pw_gid)
    subprocess.run(["mount","-t","tmpfs","-o","size=4k,mode=000,nosuid,nodev,noexec","tmpfs","/home"],check=True)
    check(not Path("/home/runner").exists() and {n for _,n in socket.if_nameindex()}=={"lo"} and not subprocess.check_output(["ip","route"]).strip(),"Isolation")
    runroot=root/".harness-runs"/method/split;outputs=root/"results"/method
    started=ticket["epoch"]
    write(job/"receipt.json",dict(lane=lane,epoch=started,asset_hashes=ASSETS,patches=patches,config_sha256=digest(root/"harness-config.json"),
        visible_sha256=digest(job/"visible.json"),responses_sha256=digest(job/"responses.json"),runtime_sources=files,
        user=user,home_masked=True,network_interfaces=["lo"],settings=settings,ticket=ticket))
    command=[PY,"-B","agent_env/scripts/solve_script_with_harness.py","--method",method,"--split",split]
    env=dict(HOME=str(home),USER=user,PATH="/opt/tpc-python312/bin:/usr/bin:/bin",LANG="C.UTF-8",PYTHONDONTWRITEBYTECODE="1")
    interruption=None
    with (job/"generation.log").open("wb") as log:
        for attempt in range(2 if settings.get("fault")=="interrupt" else 1):
            process=subprocess.Popen(command,cwd=root,user=account.pw_uid,group=account.pw_gid,extra_groups=[],
                stdin=subprocess.DEVNULL,stdout=log,stderr=subprocess.STDOUT,env=env,start_new_session=True)
            while process.poll() is None:
                now=time.time()
                write(job/"progress.json",dict(state="running",delivered=len(list(outputs.glob("*.json"))),n=len(ids),elapsed=now-started))
                if settings.get("fault")=="interrupt" and attempt==0:
                    checkpoints=list(runroot.glob("*/*/verified.json"))
                    if checkpoints:
                        interruption=dict(after_seconds=now-started,verified_sha256={p.relative_to(runroot).as_posix():digest(p) for p in checkpoints})
                        os.killpg(process.pid,signal.SIGKILL);process.wait()
                        write(job/"interruption.json",interruption)
                        break
                if now>=ticket['deadline']-1:
                    os.killpg(process.pid,signal.SIGKILL);process.wait()
                    break
                time.sleep(1)
            ended=time.time()
    if not (runroot/"batch.json").exists():
        cases=[]
        for uid in ids:
            paths=list((runroot/uid).glob("*/task.json"))
            binding=paths[0].parent.name if paths else "unstarted"
            cases.append(dict(uid=uid,binding=binding,requests=0,ceiling=180,delivered=(outputs/(uid+".json")).exists(),seconds=None,outcome="global_deadline",engine={}))
        write(runroot/"batch.json",dict(expected=len(ids),delivered=sum(c["delivered"] for c in cases),cases=cases,seed=271,configuration=cfg,seconds=ended-started,deadline_overrun=True))
    batch=read(runroot/"batch.json")
    check(batch["seed"]==271 and batch["configuration"]["workers"]==4,"Changed frozen config")
    if settings.get("fault")!="deadline":check(all(c["ceiling"]==180 for c in batch["cases"]),"Search ceiling changed")
    times={}
    for c in batch["cases"]:
        p=outputs/(c["uid"]+".json")
        if p.exists():
            st=p.stat()
            times[c["uid"]]=dict(sha256=digest(p),mtime=st.st_mtime,ctime=st.st_ctime,on_time=ticket["epoch"]<=max(st.st_mtime,st.st_ctime)<=ticket["deadline"])
    write(job/"output-times.json",times)
    with zipfile.ZipFile(job/"results.zip","w",zipfile.ZIP_DEFLATED,compresslevel=1) as out:
        out.write(job/"output-times.json","output-times.json")
        for path in ("batch.json",):out.write(runroot/path,path)
        out.write(job/"receipt.json","receipt.json")
        if interruption:out.write(job/"interruption.json","interruption.json")
        for row in batch["cases"]:
            uid=row["uid"];work=runroot/uid/row["binding"]
            if times.get(uid,{}).get("on_time"):out.write(outputs/(uid+".json"),"outputs/"+uid+".json")
            items=[("m10-trace.json.gz","traces/"+uid+".json.gz"),("worker.log","logs/"+uid+".log"),
                ("e03-status/"+uid+".json","solver/"+uid+".json"),("layout-audit/"+uid+".json","layout/"+uid+".json"),
                ("parse.json","parses/"+uid+".json"),("raw-response.json","responses/"+uid+".json"),
                ("task.json","tasks/"+uid+".json"),("launches.json","launches/"+uid+".json")]
            for name,target in items:
                if (work/name).is_file():out.write(work/name,target)
    write(job/"progress.json",dict(state="finished",delivered=batch["delivered"],n=len(ids),elapsed=batch["seconds"],exit=process.returncode,
        watchdog_elapsed=ended-started,interrupted=interruption is not None))

if __name__=="__main__":
    lane=sys.argv[1]
    assert re.fullmatch("[a-z][a-z0-9-]{0,28}",lane)
    try:
        with (ADMIN/"exclusive.lock").open("a+b") as lock:
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
            run(lane)
    except Exception:
        (ADMIN/lane/"errors.log").write_text(traceback.format_exc())
        write(ADMIN/lane/"progress.json",dict(state="error"))
        raise
