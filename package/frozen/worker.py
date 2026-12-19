"""Runs inside an AppContainer. All input is projected by the trusted runner."""
import json
import os
from pathlib import Path
import sys
import time
import traceback

sys.path.insert(0, os.getcwd())
from offline import solve
from model_methods import Model, direct, nesy, extract_itinerary, finalize, TOOLS


def save(path, data):
    from chinatravel.data.load_datasets import NpEncoder
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, cls=NpEncoder, allow_nan=False), "utf-8")
    tmp.replace(path)


def run(WORK, method, split):
    cfg = json.loads((WORK / "job.json").read_text("utf-8"))
    denied = []
    for kind, path in cfg["deny_probes"]:
        try:
            handle = os.scandir(path) if kind == "directory" else open(path, "rb")
        except PermissionError:
            denied.append(kind)
        else:
            handle.close()
            raise RuntimeError("unexpected access to a protected resource")
    if any(t in TOOLS for t in ("china_travel_load_query","china_travel_list_splits","china_travel_world_command")):
        raise RuntimeError("unsafe tool")
    from agent_env.adapter import ChinaTravelEnvAdapter
    from chinatravel.environment.world_env import WorldEnv
    from jsonschema import Draft7Validator
    schema = json.loads(Path("chinatravel/evaluation/output_schema.json").read_text("utf-8"))
    Draft7Validator.check_schema(schema)
    env = WorldEnv(lang="en")
    save(WORK/"boundary.json", {"denied":len(denied),"visible_fields":cfg["fields"],"safe_tools":sorted(TOOLS)})
    rows = json.loads((WORK/"inputs"/(split+".json")).read_text("utf-8"))
    output = WORK/"results"/method
    output.mkdir(parents=True,exist_ok=False)
    for q in rows:
        if set(q) != set(cfg["fields"]) or not q["uid"].isascii() or not q["uid"].isdigit() or len(q["uid"]) != 20:
            raise ValueError("query contract violation")
        start = time.perf_counter()
        err = None
        model = Model(WORK,cfg.get("model","Qwen3.6-27B"))
        out = {}
        log = sys.stdout
        try:
            replay = WORK/"replay"/(q["uid"]+".json")
            if cfg["method"] == "E01" and replay.is_file():
                adapter = ChinaTravelEnvAdapter(lang="en")
                adapter._env = env
                env.results.clear()
                out = finalize(q, extract_itinerary(replay.read_text("utf-8")), model, adapter, schema)
                model.stats["reused_parsed_output"] = 1
            elif cfg.get("offline_replay"):
                raise RuntimeError("offline replay draft is missing")
            elif cfg["method"] == "D00":
                out = solve(q, env)
            elif cfg["method"] in ("E01","E02"):
                adapter = ChinaTravelEnvAdapter(lang="en")
                adapter._env = env
                env.results.clear()
                out = direct(q, model, adapter, schema, cfg["method"] == "E02")
            elif cfg["method"] == "E03":
                env.reset()
                out = nesy(q, model, env, WORK, cfg.get("search_seconds",300))
            else:
                raise ValueError("unknown method")
            save(output/(q["uid"]+".json"), out)
        except Exception as exc:
            err = f"{type(exc).__name__}: {exc}"
            traceback.print_exc(file=log)
        finally:
            sys.stdout = sys.stderr = log
        with (WORK/"cases.jsonl").open("a",encoding="utf-8") as f:
            print(json.dumps(dict(uid=q["uid"], seconds=time.perf_counter()-start, error=err,
                                  generated=bool(out), **model.stats)), file=f, flush=True)
        if (WORK/"service-stop.json").exists():
            raise RuntimeError("model service stopped the batch")


def entry(work, method, split):
    with (work/"worker.log").open("w",encoding="utf-8", buffering=1) as stream:
        sys.stdout = sys.stderr = stream
        try:
            run(work,method,split)
        except BaseException:
            traceback.print_exc(file=stream)
            sys.exit(1)
