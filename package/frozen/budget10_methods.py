"""Budget-only E02/E03 variants; the frozen E01 implementation is imported intact."""
from collections import Counter
from copy import deepcopy
import json
from pathlib import Path
import time

import model_methods as frozen

CAP = 10
_batch_started = time.monotonic()
_case_index = 0


class BudgetModel(frozen.Model):
    def __init__(self, work, name="qwen3.8-flash"):
        global _case_index
        super().__init__(work, name)
        self.config = json.loads((work / "job.json").read_text("utf-8"))
        self.index = _case_index
        _case_index += 1
        self.uid = self.config["uids"][self.index]
        self.phase = "translation" if self.config["method"] == "E03" else "draft"
        remaining_cases = len(self.config["uids"]) - self.index
        remaining_seconds = self.config.get("batch_seconds", 3600) - (time.monotonic()-_batch_started) - 10
        self.case_deadline = time.monotonic() + max(0, remaining_seconds / remaining_cases)

    def chat(self, messages, tools=None, *, tool_choice="auto"):
        if self.stats["requests"] >= CAP:
            self.stats["budget_rejections"] += 1
            raise RuntimeError("per-query model-call cap 10 reached")
        if self.config["method"] == "E03" and time.monotonic() >= self.case_deadline - 2:
            raise TimeoutError("translation exhausted this query's remaining batch share")
        frozen.save_json(self.work/"active-case.json", dict(
            uid=self.uid, index=self.index, phase=self.phase, next_request=self.stats["requests"]+1))
        message = super().chat(messages, tools, tool_choice=tool_choice)
        path = self.work / "model-traces" / (self.uid + ".jsonl")
        path.parent.mkdir(exist_ok=True)
        record = dict(call=self.stats["requests"], phase=self.phase, tool_choice=tool_choice,
                      response=message)
        if self.config["method"] == "E03":
            record["messages"] = messages
        with path.open("a", encoding="utf-8") as stream:
            print(json.dumps(record, ensure_ascii=False), file=stream)
        return message


def direct10(q, model, adapter, schema, repair):
    if not repair:
        raise ValueError("This adapter is restricted to E02; E01 remains frozen")
    safe = [t for t in adapter.list_tools(format="openai") if t["function"]["name"] in frozen.TOOLS]
    instructions = ("Plan the requested trip in English using only real sandbox entities. Use the tools. "
        "Use exact IDs and names, per-person tickets, rooms and taxi cars, complete timed transfer chains. "
        "Return a single itinerary JSON object. Output schema: " + json.dumps(schema))
    messages = [dict(role="system", content=instructions),
                dict(role="user", content=json.dumps({k:v for k,v in q.items() if k != "uid"}))]

    def generate(turns, phase):
        model.phase = phase
        for i in range(turns):
            if i + 1 == turns:
                messages.append(dict(role="user", content=(
                    "This is the final turn. Use the sandbox results already available "
                    "to submit the complete itinerary now as a single JSON object "
                    "matching the provided schema.")))
                msg = model.chat(messages, safe, tool_choice="none")
            else:
                msg = model.chat(messages, safe)
            messages.append({k:msg[k] for k in ("role","content","tool_calls") if k in msg})
            if not msg.get("tool_calls") or i + 1 == turns:
                archive = model.work / ("terminal" if phase=="draft" else "terminal-repair")
                frozen.save_json(archive/(q["uid"]+".json"), msg)
                return frozen.extract_itinerary(msg.get("content") or "")
            for call in msg["tool_calls"]:
                name = call["function"]["name"]
                try:
                    if name not in frozen.TOOLS:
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
                messages.append(dict(role="tool", tool_call_id=call["id"], content=frozen.tool_message(result)))
        return {}

    original = frozen.finalize(q, generate(6, "draft"), model, adapter, schema)
    model.stats["draft_requests"] = model.stats["requests"]

    def issues(plan):
        requirements = frozen.TripRequirements(q, adapter._get_env())
        validation = frozen.validate_plan(q, plan, schema, requirements, requirements.policy())
        errors = [e["message"] for e in validation["schema_errors"]] + validation["contract_errors"]
        for name, state in validation["checks"].items():
            if state["status"] != "PASS":
                errors.append(name+": "+str(state.get("flags", state.get("message", state["status"]))))
        if validation["request"]["status"] != "PASS":
            errors.append("Visible request constraints: "+json.dumps(validation["request"]))
        return frozen.validation_rank(validation), errors

    rank, errors = issues(original)
    if not errors:
        model.stats["repair_requests"] = 0
        frozen.save_json(model.work/"repair-decision"/(q["uid"]+".json"),
                         dict(triggered=False, selected="draft", original_rank=rank))
        return original
    model.stats["repair_attempted"] = 1
    messages.append(dict(role="user", content="Repair these violations and return complete JSON: " + str(errors[:8])+
                         "\nCompiled draft: "+json.dumps(original)))
    candidate = frozen.finalize(q, generate(4, "repair"), model, adapter, schema, phase="repair")
    repaired_rank = issues(candidate)[0]
    use_repair = repaired_rank < rank
    model.stats["repair_requests"] = model.stats["requests"] - model.stats["draft_requests"]
    model.stats["repair_selected"] = int(use_repair)
    decision = dict(triggered=True, selected="repair" if use_repair else "draft",
                    original_rank=rank, repaired_rank=repaired_rank, errors=errors)
    frozen.save_json(model.work/"repair-decision"/(q["uid"]+".json"), decision)
    frozen.save_json(model.work/"compile-selection"/(q["uid"]+".json"), dict(selected=decision["selected"]))
    return candidate if use_repair else original


def nesy10(q, model, env, work, search_seconds=300):
    from chinatravel.agent.nesy_agent.rule_driven_rec import RuleDrivenAgent

    class TimedRuleDrivenAgent(RuleDrivenAgent):
        def translate_nl2sl(self, question, load_cache=False):
            started = time.perf_counter()
            translated = super().translate_nl2sl(question, load_cache=False)
            corrected = {key: translated.get(key) for key in q if translated.get(key) != q[key]}
            translated.update(q)
            model.stats["visible_metadata_corrections"] = len(corrected)
            model.stats["translation_seconds"] = time.perf_counter()-started
            model.stats["translation_error"] = int("error" in translated)
            model.stats["translated_clauses"] = len(translated.get("hard_logic_py", []))
            self.TIME_CUT = min(search_seconds, max(.05, model.case_deadline-time.monotonic()-2))
            model.stats["search_limit_seconds"] = self.TIME_CUT
            frozen.save_json(work/"translations"/(q["uid"]+".json"), translated)
            return translated

    agent = TimedRuleDrivenAgent(env=env, backbone_llm=model, cache_dir=str(work/"cache"),
                               log_dir=str(work/"logs"), lang="en", debug=False)
    agent.TIME_CUT = search_seconds
    start = time.perf_counter()
    succeeded, plan = agent.run(dict(q), load_cache=False, oralce_translation=False, preference_search=False)
    model.stats["nesy_seconds_including_translation"] = time.perf_counter()-start
    model.stats["search_nodes"] = int(agent.search_nodes)
    model.stats["search_timeout"] = int(bool(plan.get("time_out_flag")))
    frozen.save_json(work/"nesy-status"/(q["uid"]+".json"), dict(
        returned_success=bool(succeeded), stats=dict(model.stats), raw_plan=plan,
        oracle_translation=False, load_cache=False, preference_search=False))
    return {k:plan[k] for k in ("start_city","target_city","people_number","itinerary") if k in plan}


def install():
    import worker
    worker.Model = BudgetModel
    worker.direct = direct10
    worker.nesy = nesy10
    return worker.entry
