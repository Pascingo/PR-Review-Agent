"""Tools the review agent can call: read a file, run the linter, run the tests,
and verify a suspected bug with a test of its own.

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

4. Commands run without our secrets.
   `run_tests` runs code from the PR, and `run_check` runs code written by
   the model. Both could try to read environment variables such as
   GEMINI_API_KEY or a GitHub token and leak them (e.g. by printing them into
   the output, which then ends up in a PR comment). Commands therefore get a
   minimal environment that contains no secrets (see `_minimal_env()`).

Verification with run_check (suggested in the project feedback)
---------------------------------------------------------------
Instead of only claiming "this is a bug", the model can prove it: it writes a
small pytest test that asserts the *correct* behaviour. If the test fails,
the bug is demonstrated. Each run is recorded in `Toolbox.checks` under an id
like "check_1". The agent later uses these records, not the model's word, to
mark findings as verified (see models.py).

A failing test is only evidence if the test itself is sound. We therefore
distinguish three outcomes:
- failed: the test ran and an assertion or the code under test failed
          -> the bug is demonstrated
- passed: the code behaves as the test expects -> the suspicion is refuted,
          provided the test asserts the correct behaviour (the model is
          reminded of this, since it sometimes tests for the error instead)
- broken: the test could not run properly (syntax error, unknown name,
          missing import, no test found) -> no evidence either way

Known limitation: a test can also fail because the model expected the wrong
behaviour. That is why the test code is kept as evidence and shown to the PR
author, who can judge it.

Security note
-------------
`run_tests` executes code from the pull request, and `run_check` executes
code written by the model, which may be influenced by the pull request. With
TOOL_SANDBOX=docker, every command runs in a locked-down container without
network (see sandbox.py); the GitHub Action does this. Without it, commands
run on the host, which is only acceptable for PRs from people you trust.
"""

import ast
import json
import os
import re
import subprocess
import sys
import time
import tokenize
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

from pr_reviewer.backend.sandbox import DockerSandbox, client_env

# Limits for tool output. 8,000 characters are roughly 2,000 tokens, which
# leaves enough room in the context window for the diff and several tool calls.
# This matters most for models with low token-per-minute limits (e.g. Gemma 4
# on the free tier: 16K tokens per minute).
MAX_OUTPUT_CHARS = 8_000

# Upper bound for linter and test-suite runs. Our test suites are small, so two
# minutes is generous; anything longer is most likely an endless loop.
COMMAND_TIMEOUT_S = 120

# A single verification test should take seconds, not minutes.
CHECK_TIMEOUT_S = 30

# Verification tests are meant to be small and focused.
MAX_TEST_CODE_CHARS = 6_000

# Folder (inside the repository) where verification tests are written while
# they run. Placing them inside the repository lets them import its modules
# exactly like the project's own tests. Each file is deleted after its run.
CHECKS_DIR = ".agent_checks"

# Files the model must never see, even though they are inside the repository.
# '.env' holds our API keys locally. Add more names here if needed.
BLOCKED_NAMES = {".env"}

# find_usages: at most this many matching lines are returned. A name used
# more often than this is too general to be worth searching for.
MAX_USAGES = 50

# Folders find_usages never searches: installed packages and build output
# are not part of the project. Hidden folders (.git, .venv, CHECKS_DIR) are
# skipped too.
SKIPPED_DIRS = {"__pycache__", "venv", "env", "node_modules", "build", "dist", "site-packages"}

# A Python identifier: the only thing find_usages accepts as a name.
IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")

# bandit: only hits of at least this severity are passed on. Low-severity
# hits (e.g. every `assert` in a test) would mostly be noise for the model.
BANDIT_MIN_SEVERITY = "medium"
# bandit checks never reported: B101 flags every assert, which tests need.
BANDIT_SKIPPED = "B101"
# At most this many hints go into the prompt.
MAX_SECURITY_HINTS = 10

# Environment variables commands may see. Everything else (API keys, tokens)
# is left out. These are only what Python and pytest need to run normally.
ALLOWED_ENV_VARS = ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "TEMP", "TMP", "SYSTEMROOT")

# pytest failure reasons that point to a broken test rather than a bug in the
# code under test (e.g. the model misspelled a name or imported a module that
# does not exist). Undefined names in the code under test are not lost: the
# linter (ruff, rule F821) reports those reliably.
BROKEN_TEST_ERRORS = (
    "NameError",
    "ImportError",
    "ModuleNotFoundError",
    "SyntaxError",
    "IndentationError",
)


def truncate(text: str, limit: int = MAX_OUTPUT_CHARS) -> str:
    """Shorten long output and tell the model that something is missing.

    We say explicitly how much was cut, so the model knows its view is
    incomplete instead of assuming the file simply ends there.
    """
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n... [truncated, {len(text) - limit} more characters]"


class CheckStatus(StrEnum):
    """Outcome of a verification test (see module docstring)."""

    FAILED = "failed"  # the bug is demonstrated
    PASSED = "passed"  # the suspicion is refuted
    BROKEN = "broken"  # the test itself could not run properly


@dataclass(frozen=True)
class Check:
    """Record of one verification test, kept by the agent as evidence."""

    id: str
    test_code: str
    status: CheckStatus
    output: str


@dataclass(frozen=True)
class SyntaxIssue:
    """A Python syntax error found in a changed file."""

    path: str
    line: int
    message: str


@dataclass(frozen=True)
class SecurityHint:
    """A bandit hit on a line the PR adds. A hint, not a confirmed finding."""

    path: str
    line: int
    test_id: str  # e.g. "B602"
    severity: str  # "MEDIUM" or "HIGH"
    message: str


class Toolbox:
    """The tools for one repository, plus their descriptions for the LLM.

    One Toolbox is created per review, bound to the repository checked out by
    the GitHub Action (or a local folder during development and evaluation).
    Keeping the repository path in the object means the model only ever passes
    relative paths and cannot choose a different base directory.
    """

    def __init__(self, repo_path: Path, sandbox: DockerSandbox | None = None) -> None:
        # Where commands run: in this Docker sandbox, or on the host if None.
        self.sandbox = sandbox

        # resolve() turns the path into an absolute one without '..' or
        # symlinks. All safety checks compare against this normalised path.
        self.repo = repo_path.resolve()

        # Every verification test that ran, by id ("check_1", ...). The agent
        # reads this after the loop to mark findings as verified.
        self.checks: dict[str, Check] = {}

        # Tool name -> Python function. The agent looks tools up here by the
        # name the model sends. Only names in this dict can ever be executed,
        # so the model cannot call arbitrary functions.
        self._functions: dict[str, Callable[..., str]] = {
            "read_file": self.read_file,
            "run_linter": self.run_linter,
            "run_tests": self.run_tests,
            "run_check": self.run_check,
            "find_usages": self.find_usages,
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
        # '--output-format=concise' prints one line per finding, which keeps
        # the output short. '--no-cache' leaves no .ruff_cache folder behind
        # (and the sandbox mounts the repository read-only anyway).
        exit_code, output = self._run(
            ["-m", "ruff", "check", "--output-format=concise", "--no-cache", self._relative(target)]
        )
        return truncate(f"exit code {exit_code}\n{output}")

    def syntax_issues(self, paths: list[str]) -> list[SyntaxIssue]:
        """Parse changed Python files without executing them."""
        issues: list[SyntaxIssue] = []
        for path in paths:
            file = self._safe_path(path)
            if isinstance(file, str) or not file.is_file():
                continue
            try:
                with tokenize.open(file) as source_file:
                    ast.parse(source_file.read(), filename=path)
            except SyntaxError as error:
                line = error.lineno or 1
                details = error.msg or "invalid Python syntax"
                issues.append(
                    SyntaxIssue(
                        path=path,
                        line=line,
                        message=f"Python syntax error ({type(error).__name__}): {details}",
                    )
                )
            except UnicodeDecodeError as error:
                issues.append(
                    SyntaxIssue(
                        path=path,
                        line=1,
                        message=f"Python source encoding error: {error}",
                    )
                )
        return issues

    def security_hints(
        self, paths: list[str], added_lines: dict[str, set[int]]
    ) -> list[SecurityHint]:
        """Run bandit on the changed Python files; keep hits on added lines.

        bandit finds insecure patterns (shell=True, eval, pickle, hard-coded
        passwords, weak hashes) by reading the code, without running it. It
        also flags harmless code, so the model gets the hits as hints and
        decides what is a real risk. Hits on unchanged lines are dropped:
        the review is about what the PR changes. Never raises; if bandit
        fails, there are simply no hints.
        """
        targets = []
        for path in paths:
            file = self._safe_path(path)
            if not isinstance(file, str) and file.is_file():
                targets.append(self._relative(file))
        if not targets:
            return []
        exit_code, output = self._run(
            [
                "-m",
                "bandit",
                "--format",
                "json",
                "--quiet",
                "--exit-zero",
                "--severity-level",
                BANDIT_MIN_SEVERITY,
                "--skip",
                BANDIT_SKIPPED,
                *targets,
            ]
        )
        hints = []
        for result in _bandit_results(exit_code, output):
            path = _normalise(result.get("filename", ""))
            line = result.get("line_number")
            if line not in added_lines.get(path, set()):
                continue
            hints.append(
                SecurityHint(
                    path=path,
                    line=line,
                    test_id=str(result.get("test_id", "")),
                    severity=str(result.get("issue_severity", "")),
                    message=str(result.get("issue_text", "")),
                )
            )
        return hints[:MAX_SECURITY_HINTS]

    def find_usages(self, name: str) -> str:
        """List every line in the repository's Python files that uses `name`.

        The diff only shows the changed code. If a change renames, removes or
        changes a function (its parameters, return value or errors), the code
        that breaks is usually somewhere else: a caller or a test. The model
        cannot read those files without knowing they exist; this search finds
        them. Pure Python (no grep), so it works the same on every system.
        """
        if not IDENTIFIER.fullmatch(name or ""):
            return f"Error: {name!r} is not a Python name (e.g. 'get_price' or 'User')"
        pattern = re.compile(rf"\b{re.escape(name)}\b")
        matches: list[str] = []
        for file in sorted(self.repo.rglob("*.py")):
            relative = file.relative_to(self.repo)
            if any(part.startswith(".") or part in SKIPPED_DIRS for part in relative.parts[:-1]):
                continue
            if file.name in BLOCKED_NAMES or not file.is_file():
                continue
            try:
                lines = file.read_text(encoding="utf-8").splitlines()
            except (UnicodeDecodeError, OSError):
                continue
            for number, line in enumerate(lines, start=1):
                if pattern.search(line):
                    matches.append(f"{relative.as_posix()}:{number}: {line.strip()}")
        if not matches:
            return f"No usages of {name!r} found in the repository's Python files."
        shown = matches[:MAX_USAGES]
        result = "\n".join(shown)
        if len(matches) > MAX_USAGES:
            result += f"\n... [{len(matches) - MAX_USAGES} more matches not shown]"
        return truncate(result)

    def run_tests(self) -> str:
        """Run the repository's test suite with pytest.

        Failing tests are strong evidence of a bug in the change. This is the
        most expensive tool (time), so its description tells the model to use
        it only when needed. See the security note at the top of this file.
        """
        # -q and --no-header shorten the output; -x stops at the first
        # failure, which is enough evidence and saves time and tokens.
        exit_code, output = self._run(
            ["-m", "pytest", "-q", "--no-header", "-x", "-p", "no:cacheprovider"]
        )
        return truncate(f"exit code {exit_code}\n{output}")

    def run_check(self, test_code: str) -> str:
        """Write a verification test, run it, record the result, clean up.

        Returns a short report for the model that starts with the check id and
        the outcome, so the model can reference the id in its finding.
        """
        if not test_code.strip():
            return "Error: test_code is empty"
        if len(test_code) > MAX_TEST_CODE_CHARS:
            return (
                f"Error: test_code is too long ({len(test_code)} characters, "
                f"max {MAX_TEST_CODE_CHARS}). Write one small, focused test."
            )

        check_id = f"check_{len(self.checks) + 1}"
        checks_dir = self.repo / CHECKS_DIR
        test_file = checks_dir / f"test_{check_id}.py"
        try:
            checks_dir.mkdir(exist_ok=True)
            test_file.write_text(test_code, encoding="utf-8")
            # -rfE adds one summary line per failure/error, e.g.
            # "FAILED .../test_check_1.py::test_x - AssertionError: ...",
            # which _classify() uses to tell real failures from broken tests.
            exit_code, output = self._run(
                [
                    "-m",
                    "pytest",
                    self._relative(test_file),
                    "-q",
                    "--no-header",
                    "-rfE",
                    "-p",
                    "no:cacheprovider",
                ],
                timeout_s=CHECK_TIMEOUT_S,
            )
        finally:
            # Leave the repository exactly as we found it.
            test_file.unlink(missing_ok=True)
            if checks_dir.exists() and not any(checks_dir.iterdir()):
                checks_dir.rmdir()

        status = _classify(exit_code, output)
        output = truncate(output, 3_000)  # evidence must stay short enough for a PR comment
        self.checks[check_id] = Check(check_id, test_code, status, output)
        return f"{check_id}: {status.value.upper()} ({_explain(status)})\n{output}"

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
                "find_usages",
                "Find every line in the repository's Python files that uses a name "
                "(function, class, variable). Use it when a change renames or removes "
                "something, or changes its parameters, return value or errors: the "
                "code that breaks is then usually in a caller or a test elsewhere. "
                "Returns 'file:line: code' lines; read the files it lists.",
                {
                    "type": "object",
                    "properties": {
                        "name": {
                            "type": "string",
                            "description": "A single Python name, e.g. 'get_price'.",
                        }
                    },
                    "required": ["name"],
                },
            ),
            _schema(
                "run_tests",
                "Run the repository's tests with pytest. Slow; use it only when a "
                "change may break existing behaviour.",
                {"type": "object", "properties": {}},  # no parameters
            ),
            _schema(
                "run_check",
                "Verify a suspected bug by running a pytest test you write. The test "
                "must import the code under test from the repository (imports work "
                "like in the project's own tests) and assert the CORRECT behaviour, "
                "so it FAILS if the bug exists. Returns a check id and the outcome: "
                "FAILED = bug demonstrated, PASSED = no bug, BROKEN = fix your test.",
                {
                    "type": "object",
                    "properties": {
                        "test_code": {
                            "type": "string",
                            "description": "Complete Python test file with one or a few test functions.",
                        }
                    },
                    "required": ["test_code"],
                },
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

    def _relative(self, path: Path) -> str:
        """`path` relative to the repository, the same on the host and in the sandbox."""
        return path.relative_to(self.repo).as_posix() or "."

    def _run(self, python_args: list[str], timeout_s: int = COMMAND_TIMEOUT_S) -> tuple[int, str]:
        """Run `python <python_args>` in the repository; return exit code and output.

        On the host, 'python' is sys.executable: the agent's own interpreter
        from our conda environment, not whatever is first on the PATH. In the
        sandbox, it is the image's Python (see sandbox.py).

        - cwd=self.repo: the command sees the repository as working directory,
          so ruff and pytest pick up the project's own configuration, and
          'python -m pytest' can import the repository's modules.
        - env=_minimal_env(): no secrets for code from the PR or the model.
        - command is a list, not a string, so no shell is involved and
          nothing in a path can be interpreted as an extra shell command.
        - stdout and stderr are combined because tools print useful
          information to both.
        - A timeout is reported as exit code -1, so callers can handle it
          like any other failed run.
        """
        container = None
        started = time.perf_counter()
        if self.sandbox:
            # The docker client is our own trusted process; the container
            # only gets the variables DockerSandbox.command() sets.
            container = self.sandbox.new_name()
            hidden = tuple(name for name in BLOCKED_NAMES if (self.repo / name).exists())
            command = self.sandbox.command(python_args, self.repo, container, hidden)
            env = client_env()
        else:
            command = [sys.executable, *python_args]
            env = _minimal_env()
        try:
            result = subprocess.run(
                command,
                cwd=self.repo,
                env=env,
                capture_output=True,
                text=True,
                timeout=timeout_s,
                check=False,  # a failing exit code is a result, not an error
            )
        except subprocess.TimeoutExpired:
            # Killing the docker client does not stop the container.
            if container:
                self.sandbox.remove(container)
                _log(f"sandbox: {_describe(python_args)} timed out after {timeout_s} s")
            return -1, f"Error: command timed out after {timeout_s} s"
        except OSError as e:  # e.g. docker is not installed
            return -1, f"Error: command could not start: {e}"
        if container:
            # One log line per command, so the Action's log shows that the
            # sandbox was really used.
            _log(
                f"sandbox: {_describe(python_args)} -> exit {result.returncode} "
                f"in {time.perf_counter() - started:.1f} s ({container})"
            )
        output = (result.stdout + result.stderr).strip() or "(no output)"
        return result.returncode, output


def _log(message: str) -> None:
    """Progress line for the log (stderr, so it never mixes with results)."""
    print(message, file=sys.stderr, flush=True)


def _describe(python_args: list[str]) -> str:
    """Short name of a command for the log, e.g. 'pytest' or 'ruff check'."""
    if python_args[:1] == ["-m"] and len(python_args) > 1:
        name = python_args[1]
        return f"{name} check" if name == "ruff" else name
    return "python"


def _normalise(path: str) -> str:
    """Same path spelling as in the diff: forward slashes, no leading './'."""
    return path.replace("\\", "/").removeprefix("./")


def _bandit_results(exit_code: int, output: str) -> list[dict[str, Any]]:
    """The 'results' list of bandit's JSON report, or [] if there is none.

    stdout and stderr are combined, so warnings can come before or after
    the report. The JSON starts at the first line that opens an object, and
    raw_decode() reads exactly one object, ignoring anything after it.
    """
    if exit_code != 0:
        return []
    lines = output.splitlines()
    start = next((i for i, line in enumerate(lines) if line.startswith("{")), None)
    if start is None:
        return []
    try:
        report, _ = json.JSONDecoder().raw_decode("\n".join(lines[start:]))
    except json.JSONDecodeError:
        return []
    results = report.get("results") if isinstance(report, dict) else None
    return [r for r in results if isinstance(r, dict)] if isinstance(results, list) else []


def _minimal_env() -> dict[str, str]:
    """Environment for subprocesses: only harmless variables, no secrets.

    PYTHONDONTWRITEBYTECODE stops Python from creating __pycache__ folders in
    the repository under review, so the tools leave it unchanged.
    """
    env = {name: os.environ[name] for name in ALLOWED_ENV_VARS if name in os.environ}
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def _classify(exit_code: int, output: str) -> CheckStatus:
    """Decide whether a verification test demonstrates a bug.

    pytest exit codes: 0 = all passed, 1 = some tests failed,
    2 = interrupted (e.g. the test file cannot be imported),
    5 = no tests collected. A timeout is reported as -1 by `_run`.
    """
    if exit_code == 0:
        return CheckStatus.PASSED
    if exit_code != 1:
        return CheckStatus.BROKEN

    # Exit code 1: look at why the tests failed. One summary line per problem:
    # "FAILED <test> - <reason>" or "ERROR <test> - <reason>". ERROR means the
    # test setup failed (e.g. unknown fixture), so it is no evidence either.
    problems = [line for line in output.splitlines() if line.startswith(("FAILED", "ERROR"))]
    real_failures = [
        line
        for line in problems
        if line.startswith("FAILED") and not any(err in line for err in BROKEN_TEST_ERRORS)
    ]
    return CheckStatus.FAILED if real_failures else CheckStatus.BROKEN


def _explain(status: CheckStatus) -> str:
    """One-line hint for the model about what an outcome means for it."""
    return {
        CheckStatus.FAILED: "the bug is demonstrated; reference this check id in your finding",
        CheckStatus.PASSED: (
            "the test passed; if it asserts the correct behaviour, the suspicion is "
            "refuted; if it expects the error or the current output, it proves nothing"
        ),
        CheckStatus.BROKEN: "the test itself is broken; fix it or drop the suspicion",
    }[status]


def _schema(name: str, description: str, parameters: dict[str, Any]) -> dict[str, Any]:
    """Wrap one tool description in the API's function format.

    The nested {"type": "function", "function": {...}} structure is required
    by the OpenAI-compatible API; this helper keeps schemas() readable.
    """
    return {
        "type": "function",
        "function": {"name": name, "description": description, "parameters": parameters},
    }
