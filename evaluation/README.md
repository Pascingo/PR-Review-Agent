# Task D: Evaluation

This folder contains Larissa's evaluation work. Existing project files are not modified.

## Dataset

`dataset.json` contains 27 fixed PR cases in two groups:

- **diff** (21 cases): the bug is visible in the changed lines.
  - 13 buggy PRs with one planted bug each, including an invalid Python syntax case
  - 8 clean PRs, some with changes that look suspicious but are correct (renames, a new None guard, a context manager), to measure false positives
- **context** (6 cases, `"group": "context"`): the change itself looks harmless, but it breaks code in another file of the repository, which the diff does not show.
  - 5 buggy PRs: a changed return type breaks a caller's `sum()`, a renamed parameter breaks a keyword call, a changed output breaks an existing test, a removed function is still imported, a lookup now returns `None` and a caller does not check it
  - 1 clean PR: a new optional parameter that keeps all callers working

The context group answers whether tools that look beyond the diff (`read_file`, `run_tests`) help. The summary reports detection and diagnosis rates per group under `by_group`.

Each buggy case contains only its planted bug. A second, unplanned problem (an unclosed file, a missing return) lets the model report a real issue that the scoring then counts as a wrong reason.

The runner materializes each case into a temporary repository and sends the unified diff to the existing review agent.

Results distinguish finding the right location from explaining the bug correctly. A location hit requires the matching file and a line within two lines of the planted line. A correct diagnosis additionally requires at least one case-specific reason signal in the message. Signals are specific phrases ("toctou", "traversal"), not words that appear in almost any message ("open", "path"). The category (bug, risk, style) is reported separately as `category_rate` and does not decide the diagnosis, since a race condition, for example, is both a bug and a risk. These are automatic proxy metrics, so examples should still be manually checked.

After changing the dataset or scoring rules, rerun each configuration before comparing its results with other runs. Result files from earlier versions use the previous scoring and dataset and cannot be compared.

## Security dataset (added after the group project)

`security_dataset.json` holds 10 cases in the group `security`, to measure whether the bandit hints (prompt v5) help. It is a separate file so the results of the 27 original cases stay comparable.

- 6 PRs with a security bug that bandit flags at medium or high severity: a shell command built from user input (`shell=True`), unpickling a cookie, `eval` on a user's formula, `yaml.load` with the unsafe loader on an upload, `verify=False` on a payment API call, passwords hashed with MD5
- 4 clean PRs that look suspicious: MD5 as a cache key, SHA-1 as an ETag, a server binding to `0.0.0.0` inside a container (bandit warns on all three), and `shell=True` with a fixed command (bandit only rates it low, so no hint)

The tests check which hints each case gets, so a result can be explained: every bug gets exactly one hint on its line, three clean cases get one false alarm.

Compare the same model with and without the hints:

```bash
python -m evaluation.evaluate --dataset evaluation/security_dataset.json --model MODEL_NAME --provider gemini --tools --output evaluation/results/security/MODEL-scan.json
python -m evaluation.evaluate --dataset evaluation/security_dataset.json --model MODEL_NAME --provider gemini --tools --no-security-scan --output evaluation/results/security/MODEL-no-scan.json
```

The hints help if the diagnosis rate rises without more false positives on the clean cases. Then rerun the 27 original cases with prompt v5, to check that nothing else got worse.

Each case also exists as a pull request on GitHub, marked "EVALUATION – DO NOT MERGE", to show a live review.

Result with gemini-3.5-flash-lite (with tools, 3 runs each): with and without the hints, all 18 bug reviews diagnosed the bug, the three bandit false alarms were never reported, and the fixed shell command was reported in every run (by the model itself, as it gets no hint). The hints do not change Gemini's results on these cases. Requests per PR (2.6 vs. 1.8) include attempts rejected by rate limits and do not show a real cost. Files: `results/security/gemini-scan.json`, `results/security/gemini-no-scan.json`.

Result with qwen2.5:7b (Ollama, with tools, 3 runs each): with the hints, 12 of 18 bug reviews diagnosed the bug (4 of 6 in every run), without them 10 of 18 (between 2 and 4 of 6 per run). On the clean cases, Qwen raised 6 false alarms in 12 reviews with the hints and 11 without. Qwen recognises `yaml.load` and `verify=False` in every run but names a line 3 lines too early, outside the ±2-line tolerance, so those reviews count as missed. Files: `results/security/qwen-scan.json`, `results/security/qwen-no-scan.json`.

## Repeated runs

LLM answers vary between runs, so one run cannot tell an improvement from luck. The runner therefore runs the whole dataset 3 times by default (`--repeat N` to change it). The summary holds the mean of each rate, with the lowest and highest run under `spread`. `per_case` shows how often each case was located and diagnosed, e.g. `"diagnosed": 2, "runs": 3`. Cases diagnosed in some runs but not all are printed at the end.

Treat a change as an improvement only if its mean is higher and the spreads barely overlap. A difference of one case in one run is noise.

## Rate limits and failed reviews

Free API tiers allow only a few requests per minute. The runner pauses 2 seconds between cases (`--delay S` to change it). If a review still fails temporarily (429 rate limit, 5xx busy, no connection), the case is retried after 15, 30 and 60 seconds, so at most about 2 minutes per case. An exhausted daily quota therefore ends the run quickly instead of hanging it.

A review that still fails is recorded with its `error` and left out of the quality rates (detection, diagnosis, false positives): it says nothing about the agent. The summary reports `completed` and `errors`; `per_case.runs` counts completed reviews only. Requests and runtime include failed attempts. If many reviews fail, rerun later instead of comparing the numbers.

## Run a live comparison

Create a `.env` file in the repository root as described in the main README, with `LLM_PROVIDER`, `LLM_MODEL`, and the matching provider API key. The runner loads that file automatically. Environment variables already set in the shell take precedence.

Run one model/tools configuration:

```bash
python -m evaluation.evaluate --model MODEL_NAME --provider gemini --tools --output evaluation/results/final/MODEL-tools.json
python -m evaluation.evaluate --model MODEL_NAME --provider gemini --no-tools --output evaluation/results/final/MODEL-no-tools.json
```

The script uses `LLM_PROVIDER`, `LLM_MODEL`, `LLM_BASE_URL`, and the provider-specific API key environment variable unless command-line values are supplied.

## Metrics

Each run reports:

- location detection rate and diagnosis rate
- false positives per PR
- findings at the right location with an incorrect reason
- LLM requests per PR
- runtime per PR
- per-PR findings and errors
- provider, model, and tools configuration

Raw agent traces are written below `evaluation/traces/` for failed and successful runs.

## Tests

```bash
python -m pytest evaluation/test_evaluation.py -q
```
