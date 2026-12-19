# E03 travel-planning Harness

Run on Linux x86_64 with CPython 3.12.13 and pip. Change to the directory containing `release.json`. Stage the organizer's English queries under `chinatravel/data/en/<split>/`, the UID list under `chinatravel/evaluation/default_splits/<split>.txt` and the organizer's `database` and `database_en` under `chinatravel/environment/`. Each input contains uid, nature_language, days, people_number, start_city and target_city.

```sh
python agent_env/scripts/solve_script_with_harness.py --method team --split sample
```

The first launch verifies the bundled wheels and installs them offline under the user's cache. Each final itinerary is published atomically to `results/<method>/<uid>.json`. Per-query receipts and a batch receipt are in `.harness-runs/<method>/<split>/`. Restart with the same arguments to resume.

The shipped configuration uses local English parsing, four single-threaded workers and a five-hour batch limit. To select the optional loopback Chat Completions adapter, set `translation` to `loopback` in `harness-config.json`. Its defaults are `http://127.0.0.1:30000/v1` and `Qwen3.6-27B`. Each physical attempt is counted before dispatch. The local method requires no model service. The registration and reference translations used by the external migration test are kept by the test operator.

M6 R2 persists the original batch deadline, assigned search ceilings and verified outputs. The default search policy and concurrency are recorded in harness-config.json. The standard command resumes an interrupted batch with the remaining original budget.
