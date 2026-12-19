"""Model-side code. Only a typed chat mailbox crosses the AppContainer boundary."""
import json
from copy import deepcopy
import time
from pathlib import Path
from collections import Counter
from uuid import uuid4
from plan_compile import compile_plan, rank as validation_rank, validate_plan
from trip_requirements import TripRequirements

TOOLS = frozenset("""
attractions_keys attractions_select attractions_id_is_open attractions_nearby attractions_types
accommodations_keys accommodations_select accommodations_nearby restaurants_keys restaurants_select
restaurants_id_is_open restaurants_nearby restaurants_with_recommended_food restaurants_cuisine
goto intercity_transport_select poi_lat_lon_search next_page
""".split())


class Model:
    def __init__(self, work, name="Qwen3.6-27B"):
        self.name = name.rsplit("/",1)[-1]
        self.work = work
        self.stats = Counter()
        self.input_token_count = self.output_token_count = self.input_token_maxx = 0

    def chat(self, messages, tools=None, *, tool_choice="auto"):
        if self.stats["requests"] >= 14:
            raise RuntimeError("model call budget")
        self.stats["requests"] += 1
        request = dict(messages=messages)
        if tools:
            request.update(tools=tools, tool_choice=tool_choice)
        ident = uuid4().hex
        temp = self.work / "request.tmp"
        temp.write_text(json.dumps(dict(id=ident, body=request)), "utf-8")
        temp.replace(self.work / "request.json")
        response = self.work / "response.json"
        end = time.monotonic() + 105
        while time.monotonic() < end:
            if response.exists():
                reply = json.loads(response.read_text("utf-8"))
                if reply["id"] == ident:
                    response.unlink()
                    if "error" in reply:
                        raise RuntimeError(reply["error"])
                    raw = reply["result"]
                    usage = raw.get("usage", {})
                    self.stats["prompt_tokens"] += usage.get("prompt_tokens", 0)
                    self.stats["completion_tokens"] += usage.get("completion_tokens", 0)
                    self.input_token_count += usage.get("prompt_tokens", 0)
                    self.output_token_count += usage.get("completion_tokens", 0)
                    self.input_token_maxx = max(self.input_token_maxx, usage.get("prompt_tokens", 0))
                    return raw["choices"][0]["message"]
            time.sleep(0.05)
        raise TimeoutError("chat broker timeout")

    def __call__(self, messages, one_line=True, json_mode=False):
        return self.chat(messages).get("content") or ""


def extract_itinerary(text):
    """Read a plain JSON object or one unambiguous itinerary embedded in prose."""
    try:
        value = json.loads(text)
    except ValueError:
        pass
    else:
        return value if isinstance(value, dict) else {}

    decoder = json.JSONDecoder()
    found = None
    pos = 0
    while (start := text.find("{", pos)) >= 0:
        try:
            obj, pos = decoder.raw_decode(text, start)
        except ValueError:
            pos = start + 1
            continue
        if isinstance(obj.get("itinerary"), list):
            if found is not None and found != obj:
                return {}
            found = obj
    return found or {}


def save_json(path, value):
    from chinatravel.data.load_datasets import NpEncoder
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, cls=NpEncoder, allow_nan=False), "utf-8")
    temporary.replace(path)


def finalize(question, draft, model, adapter, schema, phase="draft"):
    output, report = compile_plan(question, draft, adapter._get_env(), schema)
    save_json(model.work/("drafts-"+phase)/(question["uid"]+".json"), draft)
    save_json(model.work/("compilation-"+phase)/(question["uid"]+".json"), report)
    return output


def tool_message(result):
    """Keep complete records on disk and shorten model-facing tables by rows."""
    value = deepcopy(result)
    if isinstance(value, dict) and isinstance(value.get("rows"), list):
        while len(value["rows"]) > 1 and len(json.dumps(value)) > 14000:
            value["rows"].pop()
        value["returned_rows"] = len(value["rows"])
        value["has_more"] = value.get("row_count", len(value["rows"])) > len(value["rows"])
    return json.dumps(value)


def direct(q, model, adapter, schema, repair):
    safe = [t for t in adapter.list_tools(format="openai") if t["function"]["name"] in TOOLS]
    instructions = ("Plan the requested trip in English using only real sandbox entities. Use the tools. "
        "Use exact IDs and names, per-person tickets, rooms and taxi cars, complete timed transfer chains. "
        "Return a single itinerary JSON object. Output schema: " + json.dumps(schema))
    messages = [dict(role="system", content=instructions),
                dict(role="user", content=json.dumps({k:v for k,v in q.items() if k != "uid"}))]
    def generate(turns, phase):
        for i in range(turns):
            if i + 1 == turns:
                messages.append(dict(role="user", content=(
                    "This is the final turn. Use the sandbox results already available "
                    "to submit the complete itinerary now as a single JSON object "
                    "matching the provided schema.")))
                msg = model.chat(messages, safe, tool_choice="none")
            else:
                msg = model.chat(messages, safe if i+1 < turns else None)
            clean = {k:msg[k] for k in ("role","content","tool_calls") if k in msg}
            messages.append(clean)
            if not msg.get("tool_calls") or i + 1 == turns:
                archive = model.work / ("terminal" if phase=="draft" else "terminal-repair")
                archive.mkdir(exist_ok=True)
                path = archive / (q["uid"] + ".json")
                tmp = path.with_suffix(".tmp")
                tmp.write_text(json.dumps(msg, ensure_ascii=False), "utf-8")
                tmp.replace(path)
                return extract_itinerary(msg.get("content") or "")
            for call in msg["tool_calls"]:
                name = call["function"]["name"]
                try:
                    if name not in TOOLS:
                        raise ValueError("unavailable tool")
                    output = adapter.call_tool(name, json.loads(call["function"]["arguments"]))
                    result = output.get("data", output.get("error", "tool error"))
                except (KeyError, ValueError, TypeError) as exc:
                    output = dict(success=False, error=str(exc))
                    result = str(exc)
                archive = model.work/"tool-history"/(q["uid"]+".jsonl")
                archive.parent.mkdir(exist_ok=True)
                with archive.open("a", encoding="utf-8") as stream:
                    print(json.dumps(dict(phase=phase, call=call, response=output)), file=stream)
                messages.append(dict(role="tool", tool_call_id=call["id"], content=tool_message(result)))
        return {}
    original = finalize(q, generate(10, "draft"), model, adapter, schema)
    if not repair:
        return original
    def issues(plan):
        requirements = TripRequirements(q,adapter._get_env())
        validation = validate_plan(q, plan, schema,requirements,requirements.policy())
        errors = [e["message"] for e in validation["schema_errors"]] + validation["contract_errors"]
        for name, state in validation["checks"].items():
            if state["status"] != "PASS":
                errors.append(name+": "+str(state.get("flags", state.get("message", state["status"]))))
        if validation["request"]["status"] != "PASS":
            errors.append("Visible request constraints: "+json.dumps(validation["request"]))
        return validation_rank(validation), errors
    rank,errors = issues(original)
    if not errors:
        return original
    messages.append(dict(role="user", content="Repair these violations and return complete JSON: " + str(errors[:8])+
                         "\nCompiled draft: "+json.dumps(original)))
    candidate = finalize(q, generate(4, "repair"), model, adapter, schema, phase="repair")
    use_repair = issues(candidate)[0] < rank
    save_json(model.work/"compile-selection"/(q["uid"]+".json"), dict(selected="repair" if use_repair else "draft"))
    return candidate if use_repair else original


def nesy(q, model, env, work, search_seconds=300):
    from chinatravel.agent.nesy_agent.rule_driven_rec import RuleDrivenAgent
    agent = RuleDrivenAgent(env=env, backbone_llm=model, cache_dir=str(work/"cache"),
                            log_dir=str(work/"logs"), lang="en", debug=False)
    agent.TIME_CUT = search_seconds
    start = time.perf_counter()
    _, plan = agent.run(dict(q), load_cache=False, oralce_translation=False, preference_search=False)
    model.stats["nesy_seconds_including_translation"] = time.perf_counter()-start
    model.stats["search_nodes"] = int(agent.search_nodes)
    model.stats["search_timeout"] = int(bool(plan.get("time_out_flag")))
    return {k:plan[k] for k in ("start_city","target_city","people_number","itinerary") if k in plan}
