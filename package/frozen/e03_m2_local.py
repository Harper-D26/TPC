"""A verified local itinerary when the E03 translation never arrived."""
from contextlib import redirect_stderr, redirect_stdout
from functools import cache
from http.client import RemoteDisconnected
import json
from pathlib import Path
import re
import sys
import time

from chinatravel.agent.utils import decode_numpy_dict
from jsonschema import Draft7Validator

from e03_m2 import environment, environment_issues
from model_methods import save_json
from offline import solve
from trip_requirements import TripRequirements


FALLBACK_SECONDS = 5


@cache
def itinerary_validator():
    schema = Path("chinatravel/evaluation/output_schema.json")
    return Draft7Validator(json.loads(schema.read_text("utf-8")))


def standalone_budget(query, requirements):
    people, days, origin, city = (re.escape(str(query[name])) for name in
                                  ("people_number", "days", "start_city", "target_city"))
    # The budget parser can ignore text before a requirements marker. Require that
    # this prefix consists wholly of the trip facts that are already validated.
    intro = (rf"(?:we are\s+)?(?:a group of\s+)?{people}\s+people,?\s+"
             rf"traveling from\s+{origin}\s+to\s+{city}\s+for\s+{days}\s+days"
             rf"[, .]+(?:with the following\s+)?requirements?\s*:")
    if not re.match(intro, query["nature_language"].strip(), re.I):
        return False
    branches = requirements["branches"]
    checks = branches[0]["checks"] if len(branches) == 1 else []
    return len(checks) == 1 and checks[0]["kind"] == "budget" and checks[0]["value"]["sector"] == "total"


def local_fallback(query, model, env, work, *, reason):
    started = time.monotonic()
    limit = min(started + FALLBACK_SECONDS, getattr(model, "case_deadline", float("inf")))
    stop = "fallback_deadline"
    requirements = None
    issues = {}
    plan = {}
    if started < limit:
        try:
            environment._set_tool_lang("en")
            candidate = decode_numpy_dict(solve(query, env))
            issues = environment_issues(query, candidate, itinerary_validator())
            requirements = TripRequirements(query, env).evaluate(candidate)
            # This path certifies a completely recognized, standalone total budget.
            if time.monotonic() >= limit:
                stop = "fallback_deadline"
            elif issues:
                stop = "fallback_environment_failed"
            elif not standalone_budget(query, requirements) or requirements["status"] == "UNRESOLVED":
                stop = "fallback_requirements_unresolved"
            elif requirements["status"] != "PASS":
                stop = "fallback_requirements_failed"
            else:
                plan = candidate
                stop = "local_fallback_verified"
        except Exception as exc:
            stop = "fallback_error"
            issues = {"fallback": [f"{type(exc).__name__}: {exc}"]}
    status = dict(
        stop=stop, translation_status=reason, selected_source="local_fallback" if plan else None,
        final_environment_pass=bool(plan), final_environment_checks=issues,
        visible_requirements=requirements, search_seconds=0, search_limit_seconds=None,
        fallback_seconds=time.monotonic() - started, fallback_limit_seconds=max(0, limit - started),
        all_generated_clauses_satisfied=False, timed_out=False,
    )
    save_json(work / "e03-status" / f"{query['uid']}.json", status)
    model.stats.update(local_fallback=int(bool(plan)), missing_cached_constraints=1)
    return plan


def live_nesy(query, model, env, work, search_seconds=300):
    from m1_full_methods import live_meal_nesy

    try:
        # The upstream entry changes the process streams before translation.
        with redirect_stdout(sys.stdout), redirect_stderr(sys.stderr):
            return live_meal_nesy(query, model, env, work, search_seconds)
    except (RemoteDisconnected, RuntimeError) as exc:
        if not isinstance(exc, RemoteDisconnected) and str(exc) != "RemoteDisconnected":
            raise
        if (work / "translations" / f"{query['uid']}.json").exists():
            raise
        return local_fallback(query, model, env, work, reason="translation_disconnected")


def install_live():
    """Use this E03 adapter with the existing bounded worker and broker."""
    import worker
    from budget10_methods import BudgetModel

    worker.Model = BudgetModel
    worker.nesy = live_nesy
    return worker.entry
