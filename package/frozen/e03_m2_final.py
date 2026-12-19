"""E03's shared closing candidate for live translation and isolated replay."""
import argparse
from contextlib import redirect_stderr, redirect_stdout
from functools import cache
import hashlib
from http.client import RemoteDisconnected
import json
import os
from pathlib import Path
import sys
import time

if __name__ == "__main__":
    sys.path[:0] = [str(Path(__file__).parent), os.getcwd()]

from chinatravel.symbol_verification.concept_func import set_concept_func_lang

from e03_dsl import CompiledClauses
from e03_m2 import environment
from e03_m2_fallback import FALLBACK_SECONDS, local_plan
from e03_m2_local import itinerary_validator
from e03_m2_search import Round2E03
from e03_meal_policy import MealStateRuleDrivenAgent
from model_methods import save_json


SHUTDOWN_RESERVE = 10
WRITE_RESERVE = 3


def case_deadline(batch_deadline, pending):
    now = time.monotonic()
    return now + max(0, batch_deadline - now - SHUTDOWN_RESERVE) / pending


def fallback(query, env, deadline, reason):
    started = time.monotonic()
    limit = min(started + FALLBACK_SECONDS, deadline)
    attempts, req, issues = 0, None, {}
    plan = {}
    if started >= limit:
        stop = "fallback_deadline"
    else:
        try:
            environment._set_tool_lang("en")
            plan, req, issues, attempts = local_plan(query, env, itinerary_validator(), limit)
            if plan:
                stop = ("local_fallback_verified" if req["status"] == "PASS"
                        else "local_fallback_unresolved")
            elif time.monotonic() >= limit:
                stop = "fallback_deadline"
            elif issues:
                stop = "fallback_environment_failed"
            else:
                stop = "fallback_requirements_failed"
        except Exception as exc:
            stop = "fallback_error"
            issues = {"fallback": [f"{type(exc).__name__}: {exc}"]}
    return plan, dict(stop=stop, selected_source="local_fallback" if plan else None,
                      translation_status=reason, final_environment_pass=bool(plan),
                      final_environment_checks=issues, visible_requirements=req, fallback_attempts=attempts,
                      fallback_seconds=time.monotonic() - started, fallback_limit_seconds=max(0, limit - started),
                      all_generated_clauses_satisfied=False)


def solve(query, model, env, work, *, source, deadline, upper=None, raw=None, sha=None):
    """Compile and search the same way regardless of where the translation came from."""
    case_started = time.monotonic()
    if raw is not None:
        if hashlib.sha256(raw).hexdigest() != sha:
            raise ValueError("Translation hash differs from the replay manifest")
        translation = json.loads(raw)
        if any(translation.get(key) != value for key, value in query.items()):
            raise ValueError("Translation metadata differs from the visible input")

        @cache
        def catalog_names():
            names = set()
            for tool in (env.attractions, env.accommodations, env.restaurants):
                rows = tool.select(query["target_city"], "name", lambda name: True)
                names.update(str(name) for name in rows["name"])
            return names

        environment._set_tool_lang("en")
        set_concept_func_lang("en")
        clauses = CompiledClauses(translation, catalog_names)
        save_json(work / "compiled-dsl" / f"{query['uid']}.json",
                  dict(source_sha256=sha, ready=clauses.ready, error=clauses.translation_error, clauses=clauses.rows))

    setup = time.monotonic() - case_started
    available = max(0., deadline - time.monotonic() - WRITE_RESERVE)
    effective = min(upper, available) if upper is not None else None
    search = dict(search_seconds=0., search_limit_seconds=effective, search_nodes=0, timed_out=False)
    if raw is not None and effective >= 0.25:
        agent = Round2E03(clauses, itinerary_validator(), env=env, backbone_llm=model,
                          lang="en", cache_dir=str(work / "cache"), log_dir=str(work / "logs"),
                          debug=False, early_stop=True, schedule_required=True)
        # Account for construction before giving the remaining time to the solver.
        effective = min(effective, max(0., deadline - time.monotonic() - WRITE_RESERVE))
        plan, search = agent.search(query, effective, env)
        status = dict(search, translation_status=source)
        if not plan:
            plan, recovered = fallback(query, env, deadline - 1, "no_valid_search_candidate")
            status.update(recovered, search_stop=search["stop"], translation_status=source)
    else:
        reason = source if raw is None else "batch_deadline_reserve"
        plan, status = fallback(query, env, deadline - 1, reason)
        status.update(search)
        status["translation_status"] = source

    status.update(configured_search_ceiling_seconds=upper, batch_shortened_search=upper is not None and effective < upper,
                  setup_seconds=setup, source_constraint_sha256=sha)
    save_json(work / "e03-status" / f"{query['uid']}.json", status)
    model.stats.update(search_timeout=int(status["timed_out"]), search_nodes=status["search_nodes"],
                       reused_model_constraints=int(source in ("archived", "interrupted_cache")),
                       local_fallback=int(status["selected_source"] == "local_fallback"))
    if status["search_limit_seconds"] is not None:
        model.stats["search_limit_seconds"] = status["search_limit_seconds"]
    return plan


class Replay:
    def __init__(self, config, batch_deadline):
        self.items = config["replay_constraints"]
        self.pending = {uid: len(config["uids"]) - i for i, uid in enumerate(config["uids"])}
        self.batch_deadline = batch_deadline

    def __call__(self, query, model, env, work, search_seconds=300):
        uid = query["uid"]
        save_json(work / "active-case.json", dict(uid=uid, started=time.time()))
        deadline = case_deadline(self.batch_deadline, self.pending[uid])
        item = self.items[uid]
        if item is None:
            return solve(query, model, env, work, source="missing_cached_constraints", deadline=deadline)
        raw = (work / "replay-translations" / f"{uid}.json").read_bytes()
        return solve(query, model, env, work, source=item["source"], deadline=deadline,
                     raw=raw, sha=item["sha256"], upper=item["search_seconds"])


def live_nesy(query, model, env, work, search_seconds=300):
    deadline = model.case_deadline
    started = time.monotonic()
    try:
        translator = MealStateRuleDrivenAgent(env=env, backbone_llm=model, lang="en", debug=False,
                                               cache_dir=str(work / "cache"), log_dir=str(work / "logs"))
        with redirect_stdout(sys.stdout), redirect_stderr(sys.stderr):
            data = translator.translate_nl2sl(dict(query), load_cache=False)
    except (RemoteDisconnected, TimeoutError, RuntimeError) as exc:
        if isinstance(exc, RemoteDisconnected) or str(exc) == "RemoteDisconnected":
            reason = "translation_disconnected"
        elif isinstance(exc, TimeoutError) or model.stats.get("budget_rejections"):
            reason = "translation_budget_exhausted"
        else:
            raise
        model.stats["translation_seconds"] = time.monotonic() - started
        return solve(query, model, env, work, source=reason, deadline=deadline)

    model.stats["translation_seconds"] = time.monotonic() - started
    model.stats["visible_metadata_corrections"] = sum(data.get(k) != value for k, value in query.items())
    data.update(query)
    model.stats["translation_error"] = int("error" in data)
    model.stats["translated_clauses"] = len(data.get("hard_logic_py", []))
    source = work / "translations" / f"{query['uid']}.json"
    save_json(source, data)
    raw = source.read_bytes()
    return solve(query, model, env, work, source="live", deadline=deadline,
                 raw=raw, sha=hashlib.sha256(raw).hexdigest(), upper=search_seconds)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--split", required=True)
    parser.add_argument("--mode", choices=("replay", "live"), required=True)
    args = parser.parse_args()
    work = Path(os.environ["TPC_BATCH_DIR"])
    import worker

    if args.mode == "replay":
        from e03_meal_replay import NoModel

        config = json.loads((work / "job.json").read_text("utf-8"))
        worker.Model = NoModel
        worker.nesy = Replay(config, float(os.environ["TPC_E03_DEADLINE"]))
    else:
        from budget10_methods import BudgetModel

        worker.Model = BudgetModel
        worker.nesy = live_nesy
    worker.entry(work, "E03", args.split)


if __name__ == "__main__":
    main()
