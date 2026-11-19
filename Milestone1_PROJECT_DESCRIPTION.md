# PR Review Agent – Project Description

DLM03 – DevOps and LLMs · Milestone 1 · 19.11.2026

## Problem & Motivation

We will build an LLM-based agent that reviews every pull request automatically and notifies the team via Telegram.

Code review is mandatory in collaborative projects (this course requires 1–2 non-author reviewers per merge), but it is slow and uneven. Reviewers often wait hours or days, skim large diffs, and miss simple bugs such as missing null checks or hardcoded secrets. An automated first-pass review gives authors fast feedback, lets human reviewers focus on design questions, and makes sure no PR goes unnoticed.

The project also lets us learn the core building blocks of agentic systems (tool calling, agent loops, CI integration) on a scope small enough that every team member can understand and explain the full codebase.

## Proposed Solution

The agent runs inside GitHub, where developers already work, so there is nothing extra to install or open.

1. A developer opens or updates a pull request.
2. A GitHub Action starts our Python agent.
3. The agent fetches the diff and reviews it with an LLM. When it needs more context, it calls tools: read a file, run the linter, run the tests.
4. The agent posts its review as a comment on the PR, grouped into bugs, risks and style hints.
5. A short summary is sent to the team's Telegram group, e.g. "PR #12: 2 possible bugs, 1 style hint".

The review is advisory only. The agent never approves, merges or pushes code; humans keep the final decision.

## Architecture & Tech Stack

The whole system is one Python package triggered by a GitHub Action; no server or database is needed.

```mermaid
flowchart LR
    PR["Pull request<br/>opened / updated"] --> GA["GitHub Action<br/>runs Python agent"]
    GA --> AG["Review agent<br/>loop, max 5 steps"]
    AG <--> LLM["LLM backend<br/>OpenAI-compatible API<br/>Gemma 4 / Gemini Flash"]
    AG <-->|calls| TOOLS["Tools<br/>read_file · ruff · pytest"]
    AG -->|posts results| COMMENT["PR comment<br/>bugs, risks, style"]
    AG -->|posts results| TG["Telegram<br/>short team summary"]
```

The agent sends the diff to the LLM, executes the tool calls the model asks for, and stops after a final review or 5 steps.

- **Language & environment:** Python, dependencies managed with conda (`environment.yaml`).
- **LLM access:** OpenAI Python library with a configurable backend (base URL, model, key), so models and providers can be swapped.
- **CI integration:** GitHub Actions; GitHub REST API to fetch the diff and post comments.
- **Tools:** `ruff` (linting), `pytest` (tests), file reading limited to the repository.
- **Notifications:** Telegram Bot API via a single HTTP request.

## Evaluation Plan

We will measure how many real bugs the agent finds and how many false alarms it raises, on a fixed test set.

- **Test set:** about 15 small PRs against a sample repository, each with one known planted bug (e.g. off-by-one, missing `None` check, hardcoded password, SQL injection, wrong exception handling), plus a few clean PRs.
- **Metrics:** detection rate (planted bugs found), false positives per PR, number of LLM requests and runtime per review.
- **Comparison:** the same test set with at least two models (e.g. Gemma 4 and Gemini Flash) and with tools on vs. off, to see whether tool use actually helps.
- **Real use:** the agent reviews our own project PRs from week 2 on; we collect examples of helpful and unhelpful comments for the report.

## Scope

We deliberately keep the core small and add extras only once it works.

| Core (must have) | Optional (if time allows) | Out of scope |
| --- | --- | --- |
| Review of Python PRs via GitHub Action | Email notification via SMTP | Auto-approving or merging PRs |
| Tools: read file, run `ruff`, run `pytest` | Inline comments on specific lines | Languages other than Python |
| PR comment + Telegram summary | Simple Streamlit view of past reviews | Own server or web frontend |
| Configurable model via OpenAI-compatible API | Repository rules file (e.g. team conventions) | Fine-tuning models |

## Team & Responsibilities

Each member owns one component and presents it in the final presentation; all members review each other's PRs.

| Task | Responsibility |
| --- | --- |
| Task A (Member TBD) | LLM backend and agent loop with tool calling |
| Task B (Member TBD) | GitHub integration: Action, fetching the diff, posting the comment |
| Task C (Member TBD) | Telegram bot, configuration, `environment.yaml`, README |
| Task D (Member TBD) | Evaluation: test PRs, measurements, results for the report |

## Timeline & Milestones

A working end-to-end version by 27.11. leaves three weeks for tools, notifications and evaluation.

1. **20.11. – Milestone 1:** this project description submitted; repository and conda environment set up.
2. **27.11. – Minimal version:** diff → LLM → comment on the PR works end to end.
3. **04.12. – Agent features:** tool calling (read file, `ruff`, `pytest`) and Telegram notifications.
4. **11.12. – Evaluation:** test PRs built, model comparison run, known issues fixed.
5. **18.12. – Milestone 2:** 10-page report, repository, pre-recorded demo and presentation.

## Risks & Mitigations

| Risk | Mitigation |
| --- | --- |
| Free-tier rate limits (e.g. 20 requests/day for some Gemini models) | Develop with Gemma 4 (14.4K requests/day); cap the agent loop at 5 steps |
| Large diffs exceed the context window | Review file by file; skip generated and lock files |
| Noisy or wrong comments (hallucinations) | Ask for a confidence level per finding; measure false positives in the evaluation |
| API keys leaking | Store keys only as GitHub Secrets, never in the repository |
| Team members unavailable | Small, independent components; the minimal version works without the optional parts |
