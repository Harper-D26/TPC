"""Round-two E03 offline entry with the original per-query search limits."""
import argparse
from functools import partial
import json
import os
from pathlib import Path
import sys
from unittest.mock import patch

if __name__ == "__main__":
    sys.path[:0] = [str(Path(__file__).parent), os.getcwd()]

import e03_m2 as previous
from e03_m2_local import local_fallback
from e03_meal_replay import NoModel


def replay(query, model, env, work, search_seconds=300):
    config = json.loads((work / "job.json").read_text("utf-8"))
    if config["replay_constraints"][query["uid"]] is None:
        return local_fallback(query, model, env, work, reason="missing_cached_constraints")

    from e03_m2_search import Round2E03

    factory = partial(Round2E03, early_stop=config["early_stop"], schedule_required=config["schedule_required"])
    with patch.object(previous, "ReliableE03", factory):
        return previous.replay(query, model, env, work, search_seconds)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--split", required=True)
    args = parser.parse_args()
    work = Path(os.environ["TPC_BATCH_DIR"])
    import worker

    worker.Model = NoModel
    worker.nesy = replay
    worker.entry(work, "E03", args.split)


if __name__ == "__main__":
    main()
