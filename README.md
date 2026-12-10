# PR Review Agent

An LLM-based agent that reviews pull requests automatically. Course project for **DLM03 – DevOps and LLMs** at HSLU (autumn 2026). For goals, scope, team and timeline, see [Milestone1_PROJECT_DESCRIPTION.md](Milestone1_PROJECT_DESCRIPTION.md).

This README covers the **review agent backend** (`pr_reviewer/backend/`) and the **GitHub integration** (`pr_reviewer/github/`, `scripts/review_pr.py` and the GitHub Action). Telegram notifications and evaluation will be documented as they are added.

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
    AG <-->|tool calls| T["Tools<br/>read_file · run_linter · run_tests · run_check"]
    AG --> R["Validated review<br/>(JSON)"]
```

1. The agent sends the review rules (system prompt) and the diff to the LLM.
2. If the model needs more context, it requests a tool call. The agent runs the tool and sends the result back. This repeats until the model answers with text.
3. If the model still wants tools after `max_steps`, the agent asks it to answer immediately, so a review always ends.
4. The answer is validated with Pydantic. If it does not match the schema, the exact validation error is sent back once for correction.

Before the model call, the agent parses changed Python files for syntax errors without executing them. Any parser errors are included as evidence and reported as confirmed bugs, even if the model gives a conflicting explanation.

The review is advisory only: the agent never approves, merges or pushes code.

### Tools

| Tool | Purpose |
|---|---|
| `read_file(path)` | Read a file with line numbers, to see the code around a change |
| `run_linter(path)` | Run `ruff` on a file or folder |
| `run_tests()` | Run the test suite with `pytest` (slow; only when behaviour may break) |
| `run_check` | Run a small test written by the model, to check a suspected bug |

All tools run inside the repository under review, with a timeout and truncated output. Errors are returned to the model as text instead of crashing the review.

## Getting started

### 1. Environment

Requires [Miniforge](https://github.com/conda-forge/miniforge) (conda). The environment uses Python 3.12.

```bash
conda env create -f environment.yaml
conda activate pr-review-agent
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
| `GITHUB_PERSONAL_ACCESS_TOKEN` | Only for the GitHub integration: fine-grained token for this repository | – |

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

### Review a pull request on GitHub

Needs Docker (for the [GitHub MCP server](https://github.com/github/github-mcp-server)) and a fine-grained GitHub token with *Contents: Read* and *Pull requests: Read and write*.

```bash
python -X utf8 -m scripts.review_pr 8          # only show the review
python -X utf8 -m scripts.review_pr 8 --post   # show the review, then post it
```

| Option | Description |
|---|---|
| `--post` | Post the review on GitHub, without asking for confirmation |
| `--no-tools` | Review without tools |
| `--owner`, `--repo` | GitHub repository (default: this one); must match the local clone's `origin` |
| `--trace-dir PATH` | Where to save run traces (default: `traces/`) |

Every run asks the model again, so `--post` may post a different text than an earlier run showed, and running it twice posts two reviews.

1. The diff is fetched through the GitHub MCP server in read-only mode.
2. The agent reviews a temporary copy of the PR's committed files.
3. Findings on lines shown in the diff become inline comments. All others go into the summary, which also reports the model and the steps used.
4. The review is created as a pending review and submitted as `COMMENT`, so it neither approves nor blocks the PR. If something fails before it is submitted, the script tries to delete the pending review.

Only our code talks to GitHub; the LLM has no GitHub tools.

If the LLM is unavailable (HTTP 429, 5xx or no connection), the script waits 1, 2 and then 4 minutes before giving up. Nothing is posted if the review fails.

### GitHub Action

[`pr-review.yml`](.github/workflows/pr-review.yml) reviews a PR and posts the result when the PR is opened, reopened or marked as ready for review. It does not run on later pushes, to save LLM quota, and not automatically on drafts or PRs from forks.

To start it by hand: **Actions → AI PR review → Run workflow**, then enter the PR number. Only do this for PRs you trust.

The Action needs two repository secrets (**Settings → Secrets and variables → Actions**):

| Secret | Value |
|---|---|
| `GEMINI_API_KEY` | API key for the LLM |
| `REVIEWER_GITHUB_TOKEN` | GitHub token as described above; reviews appear under its owner's account |

The Action runs the reviewer from `main`, not from the PR, so a PR that breaks the reviewer can still be reviewed. Changes to the reviewer therefore take effect after they are merged.

### Traces

Every run is saved as a JSON file in `traces/`: provider, model, prompt version, number of requests, duration and the full conversation including tool calls. Traces are written even when a review fails, and never contain API keys.

## Tests

```bash
python -m pytest -q
```

The tests use a fake LLM and a fake GitHub, so they need no API key and post nothing. They cover tool calls, the step limit, JSON correction, API failures, access to secret files, mapping findings to diff lines, posting reviews and the waits when the LLM is unavailable.

## Code structure

```
pr_reviewer/backend/
├── agent.py         # agent loop: tool calls, step limit, JSON retries, traces
├── llm_backend.py   # configurable connection to any OpenAI-compatible API
├── models.py        # data models: Finding, Review, ReviewResult
├── prompts.py       # system prompt, answer format, PROMPT_VERSION
└── tools.py         # read_file, run_linter, run_tests, run_check
pr_reviewer/github/
├── comments.py      # turns findings into inline comments and a summary
└── mcp_client.py    # fetches diffs and posts reviews (GitHub MCP server)
scripts/
├── check_tool_calling.py   # checks whether a model supports tool calling
└── review_pr.py            # reviews a PR on GitHub, posts with --post
tests/
├── test_agent.py           # agent tests with a fake LLM client
├── test_github_comments.py # mapping findings to diff lines
├── test_github_post.py     # posting with a fake GitHub
├── test_models.py
├── test_review_pr.py       # review script, including the waits
└── test_tools.py
.github/workflows/
└── pr-review.yml           # GitHub Action
```

## Security

- **Restricted file access:** tools only read files inside the repository; paths like `../../etc/passwd` and `.env` files are blocked.
- **Prompt injection:** the diff is marked as data, and the model is told to ignore instructions inside it. This reduces, but does not eliminate, the risk.
- **`run_tests` and `run_check` execute code from the pull request or written by the model.** This code gets no API keys in its environment, but it is not a full sandbox and may still reach other files on the machine. Only run the agent with tools on trusted PRs, never with secrets on PRs from forks.

## Known limitations

- Free-tier APIs have rate limits and are sometimes unavailable (HTTP 503). The waits help with short outages only.
- LLM output varies between runs; the same diff can get slightly different reviews.
- The model's confidence values are not calibrated (often 1.0) and should not be relied on yet.
- Bugs that need knowledge of an API's behaviour (e.g. `fetchone()` returning `None`) are found less reliably than obvious patterns.
- Only Python code is supported.