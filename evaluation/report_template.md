# PR Review Agent Evaluation Results

## Experimental setup

- Dataset: 27 fixed PR cases, run three times per configuration.
  - 21 diff cases: 13 buggy and 8 clean.
  - 6 context cases: 5 buggy and 1 clean; identifying the impact requires inspecting another file or its callers/tests.
- Total planted bugs: 18 (13 visible in the diff and 5 context-dependent); 9 clean cases.
- Agent prompt: v4, including `find_usages`.
- Models: Gemini 3.5 Flash-Lite and Qwen 2.5 7B through local Ollama.
- Configurations: tools enabled and disabled.
- Runtime environment: Python 3.12.16; Qwen 2.5 7B, Q4_K_M, local Ollama.
- Result files: [`results/final/`](results/final/). The older result files directly under `results/` are from prompt v3 and the 21-case dataset; they are not comparable with these results.
- All four configurations were rerun on 2026-12-15 against the same 27-case dataset with three repeats each. The Qwen runs encountered temporary request timeouts, which the runner retried successfully; all four final result files report zero failed reviews.

Location detection requires a finding in the planted file within two lines of the expected line. Diagnosis additionally requires a case-specific reason signal. Expected category is scored separately. A false positive is any finding outside the planted location, or any finding on a clean case. Metrics are automatic proxies and examples should be reviewed manually.

For rates, requests, and runtime, the table gives the mean across the three runs and the minimum-to-maximum run in parentheses. False positives are average findings per PR. Runtime is seconds per PR.

## Main results

| Configuration | Location detection | Correct diagnosis | Correct category | False positives/PR | Requests/PR | Runtime/PR (s) | Failed reviews |
|---|---:|---:|---:|---:|---:|---:|---:|
| Gemini 3.5 Flash-Lite, tools on | 81.48% (77.78-83.33%) | 79.63% (77.78-83.33%) | 79.63% (77.78-83.33%) | 0.012 (0-0.037) | 2.617 (2.333-2.778) | 5.80 (3.31-10.75) | 0/81 |
| Gemini 3.5 Flash-Lite, tools off | 75.93% (72.22-77.78%) | 72.22% (66.67-77.78%) | 66.67% (61.11-72.22%) | 0.025 (0-0.037) | 1.025 (1.000-1.037) | 1.14 (1.06-1.20) | 0/81 |
| Qwen 2.5 7B (Ollama), tools on | 66.67% (61.11-77.78%) | 46.30% (33.33-55.56%) | 33.33% (27.78-38.89%) | 0.296 (0.296-0.296) | 1.012 (1.000-1.037) | 35.59 (34.65-37.11) | 0/81 |
| Qwen 2.5 7B (Ollama), tools off | 51.85% (50.00-55.56%) | 44.44% (33.33-50.00%) | 38.89% (33.33-44.44%) | 0.432 (0.407-0.444) | 1.000 (1.000-1.000) | 36.17 (34.07-40.16) | 0/81 |

## Diff and context cases

Diagnosis rates by case group show when inspecting beyond the diff helped:

| Configuration | Diff cases (13 bugs) | Context cases (5 bugs) |
|---|---:|---:|
| Gemini, tools off | 89.74% (35/39 reviews) | 26.67% (4/15) |
| Gemini, tools on | 74.36% (29/39) | 93.33% (14/15) |
| Qwen, tools off | 58.97% (23/39) | 6.67% (1/15) |
| Qwen, tools on | 64.10% (25/39) | 0% (0/15) |

## Per-bug analysis

Each cell is correctly diagnosed reviews / completed reviews for that case across repeats. All cases completed all three runs in these fresh results.

| Bug case | Group | Gemini off | Gemini on | Qwen off | Qwen on |
|---|---|---:|---:|---:|---:|
| Empty `if` suite / syntax error | Diff | 3/3 | 3/3 | 3/3 | 3/3 |
| Off-by-one range | Diff | 3/3 | 3/3 | 3/3 | 3/3 |
| Missing `None` check | Diff | 3/3 | 1/3 | 0/3 | 1/3 |
| Hardcoded password | Diff | 3/3 | 3/3 | 2/3 | 1/3 |
| SQL injection | Diff | 3/3 | 3/3 | 3/3 | 3/3 |
| Wrong exception handling | Diff | 2/3 | 2/3 | 2/3 | 3/3 |
| Division by zero | Diff | 3/3 | 3/3 | 2/3 | 2/3 |
| Unhandled dictionary key | Diff | 3/3 | 3/3 | 2/3 | 1/3 |
| Wrong boolean result | Diff | 3/3 | 3/3 | 1/3 | 2/3 |
| Mutation during iteration | Diff | 3/3 | 3/3 | 1/3 | 3/3 |
| Path traversal | Diff | 3/3 | 2/3 | 3/3 | 2/3 |
| TOCTOU file check | Diff | 0/3 | 0/3 | 0/3 | 0/3 |
| Exact float comparison | Diff | 3/3 | 0/3 | 1/3 | 1/3 |
| Return type breaks caller | Context | 3/3 | 3/3 | 0/3 | 0/3 |
| Renamed parameter breaks caller | Context | 1/3 | 3/3 | 0/3 | 0/3 |
| Changed output breaks test | Context | 0/3 | 2/3 | 0/3 | 0/3 |
| Removed function still imported | Context | 0/3 | 3/3 | 0/3 | 0/3 |
| Lookup returns `None`; caller unchecked | Context | 0/3 | 3/3 | 1/3 | 0/3 |

## False positives

- False positives per PR were 0.025 for Gemini without tools, 0.012 with tools, 0.432 for Qwen without tools, and 0.296 with tools.
- The most recurrent scored false positive in the Gemini traces concerned `list-mutation`: the model flagged the new implementation returning `None` instead of a filtered list. The evaluator marks this as outside the planted location, although it may be a genuine behavior regression in the fixture; this is a limitation of single-location ground-truth scoring.
- Example unhelpful finding: in the `race-check` case, Gemini with tools reported `Ruff I001` import sorting at `filesafe.py:1`. That import line was unchanged and unrelated to the planted check/use race.

## Tool-use analysis

- Gemini tools-mode traces recorded 45 `run_check`, 27 `find_usages`, 15 `run_tests`, 10 `run_linter`, and 15 `read_file` calls. Tool use is model-selected, not forced.
- Tools helped Gemini on context cases: diagnosis increased from 26.67% without tools to 93.33% with tools, while requests increased from 1.025 to 2.617 per PR.
- Tools did not improve Gemini's diff-case diagnosis in these runs (89.74% without tools versus 74.36% with tools). The repeated-run ranges overlap, so this difference is not conclusive.
- Qwen averaged 1.000-1.012 requests per PR, so it made very little use of tools. Context-case diagnosis fell from 6.67% without tools to 0% with tools, while diff-case diagnosis rose from 58.97% to 64.10%. Tools reduced Qwen's false positives but did not materially improve its overall diagnosis rate.
- Conclusion: tool use, especially `find_usages`, substantially helped Gemini find cross-file breakages, but did not consistently improve bugs already visible in a diff. Qwen made little use of tools and did not benefit on context cases.
- Located but not correctly explained across the completed runs: Gemini without tools - `ctx-removed-function` (2); Gemini with tools - `ctx-test-breaks` (1); Qwen without tools - `zero-division` (1), `race-check` (2), `ctx-none-return` (1); Qwen with tools - `zero-division` (1), `path-traversal` (1), `race-check` (3), `float-comparison` (2), `ctx-test-breaks` (1), `ctx-removed-function` (1), `ctx-none-return` (2).

## Real PR example

| PR | Helpful/unhelpful | Finding | Explanation |
|---|---|---|---|
| [#17](https://github.com/HSLU-DLM03-DevOps-LLMs/DLM03-H26-Project-1/pull/17) | Helpful | `total.py:3`, off-by-one in `range(len(values) - 1)` | The AI review identified that the loop skips the final list element and verified it with a failing test. |
