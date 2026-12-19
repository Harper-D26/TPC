"""E09. Use at most one slot of the next beam early on a validated gain."""
from collections import Counter
import time

from e03_m4_layout import (MAX_DEPTH, Neighborhood, environment_issues, hashed,
                           objective, passed_branches, prior_rank, walk_stats)


def gain_first_search(q, seed, env, req, validator, seconds, algorithm, archive=False):
    if algorithm != "bounded":
        raise ValueError("E09 requires the three-parent bounded beam")
    started = time.monotonic()
    deadline = started + seconds
    initial = req.evaluate(seed)
    initial_metrics = walk_stats(seed)
    key = hashed(seed)
    first_score = objective(initial_metrics, initial)
    best, best_key, best_score = seed, key, first_score
    first_gain, best_at = None, 0.
    records, reasons = {}, Counter()
    plans = {} if archive else None

    def keep(k, plan, reason, metric, verdict, valid, move, parent):
        row = dict(key=k, source=move, parent=parent, reason=reason,
                   seconds=time.monotonic()-started, preference=metric["preference"],
                   walking=metric["total_km"], max_walk=metric["max_leg"], eligible=valid)
        if verdict:
            row.update(text=verdict["status"], cents=verdict["ledger_cents"]["total"])
            if valid:
                row.update(new_rank=objective(metric, verdict), old_rank=prior_rank(req, verdict, metric))
        records[k] = row
        reasons[reason] += 1
        if plans is not None:
            plans[k] = plan

    keep(key, seed, "incumbent", initial_metrics, initial, True, "prefix", None)
    local = Neighborhood(q, req, env, initial, deadline)
    layers = [[] for _ in range(MAX_DEPTH + 1)]
    layers[0].append((first_score, key, seed, initial_metrics))
    expanded = [set() for _ in range(MAX_DEPTH)]

    def expand(depth, parent):
        nonlocal best, best_key, best_score, first_gain, best_at
        _, pk, plan, metric = parent
        expanded[depth].add(pk)
        for child, move in local.proposals(plan, metric):
            local.check()
            ck = hashed(child)
            if ck in records:
                continue
            cm = walk_stats(child)
            if cm["over10"]:
                keep(ck, child, "long_walk", cm, None, False, move, pk)
                continue
            verdict = req.evaluate(child)
            if verdict["status"] != "PASS" or not local.branches <= passed_branches(verdict):
                keep(ck, child, "public_constraint", cm, verdict, False, move, pk)
                continue
            issues = environment_issues(q, child, validator)
            if issues:
                keep(ck, child, "environment:"+",".join(issues), cm, verdict, False, move, pk)
                continue
            if time.monotonic() >= deadline:
                keep(ck, child, "arrived_after_deadline", cm, verdict, False, move, pk)
                raise TimeoutError("Validation exceeded local deadline")
            value = objective(cm, verdict)
            keep(ck, child, "accepted", cm, verdict, True, move, pk)
            if value > best_score:
                best, best_key, best_score = child, ck, value
                best_at = time.monotonic()-started
                if first_gain is None and value[0] > first_score[0]:
                    first_gain = best_at
            if value >= first_score:
                layers[depth+1].append((value, ck, child, cm))

    width = 3
    early = []
    cutoff = False
    try:
        if initial["status"] == "PASS":
            for depth in range(MAX_DEPTH):
                ordered = sorted(layers[depth], key=lambda item: item[:2], reverse=True)
                pending = [x for x in ordered if x[1] not in expanded[depth]][:width-len(expanded[depth])]
                for i, parent in enumerate(pending):
                    expand(depth, parent)
                    if (i == 0 and len(pending) > 1 and depth+1 < MAX_DEPTH
                            and layers[depth+1] and not expanded[depth+1]):
                        child = max(layers[depth+1], key=lambda item: item[:2])
                        if child[0][0] > parent[0][0]:
                            early.append(dict(depth=depth+1, key=child[1]))
                            expand(depth+1, child)
    except TimeoutError:
        cutoff = True
    eligible = [row for row in records.values() if row["eligible"]]
    old = max(eligible, key=lambda row: row["old_rank"])
    return best, dict(algorithm="bounded_gain_first", limit=seconds, seconds=time.monotonic()-started,
                      deadline_reached=cutoff, prefix=key, selected=best_key, old_selection=old["key"],
                      first_gain=first_gain, best_at=best_at, levels=sum(bool(v) for v in expanded),
                      expanded_per_level=[len(v) for v in expanded], early=early, eligible=len(eligible),
                      unique=len(records), rejections=dict(reasons), skipped_slots=dict(local.rejects),
                      records=list(records.values()), plans=plans)
