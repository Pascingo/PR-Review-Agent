# PR Review Agent

An LLM-based agent that reviews pull requests automatically. Course project for **DLM03 – DevOps and LLMs** at HSLU (autumn 2026). For goals, scope, team and timeline, see [PROJECT_DESCRIPTION.md](PROJECT_DESCRIPTION.md).

This README currently covers the **review agent backend** (`pr_reviewer/backend/`). The GitHub Action, Telegram notifications and evaluation will be documented as they are added.

## What the backend does

Given the diff of a pull request, the agent returns a structured review:

```json
{
  "summary": "The pull request adds a new demonstration file containing a hardcoded password, an SQL injection vulnerability, and a potential ZeroDivisionError.",
  "findings": [
    {
      "file": "demo_buggy.py",
      "line": 7,
      "category": "risk",
      "severity": "high",
      "message": "SQL injection vulnerability via string formatting of user_id into the query.",
      "confidence": 1.0
    }
  ]
}
```

Each finding has a category (`bug`, `risk`, `style`), a severity (`low`, `medium`, `high`) and a confidence between 0 and 1.

## How the agent works

```mermaid
flowchart LR
    D["PR diff"] --> AG["Agent loop<br/>max 5 steps"]
    AG <--> LLM["LLM<br/>OpenAI-compatible API"]
    AG <-->|tool calls| T["Tools<br/>read_file · run_linter · run_tests"]
    AG --> R["Validated review<br/>(JSON)"]
```

1. The agent sends the review rules (system prompt) and the diff to the LLM.
2. If the model needs more context, it requests a tool call. The agent runs the tool and sends the result back. This repeats until the model answers with text.
3. If the model still wants tools after `max_steps`, the agent asks it to answer immediately, so a review always ends.
4. The answer is validated with Pydantic. If it does not match the schema, the exact validation error is sent back once for correction.

The review is advisory only: the agent never approves, merges or pushes code.

### Tools

| Tool | Purpose |
|---|---|
| `read_file(path)` | Read a file with line numbers, to see the code around a change |
| `run_linter(path)` | Run `ruff` on a file or folder |
| `run_tests()` | Run the test suite with `pytest` (slow; only when behaviour may break) |

All tools run inside the repository under review, with a timeout and truncated output. Errors are returned to the model as text instead of crashing the review.

## Getting started

### 1. Environment

Requires Python 3.11+ and [Miniforge](https://github.com/conda-forge/miniforge) (conda).

```bash
conda create -n pr-reviewer python=3.11
conda activate pr-reviewer
python -m pip install openai pydantic python-dotenv ruff pytest
```

### 2. Configuration

```bash
cp .env.example .env
```

Then fill in your values:

| Variable | Description | Example |
|---|---|---|
| `LLM_PROVIDER` | `gemini`, `openai`, `ollama` or `llamacpp` | `gemini` |
| `LLM_MODEL` | Model name at that provider | `gemini-3.5-flash-lite` |
| `GEMINI_API_KEY` | Needed for `gemini` ([get a key](https://aistudio.google.com)) | – |
| `LLM_BASE_URL` | Optional, overrides the provider's default URL | – |

`.env` is ignored by Git. Never commit API keys.

For local development without rate limits, run a model with [Ollama](https://ollama.com) and set `LLM_PROVIDER=ollama`. The model must support tool calling.

### 3. Check the setup

```bash
python -m pr_reviewer.backend.llm_backend
python -m scripts.check_tool_calling
```

The first command should print `connection ok`, the second `tool calling works`.

## Usage

Review the changes of your current branch:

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

From Python, e.g. in the GitHub Action or the evaluation:

```python
from pathlib import Path
from pr_reviewer.backend.agent import AgentConfig, ReviewError, review
from pr_reviewer.backend.llm_backend import backend_from_env

try:
    result = review(diff, Path("."), backend_from_env(), AgentConfig(max_steps=5))
    print(result.review.summary, len(result.review.findings))
except ReviewError as e:
    print(f"Review failed: {e}")
```

### Traces

Every run is saved as a JSON file in `traces/`: provider, model, prompt version, number of requests, duration and the full conversation including tool calls. Traces are written even when a review fails, and never contain API keys.

## Tests

```bash
python -m pytest -q
```

The tests use a fake LLM client that replays prepared answers. They cover tool calls, the step limit, JSON correction, API failures and access to secret files, need no API key and run in under a second.

## Code structure

```
pr_reviewer/backend/
├── agent.py         # agent loop: tool calls, step limit, JSON retries, traces
├── llm_backend.py   # configurable connection to any OpenAI-compatible API
├── models.py        # data models: Finding, Review, ReviewResult
├── prompts.py       # system prompt, answer format, PROMPT_VERSION
└── tools.py         # read_file, run_linter, run_tests (sandboxed)
scripts/
└── check_tool_calling.py   # checks whether a model supports tool calling
tests/
└── test_agent.py           # agent tests with a fake LLM client
```

## Security

- **Restricted file access:** tools only read files inside the repository; paths like `../../etc/passwd` and `.env` files are blocked.
- **Prompt injection:** the diff is marked as data, and the model is told to ignore instructions inside it. This reduces, but does not eliminate, the risk.
- **`run_tests` executes code from the pull request.** Only run the agent with tools on trusted PRs, never with secrets on PRs from forks.

## Known limitations

- Free-tier APIs have rate limits and are sometimes unavailable (HTTP 503).
- LLM output varies between runs; the same diff can get slightly different reviews.
- The model's confidence values are not calibrated (often 1.0) and should not be relied on yet.
- Bugs that need knowledge of an API's behaviour (e.g. `fetchone()` returning `None`) are found less reliably than obvious patterns.
- Only Python code is supported.