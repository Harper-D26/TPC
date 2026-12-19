"""E03 M3 replay: preserve the environment-qualified plan and verify its text."""
import argparse
from functools import partial
import json
import os
from pathlib import Path
import sys
import time
from unittest.mock import patch

if __name__ == "__main__":
    sys.path[:0] = [str(Path(__file__).parent), os.getcwd()]

import e03_m2_final as replay
from e03_m2_search import Round2E03
from e03_m3_ir import Requirements
from e03_m3_repair import repair
from e03_meal_replay import NoModel
from model_methods import save_json


REPAIR_SECONDS = 8


class SemanticSearch(Round2E03):
    def __init__(self, *args, requirements, **kwargs):
        super().__init__(*args, **kwargs)
        self.requirements = requirements

    def search(self, query, cap, env):
        req = self.requirements
        if not req.repairs:
            return super().search(query,cap,env)
        started = time.monotonic()
        reserve = min(REPAIR_SECONDS, cap/10)
        old_plan, status = super().search(query,cap-reserve,env)
        before = req.evaluate(old_plan)
        plan = old_plan
        status.update(legacy_stop=status["stop"], legacy_slice_limit_seconds=cap-reserve,
                      legacy_slice_timed_out=status["timed_out"], semantic_before=before["status"],
                      search_limit_seconds=cap)
        if before["status"] != "PASS":
            repair_started = time.monotonic()
            until = min(started+cap-0.1,repair_started+reserve)
            if until > repair_started:
                try:
                    found, reproduction = repair(query,env,self.validator,req,old_plan,until)
                except (KeyError,TypeError,ValueError) as error:
                    found, reproduction = None, {"error": f"{type(error).__name__}: {error}"}
                status["semantic_repair"] = dict(reproduction, seconds=time.monotonic()-repair_started)
                if found:
                    plan, tag = found
                    passed = self.clauses.evaluate(plan,protect_plan=True)
                    status.update(stop="semantic_recovered",
                                  selected_source=tag, timed_out=False,
                                  final_environment_pass=True, final_environment_checks={},
                                  generated_clause_passes=passed,
                                  all_generated_clauses_satisfied=self.clauses.ready and all(passed),
                                  unsatisfied_generated_clauses=[i for i,value in enumerate(passed) if value is False])
        verdict = req.evaluate(plan)["status"]
        if plan and verdict == "FAIL" and status["stop"] not in ("timeout","search_error"):
            status["stop"] = "semantic_failure"
        status["search_seconds"] = time.monotonic()-started
        return plan,status


class SemanticReplay(replay.Replay):
    def __call__(self, query, model, env, work, search_seconds=300):
        requirements = Requirements(query,env)
        with patch.object(replay,"Round2E03",partial(SemanticSearch,requirements=requirements)):
            plan = super().__call__(query,model,env,work,search_seconds)
        verdict = requirements.evaluate(plan)
        save_json(work/"semantic-check"/f"{query['uid']}.json",
                  dict(ir=requirements.ir.as_json(), result=verdict,
                       conclusion=verdict["status"] if requirements.focus else "OUT_OF_SCOPE"))
        return plan


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("--split",required=True)
    split=parser.parse_args().split
    work=Path(os.environ["TPC_BATCH_DIR"])
    config=json.loads((work/"job.json").read_text("utf-8"))
    import worker
    worker.Model=NoModel
    worker.nesy=SemanticReplay(config,float(os.environ["TPC_E03_DEADLINE"]))
    worker.entry(work,"E03",split)


if __name__=="__main__":
    main()
