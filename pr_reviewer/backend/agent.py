"""The review agent: a loop that lets the LLM use tools, then returns a review.

How one review works
--------------------
1. We send the system prompt (rules + answer format) and the PR diff.
2. The model answers in one of two ways:
   a) with tool calls ("read_file(path='app.py')"): we run the tools, send
      the results back and ask again (next step), or
   b) with text: that is its final answer, the JSON review.
3. If the model still wants tools after `max_steps`, we ask it to answer
   now without tools ("emergency brake"), so a review always ends.
4. We validate the JSON with Pydantic. If it is invalid, we send the error
   back once and let the model correct itself.
5. We mark findings backed by a failing run_check as verified (with the test
   as evidence) and cap the confidence of all other findings, so an
   unchecked guess never shows up as "100% sure".

Public entry point: `review()`. Everything else is a helper.

Design decisions
----------------
- The OpenAI client can be passed in. Tests use a fake client that replays
  prepared answers, so the loop can be tested without API calls (free, fast,
  works in CI).
- Every run can be saved as a JSON trace (all messages, tool calls, timing).
  This is how we debug the agent, and it is the raw data for the evaluation.
- API failures (e.g. 503 "model overloaded") are wrapped in a ReviewError
  with a readable message, so the GitHub Action can report them cleanly.
"""

import argparse
import ast
import json
import re
import sys
import time
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import openai
from pydantic import ValidationError

from pr_reviewer.backend import prompts
from pr_reviewer.backend.llm_backend import LLMBackend, backend_from_env
from pr_reviewer.backend.models import (
    Category,
    Evidence,
    Finding,
    Review,
    ReviewResult,
    Severity,
)
from pr_reviewer.backend.sandbox import DockerSandbox, SandboxError, sandbox_from_env
from pr_reviewer.backend.tools import Check, CheckStatus, SyntaxIssue, Toolbox


class ReviewError(Exception):
    """The review could not be completed (API failure or unusable answer)."""


def is_temporary(error: ReviewError) -> bool:
    """True if trying again later may help: busy (5xx), rate limit (429), no connection."""
    cause = error.__cause__
    if isinstance(cause, openai.APIStatusError):
        return cause.status_code == 429 or cause.status_code >= 500
    return isinstance(cause, openai.APIConnectionError)


@dataclass(frozen=True)
class AgentConfig:
    """Settings for one review run. The defaults are meant for normal use."""

    # Upper bound for LLM calls in the tool loop. Each step costs one request,
    # so this also caps cost and rate-limit usage per review.
    max_steps: int = 5
    # False = plain LLM review without tools. Used in the evaluation to measure
    # whether tools actually improve the results.
    use_tools: bool = True
    # Run bandit on the added lines and pass its hits as hints. False is used
    # in the evaluation to measure whether the hints help.
    security_scan: bool = True
    # How often the model may correct an invalid JSON answer.
    max_fix_attempts: int = 1
    # Folder for JSON traces; None = do not save traces.
    trace_dir: Path | None = None


def review(
    diff: str,
    repo_path: Path,
    backend: LLMBackend,
    config: AgentConfig = AgentConfig(),
    client: Any = None,
) -> ReviewResult:
    """Review a pull request diff and return the structured result.

    Args:
        diff: the unified diff of the pull request (output of `git diff`).
        repo_path: the checked-out repository, used by the tools.
        backend: which model to use (see llm_backend.py).
        config: loop settings.
        client: optional OpenAI-compatible client; tests pass a fake one.

    Raises:
        ReviewError: if the API fails or the model never returns a valid review.
    """
    start = time.perf_counter()
    sandbox = _sandbox(config.use_tools)
    if config.use_tools:
        where = f"docker ({sandbox.image})" if sandbox else "off, commands run on the host"
        print(f"Tool sandbox: {where}", file=sys.stderr, flush=True)
    run = _Run(
        client=client or backend.get_client(),
        model=backend.model_name,
        toolbox=Toolbox(repo_path, sandbox=sandbox),
        use_tools=config.use_tools,
    )
    changed_files = _changed_python_files(diff)
    syntax_issues = run.toolbox.syntax_issues(changed_files)
    hints = (
        run.toolbox.security_hints(changed_files, _added_lines(diff))
        if config.security_scan
        else []
    )
    user_content = prompts.user_prompt(diff)
    if syntax_issues:
        diagnostics = "\n".join(
            f"- {issue.path}:{issue.line}: {issue.message}" for issue in syntax_issues
        )
        user_content += (
            "\n\nDeterministic Python syntax preflight (confirmed parser errors):\n"
            f"{diagnostics}\n"
            "Report these as confirmed bugs. Do not replace a syntax diagnosis with a "
            "speculative runtime explanation."
        )
    if hints:
        user_content += prompts.security_hints_prompt(
            [f"{h.path}:{h.line}: [{h.test_id}, {h.severity}] {h.message}" for h in hints]
        )
    run.messages = [
        {"role": "system", "content": prompts.system_prompt(config.max_steps)},
        {"role": "user", "content": user_content},
    ]

    try:
        steps = run.tool_loop(config.max_steps)
        result_review = run.parse_with_retries(config.max_fix_attempts)
        result_review = _apply_checks(result_review, run.toolbox.checks)
        result_review = _apply_syntax_issues(result_review, syntax_issues)
    finally:
        # Save the trace even if the review failed: failed runs are exactly
        # the ones we need to look at when debugging.
        if config.trace_dir is not None:
            _save_trace(config, backend, run, time.perf_counter() - start)

    return ReviewResult(
        review=result_review,
        model=backend.model_name,
        steps=steps,
        duration_s=round(time.perf_counter() - start, 2),
        sandbox=f"docker ({sandbox.image})" if sandbox else None,
        security_hints=len(hints),
    )


def _sandbox(use_tools: bool) -> DockerSandbox | None:
    """The configured sandbox, or None. Without tools, no command ever runs.

    A sandbox that was requested but is unusable stops the review: running
    PR code on the host instead would silently drop the protection.
    """
    if not use_tools:
        return None
    try:
        return sandbox_from_env()
    except SandboxError as e:
        raise ReviewError(f"Tool sandbox unavailable: {e}") from e


def _changed_python_files(diff: str) -> list[str]:
    """Extract added/modified Python paths from unified diff file headers."""
    paths: list[str] = []
    for line in diff.splitlines():
        if not line.startswith("+++ "):
            continue
        header_path = line[4:]
        if header_path.startswith('"'):
            try:
                path = ast.literal_eval(header_path)
            except (SyntaxError, ValueError):
                continue
            if not isinstance(path, str):
                continue
        else:
            path = header_path.split("\t", 1)[0]
        path = path.removeprefix("b/")
        if path != "/dev/null" and path.endswith(".py"):
            paths.append(path)
    return list(dict.fromkeys(paths))


# "@@ -12,3 +14,5 @@": the new file's hunk starts at line 14 and has 5 lines.
_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")


def _added_lines(diff: str) -> dict[str, set[int]]:
    """Per file, the new-file line numbers of lines the PR adds ('+' lines)."""
    added: dict[str, set[int]] = {}
    path: str | None = None
    line = left = 0
    for text in diff.split("\n"):
        text = text.removesuffix("\r")
        if left > 0:
            if text.startswith(("-", "\\")):
                continue  # removed line or "\ No newline at end of file"
            if text.startswith("+") and path is not None:
                added.setdefault(path, set()).add(line)
            line += 1
            left -= 1
        elif text.startswith("+++ "):
            name = text[4:].split("\t")[0].strip('"')
            path = None if name == "/dev/null" else _normalize_path(name.removeprefix("b/"))
        elif match := _HUNK.match(text):
            line = int(match[1])
            left = int(match[2] or 1)
    return added


def _apply_checks(review: Review, checks: dict[str, Check]) -> Review:
    """Set `verified`/`evidence` from the checks that really ran; cap the rest.

    The model only names a check_id. Whether that check exists and failed is
    looked up in the toolbox's own record, so the model cannot claim a
    verification that never happened (values it sends for `verified` and
    `evidence` are overwritten). Unverified findings keep their confidence
    only up to prompts.MAX_UNVERIFIED_CONFIDENCE.
    """
    findings: list[Finding] = []
    for finding in review.findings:
        check = checks.get(finding.check_id) if finding.check_id else None
        if check is not None and check.status is CheckStatus.FAILED:
            update = {
                "verified": True,
                "evidence": Evidence(test_code=check.test_code, output=check.output),
            }
        else:
            update = {
                "verified": False,
                "evidence": None,
                "confidence": min(finding.confidence, prompts.MAX_UNVERIFIED_CONFIDENCE),
            }
        findings.append(finding.model_copy(update=update))
    return review.model_copy(update={"findings": findings})


def _apply_syntax_issues(review: Review, issues: list[SyntaxIssue]) -> Review:
    """Keep syntax diagnostics authoritative over conflicting nearby findings.

    A file that does not parse cannot run, so a model's *bug* explanation of
    the same lines (e.g. "the loop never ends" for an empty if body, PR #8) is
    wrong and is replaced by the parser's message. Risk and style findings
    near the error (a hardcoded password, a bad name) stay: they are still
    true once the syntax is fixed.

    The model's summary is kept, with the syntax errors put in front. Only if
    a conflicting bug finding was removed is the summary replaced too, since
    it most likely repeats that wrong explanation.
    """
    if not issues:
        return review

    findings = list(review.findings)
    syntax_findings: list[Finding] = []
    locations: list[str] = []
    replaced_conflict = False
    for issue in issues:
        normalized_path = _normalize_path(issue.path)
        kept = [
            finding
            for finding in findings
            if not (
                finding.category is Category.BUG
                and _normalize_path(finding.file) == normalized_path
                and finding.line is not None
                and abs(finding.line - issue.line) <= 2
            )
        ]
        replaced_conflict = replaced_conflict or len(kept) < len(findings)
        findings = kept
        syntax_findings.append(
            Finding(
                file=issue.path,
                line=issue.line,
                category=Category.BUG,
                severity=Severity.HIGH,
                message=issue.message,
                confidence=1.0,
            )
        )
        locations.append(f"{issue.path}:{issue.line}")

    summary = f"Confirmed Python syntax error(s): {', '.join(locations)}."
    if not replaced_conflict:
        summary = f"{summary} {review.summary}"
    return Review(summary=summary, findings=[*findings, *syntax_findings])


def _normalize_path(path: str) -> str:
    """Compare paths the same way, whether written with \\ or a leading ./."""
    return path.replace("\\", "/").removeprefix("./")


class _Run:
    """State of one review run: the conversation and the request counter.

    Kept as a small class so the loop, the retry logic and the trace all work
    on the same message list without passing it around everywhere.
    """

    def __init__(self, client: Any, model: str, toolbox: Toolbox, use_tools: bool) -> None:
        self.client = client
        self.model = model
        self.toolbox = toolbox
        self.tools = toolbox.schemas() if use_tools else None
        self.messages: list[dict[str, Any]] = []
        self.requests = 0  # number of API calls, reported in the trace

    # ------------------------------------------------------------- the loop

    def tool_loop(self, max_steps: int) -> int:
        """Let the model call tools until it answers with text.

        Returns the number of steps used. After the loop, the last message in
        self.messages is the model's text answer.
        """
        for step in range(1, max_steps + 1):
            message = self.chat()
            if not message.tool_calls:
                return step  # text answer: the model is done
            for call in message.tool_calls:
                self.run_tool(call)

        # Budget used up while the model still wanted tools: force an answer.
        self.messages.append({"role": "user", "content": prompts.FINAL_ANSWER_PROMPT})
        self.chat(allow_tools=False)
        return max_steps

    def run_tool(self, call: Any) -> None:
        """Execute one tool call and add its result to the conversation."""
        try:
            arguments = json.loads(call.function.arguments or "{}")
        except json.JSONDecodeError:
            # Smaller models sometimes produce broken JSON arguments. We tell
            # the model instead of crashing, so it can try again.
            result = f"Error: arguments are not valid JSON: {call.function.arguments!r}"
        else:
            result = self.toolbox.run(call.function.name, arguments)
        # tool_call_id links the result to the request; the API requires it.
        self.messages.append({"role": "tool", "tool_call_id": call.id, "content": result})

    # ------------------------------------------------------ parse and retry

    def parse_with_retries(self, max_fix_attempts: int) -> Review:
        """Turn the model's last answer into a Review, asking for fixes if needed."""
        for attempt in range(max_fix_attempts + 1):
            text = self.messages[-1].get("content") or ""
            try:
                return parse_review(text)
            except ValidationError as e:
                if attempt == max_fix_attempts:
                    raise ReviewError(
                        f"model returned no valid review after {attempt + 1} attempts: {e}"
                    ) from e
                # Send the exact validation error back so the model knows
                # what to fix (e.g. a wrong category value).
                self.messages.append({"role": "user", "content": prompts.fix_json_prompt(str(e))})
                self.chat(allow_tools=False)
        raise AssertionError("unreachable")  # keeps type checkers happy

    # ----------------------------------------------------------- API access

    def chat(self, allow_tools: bool = True) -> Any:
        """Send the conversation to the model and append its answer.

        allow_tools=False is used for the final answer and JSON fixes: the
        tools stay declared (some providers reject a conversation that
        contains tool calls but no tool list), but tool_choice="none"
        forbids new calls.
        """
        kwargs: dict[str, Any] = {"model": self.model, "messages": self.messages}
        if self.tools:
            kwargs["tools"] = self.tools
            if not allow_tools:
                kwargs["tool_choice"] = "none"
        try:
            response = self.client.chat.completions.create(**kwargs)
        except openai.APIError as e:
            # The client already retried rate limits and server errors
            # (see LLMBackend.max_retries); if we land here, it gave up.
            raise ReviewError(f"LLM API call failed: {e}") from e
        self.requests += 1

        message = response.choices[0].message
        # Store the answer as a plain dict, which is what the API expects
        # back in the next request and what we can write to the trace.
        self.messages.append(message.model_dump(exclude_none=True))
        return message


def parse_review(text: str) -> Review:
    """Extract and validate the JSON review from the model's answer.

    Models often wrap JSON in Markdown fences (```json ... ```) or add a
    sentence before it, even when told not to. We therefore take the text
    from the first '{' to the last '}' and let Pydantic validate that.
    Raises pydantic.ValidationError if it is not a valid review.
    """
    start, end = text.find("{"), text.rfind("}")
    candidate = text[start : end + 1] if start != -1 and end > start else text
    return Review.model_validate_json(candidate)


def _save_trace(config: AgentConfig, backend: LLMBackend, run: _Run, duration_s: float) -> None:
    """Write the whole run to a JSON file for debugging and evaluation.

    The API key is never written: we store only the backend's name and model.
    """
    assert config.trace_dir is not None
    config.trace_dir.mkdir(parents=True, exist_ok=True)
    trace = {
        "timestamp": datetime.now().isoformat(timespec="seconds"),
        "provider": backend.name,
        "model": backend.model_name,
        "prompt_version": prompts.PROMPT_VERSION,
        "config": {k: str(v) for k, v in asdict(config).items()},
        "requests": run.requests,
        "duration_s": round(duration_s, 2),
        "messages": run.messages,
    }
    name = f"{datetime.now():%Y%m%d-%H%M%S}-{backend.model_name.replace('/', '_')}.json"
    # utf-8 explicitly: the default encoding on Windows (cp1252) cannot write
    # characters like "→" that models use, and the save would crash.
    (config.trace_dir / name).write_text(
        json.dumps(trace, indent=2, ensure_ascii=False), encoding="utf-8"
    )


# ---------------------------------------------------------------- local use


def main() -> None:
    """Run a review from the command line, for development and evaluation.

    Example (from the repository root):
        git diff main > changes.diff
        python -m pr_reviewer.backend.agent changes.diff --repo .
    """
    from dotenv import load_dotenv  # only needed locally, not in the Action

    parser = argparse.ArgumentParser(description="Review a diff with the LLM agent.")
    parser.add_argument("diff", type=Path, help="diff file, or '-' to read from stdin")
    parser.add_argument("--repo", type=Path, default=Path("."), help="repository for the tools")
    parser.add_argument("--no-tools", action="store_true", help="review without tools")
    parser.add_argument("--max-steps", type=int, default=5)
    parser.add_argument("--trace-dir", type=Path, default=Path("traces"))
    args = parser.parse_args()

    load_dotenv()
    diff = sys.stdin.read() if str(args.diff) == "-" else args.diff.read_text(encoding="utf-8")
    config = AgentConfig(
        max_steps=args.max_steps, use_tools=not args.no_tools, trace_dir=args.trace_dir
    )
    try:
        result = review(diff, args.repo, backend_from_env(), config)
    except ReviewError as e:
        sys.exit(f"Review failed: {e}")
    print(result.model_dump_json(indent=2))


if __name__ == "__main__":
    main()
