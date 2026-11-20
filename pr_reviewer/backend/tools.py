"""Tools the review agent can call: read a file, run the linter, run the tests.

How tools fit into the agent
----------------------------
The LLM cannot read files or run commands by itself. Instead, we describe our
tools to it (see `Toolbox.schemas()`), and the model may answer with a
request like "call read_file(path='app.py')". Our agent loop then runs the
matching Python function (see `Toolbox.run()`) and sends the result back to
the model as text. The model never executes anything itself.

Design rules (and why)
----------------------
1. Tools never raise exceptions.
   Every problem (missing file, wrong argument, timeout) is returned as an
   "Error: ..." text. The model reads it and can react, e.g. by asking for a
   different file. An exception would instead crash the whole review.

2. Tools only touch files inside the repository under review.
   The model decides which paths to request, and its input comes from the PR
   diff, which anyone can write. A malicious PR could try to trick the model
   ("prompt injection") into reading '../../etc/passwd' or our '.env' file.
   `_safe_path()` blocks both.

3. Every command has a timeout, and every output is truncated.
   A hanging test must not block the agent (and the GitHub Action) forever,
   and a huge file or log must not exceed the model's context window or our
   free-tier token limit.

Security note for the GitHub Action (relevant for member B)
-----------------------------------------------------------
`run_tests` executes code from the pull request. That is fine for PRs from
our own team, but unsafe for PRs from unknown forks: their "tests" could
contain any code. The Action should only run the agent with tools enabled
for trusted PRs.
"""

import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

# Limits for tool output. 8,000 characters are roughly 2,000 tokens, which
# leaves enough room in the context window for the diff and several tool calls.
# This matters most for models with low token-per-minute limits (e.g. Gemma 4
# on the free tier: 16K tokens per minute).
MAX_OUTPUT_CHARS = 8_000

# Upper bound for linter and test runs. Our test suites are small,  
# anything longer is most likely an endless loop.
COMMAND_TIMEOUT_S = 120

# Files the model must never see, even though they are inside the repository.
# '.env' holds our API keys locally. Add more names here if needed.
BLOCKED_NAMES = {".env"}


def truncate(text: str, limit: int = MAX_OUTPUT_CHARS) -> str:
    """Shorten long output and tell the model that something is missing.

    We say explicitly how much was cut, so the model knows its view is
    incomplete instead of assuming the file simply ends there.
    """
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n... [truncated, {len(text) - limit} more characters]"


class Toolbox:
    """The tools for one repository, plus their descriptions for the LLM.

    One Toolbox is created per review, bound to the repository checked out by
    the GitHub Action (or a local folder during development and evaluation).
    Keeping the repository path in the object means the model only ever passes
    relative paths and cannot choose a different base directory.
    """

    def __init__(self, repo_path: Path) -> None:
        # resolve() turns the path into an absolute one without '..' or
        # symlinks. All safety checks compare against this normalised path.
        self.repo = repo_path.resolve()

        # Tool name -> Python function. The agent looks tools up here by the
        # name the model sends. Only names in this dict can ever be executed,
        # so the model cannot call arbitrary functions.
        self._functions: dict[str, Callable[..., str]] = {
            "read_file": self.read_file,
            "run_linter": self.run_linter,
            "run_tests": self.run_tests,
        }

    # ------------------------------------------------------------------ tools

    def read_file(self, path: str) -> str:
        """Return the file's content with line numbers.

        The diff only shows the changed lines. Reading the full file lets the
        model check the surrounding code, e.g. whether a variable that looks
        unchecked is actually validated a few lines earlier.
        """
        file = self._safe_path(path)
        if isinstance(file, str):  # _safe_path returned an error message
            return file
        if not file.is_file():
            return f"Error: {path!r} does not exist or is not a file"
        try:
            lines = file.read_text(encoding="utf-8").splitlines()
        except UnicodeDecodeError:
            # Binary files (images, compiled files) are useless for a review.
            return f"Error: {path!r} is not a text file"

        # Line numbers let the model report exact lines in its findings
        # (Finding.line), which the PR comment can then link to.
        numbered = "\n".join(f"{i:>4} | {line}" for i, line in enumerate(lines, start=1))
        return truncate(numbered)

    def run_linter(self, path: str = ".") -> str:
        """Run ruff on a file or folder and return its findings.

        A linter finds many style problems and some real bugs (unused
        variables, undefined names) reliably and for free. The model can use
        these facts instead of guessing, and spend its effort on logic errors.
        """
        target = self._safe_path(path)
        if isinstance(target, str):
            return target
        # 'sys.executable -m ruff' runs ruff with the same Python interpreter
        # as the agent, i.e. from our conda environment, instead of whatever
        # 'ruff' happens to be first on the PATH. '--output-format=concise'
        # prints one line per finding, which keeps the output short.
        return self._run(
            [sys.executable, "-m", "ruff", "check", "--output-format=concise", str(target)]
        )

    def run_tests(self) -> str:
        """Run the repository's test suite with pytest.

        Failing tests are strong evidence of a bug in the change. This is the
        most expensive tool (time), so its description tells the model to use
        it only when needed. See the security note at the top of this file.
        """
        # -q and --no-header shorten the output; -x stops at the first
        # failure, which is enough evidence and saves time and tokens.
        return self._run([sys.executable, "-m", "pytest", "-q", "--no-header", "-x"])

    # --------------------------------------------------------------- dispatch

    def run(self, name: str, arguments: dict[str, Any]) -> str:
        """Execute a tool requested by the model, by name.

        This is the single entry point the agent loop uses. The model may send
        an unknown tool name or wrong arguments (smaller models do this
        regularly), so both cases are turned into readable error texts.
        """
        function = self._functions.get(name)
        if function is None:
            return f"Error: unknown tool {name!r}. Available: {list(self._functions)}"
        try:
            return function(**arguments)
        except TypeError as e:  # wrong or missing arguments from the model
            return f"Error: invalid arguments for {name}: {e}"

    def schemas(self) -> list[dict[str, Any]]:
        """Describe the tools in the format the OpenAI-compatible API expects.

        These descriptions are the only thing the model knows about our tools;
        it never sees the Python code. Their wording strongly influences when
        and how the model uses a tool, so it is worth tuning them during the
        evaluation (e.g. if the model runs the slow tests on every PR).
        """
        # Shared parameter definition for the tools that take a path.
        path_param = {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Path relative to the repository root."}
            },
        }
        return [
            _schema(
                "read_file",
                "Read a file of the repository, with line numbers. Use it to see "
                "the code around a change.",
                {**path_param, "required": ["path"]},  # path is mandatory here
            ),
            _schema(
                "run_linter",
                "Run the Python linter ruff on a file or folder (default: whole repository).",
                path_param,  # path is optional, defaults to "."
            ),
            _schema(
                "run_tests",
                "Run the repository's tests with pytest. Slow; use it only when a "
                "change may break existing behaviour.",
                {"type": "object", "properties": {}},  # no parameters
            ),
        ]

    # ---------------------------------------------------------------- helpers

    def _safe_path(self, path: str) -> Path | str:
        """Resolve `path` inside the repository, or return an error message.

        Why resolve() first: a path like 'src/../../secret' looks harmless
        but points outside the repository. Only after resolving all '..'
        parts (and symlinks) can we reliably check where it really points.

        Returns a Path on success and a str on failure, so callers can simply
        check `isinstance(result, str)` and pass the error on to the model.
        """
        resolved = (self.repo / path).resolve()
        if not resolved.is_relative_to(self.repo):
            return f"Error: {path!r} is outside the repository"
        if resolved.name in BLOCKED_NAMES:
            return f"Error: access to {path!r} is not allowed"
        return resolved

    def _run(self, command: list[str]) -> str:
        """Run a command in the repository and return exit code and output.

        - cwd=self.repo: the command sees the repository as working directory,
          so ruff and pytest pick up the project's own configuration.
        - command is a list, not a string, so no shell is involved and
          nothing in a path can be interpreted as an extra shell command.
        - stdout and stderr are combined because tools print useful
          information to both.
        - The exit code is included because it tells the model the outcome
          at a glance (0 = no lint findings / all tests passed).
        """
        try:
            result = subprocess.run(
                command, cwd=self.repo, capture_output=True, text=True, timeout=COMMAND_TIMEOUT_S
            )
        except subprocess.TimeoutExpired:
            return f"Error: command timed out after {COMMAND_TIMEOUT_S} s"
        output = (result.stdout + result.stderr).strip() or "(no output)"
        return truncate(f"exit code {result.returncode}\n{output}")


def _schema(name: str, description: str, parameters: dict[str, Any]) -> dict[str, Any]:
    """Wrap one tool description in the API's function format.

    The nested {"type": "function", "function": {...}} structure is required
    by the OpenAI-compatible API; this helper keeps schemas() readable.
    """
    return {
        "type": "function",
        "function": {"name": name, "description": description, "parameters": parameters},
    }