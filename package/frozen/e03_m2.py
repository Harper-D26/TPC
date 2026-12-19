"""E03 reliability replay using the same model clauses and per-query search budget."""
import argparse
from collections import Counter
from contextlib import redirect_stdout
from copy import deepcopy
from functools import cache
import hashlib
import json
import os
from pathlib import Path
import sys
import time
from unittest.mock import patch

if __name__ == "__main__":
    sys.path[:0] = [str(Path(__file__).parent), os.getcwd()]

from chinatravel.agent.nesy_agent import nesy_agent
from chinatravel.agent.nesy_agent.utils import TimeOutError
from chinatravel.agent.utils import decode_numpy_dict
from chinatravel.symbol_verification import commonsense_constraint as environment
from chinatravel.symbol_verification.concept_func import set_concept_func_lang
from jsonschema import Draft7Validator

from e03_dsl import CompiledClauses
from e03_meal_policy import MealStateRuleDrivenAgent
from e03_meal_replay import NoModel
from model_methods import save_json
from offline import solve as build_basic_itinerary
from plan_compile import ENV_RULES


class DiscardSearchTrace:
    def write(self, text):
        return len(text)

    def flush(self):
        pass


def environment_issues(query, plan, validator):
    if not validator.is_valid(plan):
        return {"schema": [e.message for e in validator.iter_errors(plan)]}
    days = plan["itinerary"]
    if len(days) != query["days"] or any(day["day"] != i or not day["activities"] for i, day in enumerate(days, 1)):
        return {"completion": ["Every requested day must contain activities and be consecutively numbered"]}
    if any(plan[field] != query[field] for field in ("people_number", "start_city", "target_city")):
        return {"completion": ["Itinerary metadata differs from the visible query"]}
    issues = {}
    for name in ENV_RULES:
        try:
            flags, messages = getattr(environment, name)(query, plan, verbose=False)
            if flags.iloc[0].sum():
                issues[name] = messages or [key for key, value in flags.iloc[0].items() if value]
        except Exception as error:
            issues[name] = [f"{type(error).__name__}: {error}"]
    return issues


class ReliableE03(MealStateRuleDrivenAgent):
    def __init__(self, clauses, validator, **kwargs):
        super().__init__(**kwargs)
        self.clauses = clauses
        self.validator = validator
        self.best = None
        self.best_rank = (-1, False)
        self.best_source = None
        self.completed_candidates = 0
        self.invalid_candidates = Counter()
        self.rejection_example = None
        self.duplicate_attractions = 0
        self.search_nodes = 0

    def check_deadline(self):
        if time.monotonic() >= self.deadline:
            raise TimeOutError()

    def dfs_poi(self, *args, **kwargs):
        self.check_deadline()
        return super().dfs_poi(*args, **kwargs)

    def collect_innercity_transport(self, *args, **kwargs):
        self.check_deadline()
        return super().collect_innercity_transport(*args, **kwargs)

    def collect_poi_info_all(self, city, poi_type):
        self.check_deadline()
        rows = super().collect_poi_info_all(city, poi_type)
        if poi_type == "attraction" and "name" in rows:
            # Itinerary JSON identifies attractions by name. Match the first
            # exact-name record used by the official environment check.
            canonical = rows.drop_duplicates(subset="name", keep="first").reset_index(drop=True)
            self.duplicate_attractions = len(rows) - len(canonical)
            return canonical
        return rows

    def select_next_poi_type(self, remaining, *args, **kwargs):
        preferred, eligible = super().select_next_poi_type(remaining, *args, **kwargs)
        if preferred in remaining:
            return preferred, [kind for kind in eligible if kind in remaining]
        # Upstream removes an exhausted type. Rebuilding the full list here
        # can select that type again and revisit the same exhausted branch.
        return remaining[0], remaining

    def consider(self, query, plan, source):
        self.check_deadline()
        candidate = decode_numpy_dict(plan)
        results = self.clauses.evaluate(candidate, protect_plan=True)
        rank = (sum(value is True for value in results), source == "search")
        if rank <= self.best_rank:
            return False, candidate
        issues = environment_issues(query, candidate, self.validator)
        self.check_deadline()
        if issues:
            self.invalid_candidates.update(issues.keys())
            if self.rejection_example is None:
                self.rejection_example = dict(source=source, checks=issues)
            return False, candidate
        self.best = deepcopy(candidate)
        self.best_rank = rank
        self.best_source = source
        return self.clauses.ready and all(results), candidate

    def constraints_validation(self, query, itinerary, poi_plan):
        self.completed_candidates += 1
        candidate = {field: query[field] for field in ("people_number", "start_city", "target_city")}
        candidate["itinerary"] = itinerary
        passed, candidate = self.consider(query, candidate, "search")
        return (True, candidate) if passed else (False, itinerary)

    def evaluate_for_reranking(self, programs, plan, verbose=False):
        self.check_deadline()
        if programs != self.clauses.programs:
            raise ValueError("Search received a different set of compiled clauses")
        return self.clauses.evaluate(plan)

    def search(self, query, cap, env):
        started = time.monotonic()
        self.TIME_CUT = cap
        self.deadline = started + cap
        stop = "exhausted"
        error = None
        seed_error = None
        try:
            # Reserve an independently checked complete candidate before DFS.
            # It is built from visible trip fields and current public tools.
            seed = build_basic_itinerary(query, env)
            self.consider(query, seed, "basic_itinerary")
        except TimeOutError:
            stop = "timeout"
        except Exception as exc:
            seed_error = f"{type(exc).__name__}: {exc}"
        if stop != "timeout" and self.clauses.ready:
            try:
                symbolic = dict(query, hard_logic_py=self.clauses.programs)
                with patch.object(nesy_agent, "evaluate_constraints_py", self.evaluate_for_reranking), \
                        redirect_stdout(DiscardSearchTrace()):
                    success, result = self.symbolic_search(symbolic)
                if success:
                    stop = "search_satisfied"
                elif result.get("error_info") == "TimeOutError" or time.monotonic() >= self.deadline:
                    stop = "timeout"
                else:
                    error = result.get("error_info")
            except TimeOutError:
                stop = "timeout"
            except Exception as exc:
                stop = "search_error"
                error = f"{type(exc).__name__}: {exc}"
        elif stop != "timeout":
            stop = "unresolved_translation"

        elapsed = time.monotonic() - started
        final_started = time.perf_counter()
        issues = environment_issues(query, self.best, self.validator) if self.best else {}
        plan = self.best if self.best and not issues else {}
        passed = self.clauses.evaluate(plan, protect_plan=True) if plan else []
        status = dict(
            stop=stop, search_seconds=elapsed, search_limit_seconds=cap, timed_out=stop == "timeout",
            search_nodes=int(self.search_nodes), completed_search_candidates=self.completed_candidates,
            duplicate_catalog_rows_collapsed=self.duplicate_attractions,
            final_environment_pass=bool(plan), final_environment_checks=issues,
            final_validation_seconds=time.perf_counter() - final_started,
            selected_source=self.best_source if plan else None, generated_clause_passes=passed,
            all_generated_clauses_satisfied=bool(plan) and self.clauses.ready and all(passed),
            unsatisfied_generated_clauses=[i for i, value in enumerate(passed) if value is False],
            unresolved_generated_clauses=[row["index"] for row in self.clauses.rows if row["error"]],
            candidate_rejections=dict(self.invalid_candidates), first_candidate_rejection=self.rejection_example,
            search_error=error, basic_itinerary_error=seed_error,
            clause_execution_errors=[dict(clause=index, error=kind, count=count)
                                     for (index, kind), count in self.clauses.errors.items()],
        )
        return plan, status


def replay(query, model, env, work, search_seconds=300):
    started = time.perf_counter()
    uid = query["uid"]
    config = json.loads((work / "job.json").read_text("utf-8"))
    item = config["replay_constraints"][uid]
    if item is None:
        # This attempt disconnected before a translation was saved.
        status = dict(stop="missing_cached_constraints", final_environment_pass=False,
                      selected_source=None, search_seconds=0, search_limit_seconds=None)
        save_json(work / "e03-status" / f"{uid}.json", status)
        model.stats["missing_cached_constraints"] = 1
        return {}

    source = work / "replay-translations" / f"{uid}.json"
    raw = source.read_bytes()
    if hashlib.sha256(raw).hexdigest() != item["sha256"]:
        raise ValueError("Cached constraint bytes differ from the replay manifest")
    translation = json.loads(raw)
    if any(translation.get(key) != value for key, value in query.items()):
        raise ValueError("Cached constraint metadata differs from the visible query")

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
    save_json(work / "compiled-dsl" / f"{uid}.json", dict(
        source_sha256=item["sha256"], ready=clauses.ready, error=clauses.translation_error, clauses=clauses.rows))
    validator = Draft7Validator(json.loads(Path("chinatravel/evaluation/output_schema.json").read_text("utf-8")))
    agent = ReliableE03(clauses, validator, env=env, backbone_llm=model, lang="en",
                        cache_dir=str(work / "cache"), log_dir=str(work / "logs"), debug=False)
    setup = time.perf_counter() - started
    plan, status = agent.search(query, item["search_seconds"], env)
    status.update(setup_seconds=setup, reused_constraint_sha256=item["sha256"])
    save_json(work / "e03-status" / f"{uid}.json", status)
    model.stats.update(reused_model_constraints=1, search_limit_seconds=item["search_seconds"],
                       search_timeout=int(status["timed_out"]), search_nodes=status["search_nodes"])
    return plan


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--split", required=True, choices=("targeted", "dev60"))
    args = parser.parse_args()
    work = Path(os.environ["TPC_BATCH_DIR"])
    import worker
    worker.Model = NoModel
    worker.nesy = replay
    worker.entry(work, "E03", args.split)


if __name__ == "__main__":
    # AppContainer uses the public runtime as its current directory.
    main()
