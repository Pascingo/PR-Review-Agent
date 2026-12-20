# PR Review Agent

An LLM-based agent that reviews every pull request automatically. It reads the changes, checks suspected bugs with real tools (linter, tests, its own verification tests), posts its findings as comments on the changed lines, and sends a short summary to the team's Telegram group.

> **About this repository.** This is my personal continuation of a group project. The original was built by a team of four for the module **DLM03 – DevOps and LLMs** at HSLU (autumn 2026) and handed in on 18 December 2026. The [first section](#changes-since-the-group-project) describes what I added afterwards. Everything below [Original group project](#original-group-project) is the group's work, unchanged since the hand-in.

---

## Changes since the group project

| Change | What it does | Affects original sections |
|---|---|---|
| [Own repository](#own-repository) | The Action reviews PRs in the repository it runs in | 11 |
| [Docker sandbox for the tools](#docker-sandbox-for-the-tools) | The PR's tests and the model's checks run in a locked-down container | 4, 9, 11, 12, 13, 14 |
| [Security scan with bandit](#security-scan-with-bandit) | Insecure patterns on the added lines go to the model as hints (prompt v5) | 3, 6, 9 |

Where these changes and an original section disagree, this section is current.

### Own repository

The project moved from the course organisation to this repository. The Action now passes its own repository to `scripts/review_pr.py` (`--owner`, `--repo`), so a copy of this project reviews and posts in its own repository, not the original one. Without these options, the script uses `Pascingo/PR-Review-Agent`.

### Docker sandbox for the tools

**Why.** `run_tests` executes code from the pull request, and `run_check` executes a test the model wrote, which a malicious PR can influence. In the group project, that code got no API keys, but otherwise ran with the reviewer's rights: it could read files outside the repository, use the network or exhaust the machine ([original section 13](#13-security)).

**What changed.** With `TOOL_SANDBOX=docker`, `run_linter`, `run_tests` and `run_check` run in a Docker container. The container has:

- no network, so the code cannot send anything anywhere
- the repository mounted read-only, a read-only file system apart from a small `/tmp`, and `.env` replaced by an empty file
- no secrets: only `HOME` and `PYTHONDONTWRITEBYTECODE` are set
- a non-root user, no Linux capabilities, no privilege escalation
- limits of 1 GB memory, 1 CPU and 128 processes, plus the existing timeouts; a timed-out container is removed

If the sandbox is switched on but Docker or the image is missing, the review stops with an error instead of running the code unprotected. `read_file`, `find_usages` and the syntax check do not execute code and still run directly.

**How to see that it was used.**

- The log starts every review with tools with `Tool sandbox: docker (pr-review-sandbox:latest)`, or `Tool sandbox: off, commands run on the host`.
- Every command in the container adds a line like `sandbox: pytest -> exit 1 in 2.3 s (pr-review-check-…)`. No such line means the model used no tool that runs code in that review.
- The summary posted on GitHub ends with `Tools ran: Docker sandbox` or `Tools ran: on the host`.

**Setup.** Start Docker, build the image once, and set `TOOL_SANDBOX=docker` in `.env`:

```bash
docker build -t pr-review-sandbox sandbox
```

Rebuild the image when `sandbox/Dockerfile` changes.

| Variable | Description | Default |
|---|---|---|
| `TOOL_SANDBOX` | `docker` runs the tools' commands in the sandbox | not set: on the host, as in the group project |
| `TOOL_SANDBOX_IMAGE` | Sandbox image name | `pr-review-sandbox:latest` |

**GitHub Action.** The workflow builds the image from `main` and sets `TOOL_SANDBOX=docker`, so every review in the Action uses the sandbox, and a PR cannot change its own sandbox.

**Files.**

| File | Content |
|---|---|
| `pr_reviewer/backend/sandbox.py` | Builds the `docker run` command, checks that the image exists, removes timed-out containers |
| `pr_reviewer/backend/tools.py` | `Toolbox._run` uses the sandbox when one is configured |
| `pr_reviewer/backend/agent.py` | Checks the sandbox once before a review with tools, logs where the tools run |
| `pr_reviewer/github/comments.py` | Adds where the tools ran to the summary |
| `sandbox/Dockerfile` | Python 3.12 with pytest, ruff, bandit and this project's dependencies, non-root user |
| `tests/test_sandbox.py` | 19 tests, see below |

**Tests.** The 19 new tests check every restriction in the `docker run` command, that a timed-out container is removed, and that a missing sandbox stops the review. 8 of them start real containers and check that the code has no network, cannot write to the repository, cannot read files outside it, sees an empty `.env`, gets no secrets and does not run as root. Those 8 are skipped if Docker or the image is missing.

**Limits.**

- The container has no network, so it cannot install packages. The image contains this project's dependencies; tests of a repository that needs others fail with an `ImportError`, which `run_check` reports as `BROKEN` (no evidence), never as a demonstrated bug.
- A container is strong isolation, not a guarantee: it shares the host's kernel. The Action therefore still skips PRs from forks.

### Security scan with bandit

**Why.** The prompt asks for security risks (`risk`: shell or SQL injection, unsafe input handling, hard-coded secrets), but the model finds them only if it notices them in the diff. [bandit](https://bandit.readthedocs.io) finds such patterns reliably and for free. It reads the code without running it.

**What changed.** Before the LLM, like the syntax check ([original section 3](#3-how-a-review-works)), bandit scans the changed Python files:

- Only hits on lines the PR **adds** are kept. The review is about the change, not old code.
- Only medium and high severity. Low-severity hits are mostly noise, and `assert` (B101) is always skipped because tests need it.
- At most 10 hits go into the prompt, as hints: `runner.py:5: [B602, HIGH] subprocess call with shell=True identified, security issue.`

bandit matches patterns without knowing where the data comes from, so many hits are harmless in context (`shell=True` with a fixed command, for example). The model is therefore told that the hints are often false alarms. It checks each one in the code and reports it as a `risk` only if it is really unsafe there. Unlike the syntax check, a hint never becomes a finding by itself.

This changes the prompt, so `PROMPT_VERSION` is now `5`. Without hits, the prompt is the same as v4. bandit runs with the other tools' commands, so in the sandbox when it is on. If bandit fails, the review continues without hints.

**Turning it off.** `AgentConfig(security_scan=False)` skips the scan, so the evaluation can compare reviews with and without the hints. For that, `evaluation/security_dataset.json` adds 10 security cases (6 bugs, 4 clean look-alikes), and the runner has the option `--no-security-scan`; see the [evaluation README](evaluation/README.md#security-dataset-added-after-the-group-project).

**Result (gemini-3.5-flash-lite, with tools, 3 runs each, 20 Dec 2026).** The hints made no measurable difference:

| | With bandit hints | Without |
|---|---|---|
| Security bugs diagnosed | 18 / 18 (100 %) | 18 / 18 (100 %) |
| False alarms on the 3 clean cases bandit warns about | 0 / 9 | 0 / 9 |
| False alarm on `shell=True` with a fixed command (no hint) | 3 / 3 | 3 / 3 |
| Requests per PR | 2.6 | 1.8 |

- The model knows these well-known patterns without help. It also ignored every bandit false alarm, so the hints do no harm.
- Its only false alarm, a fixed shell command, came from the model itself, without a hint.
- The request numbers include attempts rejected by rate limits (429), which hit the run with hints more often, so they do not show a real cost.

**Result with a weaker model (qwen2.5:7b via Ollama, local, with tools, 3 runs each, 20 Dec 2026).** Here the hints help, mostly against false alarms:

| | With bandit hints | Without |
|---|---|---|
| Security bugs diagnosed | 12 / 18 (67 %, the same in all runs) | 10 / 18 (56 %, runs between 33 and 67 %) |
| False alarms on clean cases (12 reviews) | 6 | 11 |
| Requests per PR | 1.2 | 1.1 |

- With the hints, Qwen reported the MD5 cache key and the SHA-1 ETag less often (3 of 6 reviews instead of 6 of 6) and its results were stable across runs.
- More bugs diagnosed (12 vs. 10) is only a tendency: the runs without hints reach the same 67 % at best.
- Most "missed" bugs are a line-number problem, not a recognition problem: Qwen explains `yaml.load` and `verify=False` correctly in every run, with and without hints, but names a line 3 lines too early. The scoring only accepts ±2 lines, so these count as false alarms on buggy cases. This happens even though the hint names the right line.
- Larger diffs, where a pattern is easier to overlook, are still untested.
- The results are in `evaluation/results/security/` (`gemini-*` and `qwen-*`).

**Files.**

| File | Content |
|---|---|
| `pr_reviewer/backend/tools.py` | `Toolbox.security_hints`: runs bandit, keeps hits on added lines |
| `pr_reviewer/backend/agent.py` | `_added_lines` from the diff, the hints in the prompt, `security_scan` |
| `pr_reviewer/backend/prompts.py` | `security_hints_prompt`, `PROMPT_VERSION = "5"` |
| `environment.yaml`, `sandbox/Dockerfile` | bandit installed |
| `tests/test_security_hints.py` | 23 tests, see below |

**Tests.** The 23 new tests check:

- which lines count as added
- that bandit reports `shell=True` on an added line but not on an unchanged one, and never reports asserts or low severity
- that blocked and missing files are not scanned, that the report is read even with warnings before or after it, and that a failing bandit gives no hints
- that the hints reach the prompt and can be switched off
- the log lines, and the "Tools ran" line in the summary
- bandit inside a real container, which is skipped without Docker

With these and the sandbox tests, `python -m pytest -q tests evaluation` runs 206 tests (166 in `tests/`).

---

## Original group project

*From here on: the original group project, as handed in on 18 Dec 2026.*

Course project for **DLM03 – DevOps and LLMs** at HSLU (autumn 2026). Goals, scope and timeline are in [Milestone1_PROJECT_DESCRIPTION.md](Milestone1_PROJECT_DESCRIPTION.md).

The review is **advisory only**: the agent never approves, blocks, merges or pushes code. People keep the final decision.

## Contents

1. [Overview](#1-overview)
2. [Architecture](#2-architecture)
3. [How a review works](#3-how-a-review-works)
4. [Tools](#4-tools)
5. [Findings, verification and confidence](#5-findings-verification-and-confidence)
6. [Prompt design and versions](#6-prompt-design-and-versions)
7. [Evaluation](#7-evaluation)
8. [What we improved: from PR #8 to prompt v4](#8-what-we-improved-from-pr-8-to-prompt-v4)
9. [Setup](#9-setup)
10. [Usage](#10-usage)
11. [GitHub Action](#11-github-action)
12. [Tests](#12-tests)
13. [Security](#13-security)
14. [Known limitations](#14-known-limitations)
15. [Team](#15-team)

---

## 1. Overview

### Problem

Code review is mandatory in team projects, but it is slow and uneven. Reviewers wait, skim large diffs and miss simple bugs such as a missing `None` check or a hardcoded password. An automated first pass gives authors feedback within minutes and lets human reviewers focus on design questions.

### What the system does

```mermaid
flowchart LR
    PR["Pull request<br/>opened"] --> GA["GitHub Action"]
    GA --> DIFF["Fetch diff<br/>(GitHub MCP, read-only)"]
    DIFF --> AG["Review agent"]
    AG <--> LLM["LLM<br/>OpenAI-compatible API"]
    AG <-->|tool calls| T["Tools<br/>read_file · find_usages · run_linter<br/>run_tests · run_check"]
    AG --> C["Inline comments<br/>+ summary on the PR"]
    AG --> TG["Telegram<br/>short team summary"]
```

1. A developer opens a pull request.
2. The GitHub Action starts the reviewer.
3. The reviewer fetches the diff and a copy of the PR's files.
4. The agent reviews the diff with an LLM. When it needs more context or proof, it calls tools.
5. Findings on changed lines become inline comments; everything else goes into the review summary.
6. A summary goes to Telegram: a first line like `PR #12: 2 possible bugs, 1 style hint`, a link to the PR, the up to 5 most severe findings (file, line, severity, shortened message), the review's summary and the model, steps and duration.

### Example finding (illustrative, as posted on GitHub)

> **BUG, high severity** (confidence 100%, verified by a failing test)
>
> `sum_total` skips the last element: `range(len(values) - 1)` stops one index early, so `sum_total([1, 2, 3])` returns 3 instead of 6.
>
> Test: *(the pytest test the agent wrote)* · Output: *(the failing pytest output)*

Each finding has a **category** (`bug`, `risk`, `style`), a **severity** (`low`, `medium`, `high`), a **confidence** between 0 and 1, and whether it was **verified** by a failing test.

---

## 2. Architecture

The whole system is one Python package, started by a GitHub Action. No server or database is needed.

| Component | Files | Responsibility |
|---|---|---|
| Agent loop | `pr_reviewer/backend/agent.py` | Runs the conversation with the LLM, executes tool calls, validates the JSON answer, applies verification, the confidence cap and the syntax check, saves traces |
| LLM backend | `pr_reviewer/backend/llm_backend.py` | One configurable connection to any OpenAI-compatible API (Gemini, OpenAI, Ollama, llama.cpp) |
| Prompts | `pr_reviewer/backend/prompts.py` | Review rules, tool instructions, answer format, `PROMPT_VERSION` |
| Data models | `pr_reviewer/backend/models.py` | `Finding`, `Review`, `ReviewResult`, `Evidence` (Pydantic) |
| Tools | `pr_reviewer/backend/tools.py` | `read_file`, `find_usages`, `run_linter`, `run_tests`, `run_check`, syntax check; path safety |
| GitHub client | `pr_reviewer/github/mcp_client.py` | Fetches the diff and posts the review through the GitHub MCP server |
| Comments | `pr_reviewer/github/comments.py` | Maps findings to diff lines, formats comments and summary |
| Review script | `scripts/review_pr.py` | One end-to-end review of a PR; waits when the LLM is busy; posts only with `--post` |
| Telegram | `scripts/telegram_notify.py` | Sends the summary after a review was posted, or a short message if none was posted |
| GitHub Action | `.github/workflows/pr-review.yml` | Starts a review when a PR is opened |
| Evaluation | `evaluation/` | 27 test PRs, scoring, repeated runs, results |

```
pr_reviewer/
├── backend/
│   ├── agent.py          # agent loop, verification, confidence cap, syntax check, traces
│   ├── llm_backend.py    # configurable OpenAI-compatible connection
│   ├── models.py         # Finding, Review, ReviewResult, Evidence
│   ├── prompts.py        # system prompt, answer format, PROMPT_VERSION
│   └── tools.py          # read_file, find_usages, run_linter, run_tests, run_check, syntax_issues
└── github/
    ├── comments.py       # findings -> inline comments + summary
    └── mcp_client.py     # fetch diff, post review (GitHub MCP server)
scripts/
├── check_tool_calling.py # does a model support tool calling?
├── review_pr.py          # review one PR, post with --post
└── telegram_notify.py    # Telegram summary
evaluation/
├── dataset.json          # 27 test PRs (18 with a planted bug, 9 clean)
├── evaluate.py           # runner and scoring
├── test_evaluation.py    # tests for the scoring and the dataset
├── results/final/        # final results (prompt v4, 27 cases)
├── results/              # earlier results (prompt v3)
├── report_template.md    # evaluation report with the final results
└── README.md             # evaluation details
tests/                    # unit tests with a fake LLM and a fake GitHub
.github/workflows/
└── pr-review.yml         # GitHub Action
```

---

## 3. How a review works

```mermaid
flowchart TD
    A["PR diff + PR files"] --> S["1 · Syntax check<br/>parse changed .py files"]
    S --> P["2 · Prompt<br/>rules + diff (+ parser errors)"]
    P --> L{"3 · LLM answers"}
    L -->|tool call| T["run tool,<br/>send result back"]
    T --> L
    L -->|JSON text| V["4 · Validate JSON<br/>(one correction round)"]
    V --> C["5 · Verification + confidence cap"]
    C --> Y["6 · Syntax errors override<br/>conflicting bug findings"]
    Y --> R["Review result"]
```

1. **Syntax check (no LLM).** Every changed Python file is parsed with `ast.parse`, without running it. Parser errors such as `IndentationError` are confirmed facts.
2. **Prompt.** The agent sends the system prompt (rules, tools, answer format) and the diff, marked as data. Confirmed parser errors are added, with the instruction not to replace them with a guessed explanation.
3. **Tool loop (at most 5 steps).** If the model asks for tools, the agent runs them and sends the results back. After the step limit, the model must answer without tools, so a review always ends.
4. **Validation.** The answer is parsed into a `Review` with Pydantic. If it does not fit the format, the exact validation error is sent back once for correction.
5. **Verification and confidence cap.** Findings that point to a failing `run_check` are marked `verified`, with the test as evidence. All other findings are capped at 70% confidence (see [section 5](#5-findings-verification-and-confidence)).
6. **Syntax errors win.** A parser error replaces *bug* findings within two lines of it, since code that does not parse cannot behave the way the model guessed. Risk and style findings nearby are kept, and so is the model's summary unless it described the replaced bug.

Every run is saved as a JSON **trace** (`traces/`): provider, model, prompt version, number of requests, duration and the full conversation including tool calls. Traces are written even when a review fails, and never contain API keys.

---

## 4. Tools

| Tool | What it does | When the model should use it |
|---|---|---|
| `read_file(path)` | Returns a file with line numbers | To see the code around a change |
| `find_usages(name)` | Lists every line in the repository's Python files that uses a name (`file:line: code`, at most 50) | When a change renames or removes something, or changes a function's parameters, return value or errors: the code that breaks is then in a caller or a test elsewhere |
| `run_linter(path)` | Runs `ruff` on a file or folder | For changed Python files; a clean result does not mean the logic is correct |
| `run_tests()` | Runs the project's test suite with `pytest` (stops at the first failure) | Only when existing behaviour may break; slow |
| `run_check(test_code)` | Runs a small pytest test written by the model and records the outcome under an id like `check_1` | To prove a suspected bug |

`run_check` has three outcomes:

| Outcome | Meaning |
|---|---|
| `FAILED` | The test asserted the correct behaviour and failed: the bug is demonstrated. The finding can reference this check id. |
| `PASSED` | The code behaves as the test expects. This only refutes the suspicion if the test asserted the *correct* behaviour. |
| `BROKEN` | The test itself could not run (syntax error, missing import, no test found): no evidence either way. |

All tools run inside the repository under review, with timeouts (120 s for commands, 30 s per check) and truncated output. Errors are returned to the model as text instead of crashing the review. The verification test file is deleted afterwards, so the repository is left as it was.

---

## 5. Findings, verification and confidence

LLMs like to be "100% sure". Our first real test (PR #8, see [section 8](#8-what-we-improved-from-pr-8-to-prompt-v4)) gave a wrong reason with 100% confidence three times out of three. Three rules make confidence and verification trustworthy:

- **Only the agent sets `verified`.** The model only names a `check_id`. The agent looks that id up in its own record of checks that really ran. A finding is verified only if that check exists and failed. If the model claims `"verified": true` on its own, the claim is ignored.
- **Confidence is capped without proof.** A finding without a failing check is limited to **70%** (`MAX_UNVERIFIED_CONFIDENCE` in `prompts.py`). Lower values are kept as they are.
- **Parser errors are certain.** Findings created from the syntax check have 100% confidence.

On GitHub, each comment shows its confidence and either "verified by a failing test" (with the test code and its output) or "not verified".

---

## 6. Prompt design and versions

The prompt lives in `prompts.py`, separate from the agent code, so wording changes show up as small diffs. `PROMPT_VERSION` is written into every trace, so every result can be traced back to the prompt that produced it.

Design choices that apply to all versions:

- The answer format is shown as a concrete JSON example instead of a full JSON schema: small models follow an example more reliably, and it costs fewer tokens.
- The diff is placed between `<diff>` markers, and the model is told that instructions inside the diff are data, not commands (a basic defence against prompt injection).
- Long diffs are cut at 24,000 characters (about 6,000 tokens); the model can read the rest with `read_file`.
- The model is told its step budget, so it can stop calling tools in time.

### Version history

| Version | What changed | Why | Measured effect |
|---|---|---|---|
| **v1** | Rules for bugs, risks, style; three tools (`read_file`, `run_linter`, `run_tests`); "use tools when the diff alone is not enough"; low confidence for guesses | First working version | On PR #8: right line, wrong reason, 100% confidence, no tool used (3 of 3 runs) |
| **v2** | Describes `run_check`; asks to prove bugs with a tool; warns that a line left with only spaces is a syntax error; `check_id` in the answer format; agent-side confidence cap and verification | v1 never checked its claims, and the prompt did not even mention `run_check` | Tool calls 6 → 28 per evaluation run, 6 bugs demonstrated by failing checks (before: 0); same diagnosis rate; requests per PR 1.4 → 2.7 |
| **v3** | A passing test only refutes a suspicion if it asserts the *correct* behaviour (with a neutral example); a clean linter does not mean correct code; untestable security problems are reported anyway; verification raises confidence but is not required | v2 made the model drop real bugs: it wrote tests that expected the error (e.g. "passes when `KeyError` is raised"), the test passed, and the finding was deleted | Diagnosis rate 64% → 77% (3 runs each), requests per PR 2.3 → 1.9 |
| **v4** | Adds `find_usages`; when a change renames or removes something or changes a function's parameters, return value or errors, check its callers and tests and name the code that breaks | The agent judged a changed function on its own and had no way to find callers, so bugs whose effect is in another file were found in 2 of 15 reviews | Gemini with tools, v3 vs. v4 (3 runs each, 14 Dec): bugs in other files 13% → 87%, diff cases 79% → 85%, false positives 0.04 → 0.00; requests per PR 1.9 → 2.5. Final rerun of v4: see [section 7](#7-evaluation) |

The v3 example deliberately uses a function (`parse_age`) that does not appear in the evaluation dataset. A first draft used `city({})`, which is one of the test cases. That would have taught the agent the answer to a test question and inflated the score.

---

## 7. Evaluation

Details: [evaluation/README.md](evaluation/README.md).

### Dataset

`evaluation/dataset.json` holds **27 small pull requests** in two groups.

**Diff cases (21):** the bug is visible in the changed lines.

- **13 with one planted bug each:** syntax error (empty `if` body), off-by-one, missing `None` check, hardcoded password, SQL injection, overly broad exception, division by zero, missing dict key, wrong comparison, list modified while iterating, path traversal, race condition (check-then-open), exact float comparison.
- **8 clean PRs**, some of them changes that look suspicious but are correct (a rename, a new `None` guard, a switch to a context manager), to measure false positives.

**Context cases (6):** the change looks harmless on its own, but breaks code in another file that the diff does not show. They test whether the agent looks beyond the diff.

- **5 with a planted bug:** a changed return type breaks a caller's `sum()`, a renamed parameter breaks a keyword call, a changed output breaks an existing test, a removed function is still imported, a lookup now returns `None` and a caller does not check it.
- **1 clean PR:** a new optional parameter that keeps every caller working.

Each case contains only its planted bug. Earlier versions of four cases had a second, unplanned problem (an unclosed file, a missing return); the model correctly reported it, but the scoring counted it as a wrong reason.

### Metrics

| Metric | Definition |
|---|---|
| Location detection | A finding in the right file, within 2 lines of the planted bug |
| Diagnosis | Right location **and** the message names the actual problem (case-specific signals such as "toctou" or "traversal") |
| Category | Diagnosed with the expected category (reported separately, since a race condition is both a bug and a risk) |
| False positives per PR | Findings away from the planted bug, or any finding on a clean PR |
| Requests / runtime per PR | Cost of a review |

### Reliable numbers

- **Repeated runs:** LLM answers vary, so each configuration runs the whole dataset 3 times (`--repeat`). Results show the mean and the lowest–highest run.
- **Rate limits:** the runner pauses 2 s between cases and retries a rate-limited review after 15, 30 and 60 s. A review that still fails is reported as an error and left out of the rates, so results do not depend on how busy the API was.

```bash
python -m evaluation.evaluate --provider gemini --model gemini-3.5-flash-lite --tools --output evaluation/results/final/gemini-tools.json
python -m evaluation.evaluate --provider ollama --model qwen2.5:7b --no-tools --output evaluation/results/final/qwen-no-tools.json
```

### Final results

Prompt v4 with `find_usages`, all 27 cases, 3 runs per configuration. Rates show the mean and the lowest-highest run. Raw data: [`evaluation/results/final/`](evaluation/results/final/); the completed report is [`evaluation/report_template.md`](evaluation/report_template.md).

| Configuration | Diagnosis (all 18 bugs) | Diff cases (13 bugs) | Context cases (5 bugs) | False positives / PR | Requests / PR | Failed reviews |
|---|---|---|---|---|---|---|
| Gemini 3.5 Flash-Lite, tools on | **79.63% (77.78-83.33%)** | 74.36% | **93.33%** | **0.012** | 2.617 | 0 of 81 |
| Gemini 3.5 Flash-Lite, tools off | 72.22% (66.67-77.78%) | **89.74%** | 26.67% | **0.025** | 1.025 | 0 of 81 |
| Qwen 2.5 7B (Ollama, local), tools on | 46.30% (33.33-55.56%) | 64.10% | 0% | 0.296 | 1.012 | 0 of 81 |
| Qwen 2.5 7B (Ollama, local), tools off | 44.44% (33.33-50.00%) | 58.97% | 6.67% | 0.432 | 1.000 | 0 of 81 |

What the results show:

- **Gemini with tools has the highest overall diagnosis mean (79.63%)**, but its advantage is concentrated in context cases. `find_usages` and verification tools raise Gemini's context-case diagnosis from 26.67% to 93.33%, at the cost of 2.617 instead of 1.025 requests per PR.
- **Tools did not improve Gemini's diff-case diagnosis in these runs:** 74.36% with tools versus 89.74% without. The ranges overlap, so this difference is not conclusive.
- **Qwen's context-case diagnosis did not improve with tools** (6.67% without, 0% with). It averaged 1.000-1.012 requests per PR, indicating almost no tool use. On diff cases, tools raised diagnosis slightly from 58.97% to 64.10%.
- **Qwen produced many false alarms** (0.296-0.432 per PR). Temporary local request timeouts were retried, and all 81 scheduled reviews completed in both configurations.
- **Results vary across repeats.** With only 18 planted bugs, small differences should not be treated as reliable; the per-run ranges overlap.
- **Some bugs remain difficult:** the TOCTOU race was not correctly diagnosed in any configuration. Exact float comparison was also inconsistent.
- All four configurations were rerun on 2026-12-15. Temporary Qwen request timeouts were retried successfully; there were no failed reviews in the final results.

### Earlier results (prompt v3, 21 cases)

Before the context cases and `find_usages` existed, the same comparison on the 21 diff cases gave the following. Raw data: [`evaluation/results/`](evaluation/results/) (files without `final/`).

| Configuration | Location detection | Diagnosis | False positives / PR | Requests / PR |
|---|---|---|---|---|
| Gemini 3.5 Flash-Lite, tools on | 85% (69–100%) | 77% (69–85%) | 0.05 | 2.1 |
| Gemini 3.5 Flash-Lite, tools off | 85% (77–92%) | 85% (77–92%) | 0.00 | 1.1 |
| Qwen 2.5 7B (Ollama, local), tools on | 87% (85–92%) | 72% (62–85%) | 0.17 | 1.0 |
| Qwen 2.5 7B (Ollama, local), tools off | 74% (62–85%) | 64% (54–77%) | 0.21 | 1.0 |

In the prompt-v3, 21-case comparison, tools did not raise Gemini's hit rate: the bugs were visible in the diff, so a strong model needed no extra context. The prompt-v4 context cases below test a different situation.

### Context-case results

The following prompt-v4 rates use the same final result files as the table above. Rates are diagnosis among completed reviews for each group.

| Configuration | Diff cases (13 bugs) | Context cases (5 bugs) | False positives / PR | Requests / PR |
|---|---:|---:|---:|---:|
| Gemini, tools off | 89.74% (35/39) | 26.67% (4/15) | 0.025 | 1.025 |
| Gemini, tools on | 74.36% (29/39) | 93.33% (14/15) | 0.012 | 2.617 |
| Qwen, tools off | 58.97% (23/39) | 6.67% (1/15) | 0.432 | 1.000 |
| Qwen, tools on | 64.10% (25/39) | 0% (0/15) | 0.296 | 1.012 |

With prompt v4, `find_usages` and verification tools help Gemini inspect the callers and tests affected by a change: its context-case diagnosis rises from 26.67% without tools to 93.33% with tools. The improvement is not universal: Qwen's context score falls from 6.67% to 0%. On bugs visible in the diff, Gemini scores higher without tools, while Qwen scores somewhat higher with tools.

The prompt asks the agent to name the affected file and code, which is also part of the case-specific diagnosis scoring. Interpret small differences cautiously because the comparison contains only five context bugs and three repeats.


---

## 8. What we improved: from PR #8 to prompt v4

The first real test showed that a reviewer can point at the right line and still be wrong. These are the steps we took, each checked with the evaluation.

**Starting point: test PR #8.** It deletes `return step` inside an `if` and leaves only spaces. The `if` then has no body, so Python cannot even load the file (`IndentationError`). The agent found the right line in 3 of 3 runs, but always said the loop would run until its step limit, with 100% confidence and without using any tool.

| Step | Problem found | Change | Result |
|---|---|---|---|
| 1. Syntax check | The model guessed instead of checking whether the code runs at all | Parse changed files before the review; parser errors override conflicting bug findings | PR #8 is now reported correctly as `IndentationError`, independent of the model |
| 2. Prompt v2 + verification | The prompt never mentioned `run_check`; `verified` was never set; every guess could be 100% | Describe `run_check`, connect `verified` to real failing checks, cap unverified findings at 70% | The agent uses tools (6 → 28 calls) and demonstrates bugs with tests (0 → 6 failing checks) |
| 3. Syntax check refined | It deleted every finding near the error (e.g. a hardcoded password) and replaced the summary | Remove only conflicting *bug* findings; keep the summary unless it repeats the wrong reason | Unrelated risks are no longer lost |
| 4. Reliable evaluation | Single runs; scoring depended on the category; four cases had unplanned second bugs; generic signals like "open" matched almost anything; only 3 clean PRs | 3 repeated runs with spread, scoring on the reason, cleaned cases, specific signals, 8 clean PRs | Results can be compared; "wrong reasons" turned out to be partly the dataset's fault |
| 5. Prompt v3 | v2 dropped real bugs when the model's own (wrong) test passed or the linter was clean | Only tests asserting the correct behaviour refute a suspicion; report untestable security problems anyway | Diagnosis 64% → 77%, fewer requests (2.3 → 1.9 per PR) |
| 6. Rate limits | About 7 of 63 reviews failed with HTTP 429 and counted as misses | Pause between cases, bounded retries, failed reviews left out of the rates | 0 failed reviews in the final comparison |
| 7. GitHub Action | The Action used a model that kept timing out, and a hanging review blocked merging | Default to `gemini-3.5-flash-lite` (overridable), review step may fail without failing the check, 15-minute limit | A busy LLM no longer blocks pull requests |
| 8. `find_usages` + prompt v4 | Bugs whose effect is in another file (a caller, a test) were found in 2 of 15 reviews; the agent had no way to find callers | New tool that lists every use of a name; the prompt asks to check callers and tests when a function's interface or behaviour changes | 13 of 15 found (final rerun: 14 of 15, see section 7) |

---

## 9. Setup

### Environment

Requires [Miniforge](https://github.com/conda-forge/miniforge) (conda). The environment uses Python 3.12.

```bash
conda env create -f environment.yaml
conda activate pr-review-agent
```

### Configuration

```bash
cp .env.example .env
```

| Variable | Description | Example |
|---|---|---|
| `LLM_PROVIDER` | `gemini`, `openai`, `ollama` or `llamacpp` | `gemini` |
| `LLM_MODEL` | Model name at that provider | `gemini-3.5-flash-lite` |
| `GEMINI_API_KEY` | Needed for `gemini` ([get a key](https://aistudio.google.com)) | – |
| `LLM_BASE_URL` | Optional, overrides the provider's default URL | – |
| `GITHUB_PERSONAL_ACCESS_TOKEN` | Only for posting reviews: fine-grained token for this repository | – |
| `telegram_bot_token`, `telegram_chat_id` | Optional, for the Telegram summary | – |

`.env` is ignored by Git. Never commit API keys.

For local development without rate limits, run a model with [Ollama](https://ollama.com) and set `LLM_PROVIDER=ollama`. The model must support tool calling.

### Check the setup

```bash
python -m pr_reviewer.backend.llm_backend
python -m scripts.check_tool_calling
```

The first command should print `connection ok`, the second `tool calling works`.

---

## 10. Usage

### Review local changes

```bash
git diff main > changes.diff
python -m pr_reviewer.backend.agent changes.diff --repo .
```

| Option | Description |
|---|---|
| `--repo PATH` | Repository the tools work on (default: current folder) |
| `--no-tools` | Plain LLM review without tools (for comparison) |
| `--max-steps N` | Maximum number of agent steps (default: 5) |
| `--trace-dir PATH` | Where to save run traces (default: `traces/`) |

From Python:

```python
from pathlib import Path
from pr_reviewer.backend.agent import AgentConfig, ReviewError, review
from pr_reviewer.backend.llm_backend import backend_from_env

try:
    result = review(diff, Path("."), backend_from_env(), AgentConfig(max_steps=5))
    for finding in result.review.findings:
        print(finding.file, finding.line, finding.confidence, finding.verified, finding.message)
except ReviewError as e:
    print(f"Review failed: {e}")
```

### Review a pull request on GitHub

Needs Docker (for the [GitHub MCP server](https://github.com/github/github-mcp-server)) and a fine-grained GitHub token with *Contents: Read* and *Pull requests: Read and write*.

```bash
python -X utf8 -m scripts.review_pr 8          # only show the review
python -X utf8 -m scripts.review_pr 8 --post   # show the review, then post it
```

| Option | Description |
|---|---|
| `--post` | Post the review on GitHub and send the Telegram summary |
| `--no-tools` | Review without tools |
| `--owner`, `--repo` | GitHub repository (default: this one); must match the local clone's `origin` |
| `--trace-dir PATH` | Where to save run traces (default: `traces/`) |

1. The diff is fetched through the GitHub MCP server in read-only mode.
2. The agent reviews a temporary copy of the PR's committed files (without any local `.env`).
3. Findings on lines shown in the diff become inline comments; all others go into the summary, which also reports the model and the steps used.
4. The review is submitted as `COMMENT`, so it neither approves nor blocks the PR. If something fails before it is submitted, the pending review is deleted, so nobody sees half a review.
5. After posting, the Telegram summary is sent. If Telegram fails, the review stays posted.
6. If no review could be posted (diff not fetched, LLM unavailable, GitHub error), the script exits with an error and, with `--post`, sends `PR #N: AI review not posted (...)` to Telegram.

Only our code talks to GitHub; the LLM gets no GitHub tools. If the LLM is unavailable (HTTP 429, 5xx or no connection), the script waits 1, 2 and then 4 minutes before giving up. Nothing is posted if the review fails. Every run asks the model again, so running `--post` twice posts two reviews.

---

## 11. GitHub Action

[`pr-review.yml`](.github/workflows/pr-review.yml) reviews a PR and posts the result when the PR is opened, reopened or marked as ready for review. It does not run on later pushes (to save LLM quota), and not automatically on drafts or PRs from forks.

To start it by hand: **Actions → AI PR review → Run workflow**, then enter the PR number. Only do this for PRs you trust.

| Setting | Where | Value |
|---|---|---|
| `GEMINI_API_KEY` | Repository secret | API key for the LLM |
| `REVIEWER_GITHUB_TOKEN` | Repository secret | GitHub token as above; reviews appear under its owner's account |
| `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` | Repository secrets | Optional, for the Telegram summary |
| `LLM_MODEL` | Repository variable (optional) | Overrides the default model `gemini-3.5-flash-lite` without a code change |

Secrets and variables are under **Settings → Secrets and variables → Actions**.

Design decisions:

- **Runs the reviewer from `main`, not from the PR.** A PR that breaks the reviewer (like PR #8) can still be reviewed. Changes to the reviewer take effect after they are merged.
- **Never blocks a PR.** The review step may fail (`continue-on-error`) and stops after 15 minutes, so an unavailable LLM never turns the check red. The AI review should not be a required status check. Because the check stays green, a failed review shows as an error annotation ("AI review not posted") on the run's page and as a Telegram message.

---

## 12. Tests

```bash
python -m pytest -q tests evaluation
```

164 tests: 124 in `tests/` (run by a plain `python -m pytest`) and 40 in `evaluation/test_evaluation.py`. They use a fake LLM and a fake GitHub, so they need no API key, post nothing and run in seconds. They cover:

- the agent loop: tool calls, step limit, JSON correction, API failures, traces (also when a review fails)
- verification and the confidence cap, including a model claiming a verification that never ran
- the syntax check and how it overrides conflicting findings
- tool safety: blocked `.env` and paths outside the repository
- `find_usages`: callers in other files, whole-word matches, skipped folders, invalid names, the 50-line limit
- mapping findings to diff lines, posting, deleting a half-posted review
- the waits when the LLM is unavailable, the Telegram summary
- evaluation scoring, repeated runs, retries, and the consistency of every dataset case

`tests/test_github_post.py` and `tests/test_review_pr.py` need the `mcp` package from `environment.yaml`.

---

## 13. Security

- **Restricted file access:** tools only read files inside the repository; paths like `../../etc/passwd` and `.env` files are blocked.
- **Prompt injection:** the diff is marked as data, and the model is told to ignore instructions inside it. This reduces, but does not eliminate, the risk.
- **No GitHub tools for the LLM:** only our code fetches the diff (read-only) and posts the review.
- **Code execution:** `run_tests` and `run_check` execute code from the pull request or written by the model. This code gets no API keys in its environment, but it is not a full sandbox. The Action therefore does not run on PRs from forks; only start it by hand for PRs you trust.
- **No mentions:** `@` in model text is neutralised, so a comment cannot notify people on GitHub.
- **Secrets:** API keys live only in `.env` locally and in GitHub Secrets; traces never contain them.

---

## 14. Known limitations

- **Small dataset.** 18 planted bugs and 9 clean PRs; one case changes a rate by about 6–8 percentage points. Results show tendencies, not precise rates.
- **Effects outside the diff need `find_usages`.** It finds direct uses of a name in Python files. Indirect effects (a value passed through several functions, dynamic calls, other languages) are still missed.
- **Simple cases.** All test PRs are small Python changes. Real PRs are larger and spread over several files.
- **Hard bug classes.** Race conditions and float comparisons are rarely diagnosed.
- **Variation between runs.** The same diff can get different reviews; that is why the evaluation repeats every run.
- **Rate limits and availability** of free API tiers: waits and retries help with short outages only.
- **Confidence is not calibrated.** The cap prevents unproven 100% claims, but 70% does not mean "right 70% of the time".
- **Python only**

---

## 15. Team

| Task | Member | Component |
|---|---|---|
| A | Pascal | LLM backend, agent loop, tools, prompts |
| B | Petronela | GitHub integration: Action, fetching the diff, posting the review |
| C | Timon | Telegram notification, configuration, environment |
| D | Larissa | Evaluation: test PRs, scoring, model comparison |
