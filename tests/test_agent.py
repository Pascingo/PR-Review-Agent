"""Tests for the review agent loop (pr_reviewer/backend/agent.py).

These tests never call a real LLM. Instead, `FakeClient` replays a list of
prepared model answers and records every request it receives. This way we
can test exactly the situations that are hard to provoke with a real model
(endless tool calls, broken JSON, API outages) - for free, in milliseconds,
and in CI without any API key.

Run from the repository root:
    pytest -q
"""

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import openai
import pytest

from pr_reviewer.backend import prompts
from pr_reviewer.backend.agent import (
    AgentConfig,
    ReviewError,
    _apply_syntax_issues,
    parse_review,
    review,
)
from pr_reviewer.backend.llm_backend import LLMBackend
from pr_reviewer.backend.models import Category, Finding, Review
from pr_reviewer.backend.tools import SyntaxIssue

# ------------------------------------------------------------------ helpers

# A fake backend. The API key is a marker we can search for in traces.
BACKEND = LLMBackend(
    name="fake", base_url="http://fake", model_name="fake-model", api_key="sk-SECRET"
)

# A valid review, as the model would return it.
VALID_REVIEW = json.dumps(
    {
        "summary": "One bug found.",
        "findings": [
            {
                "file": "calc.py",
                "line": 2,
                "category": "bug",
                "severity": "high",
                "message": "Returns a - b instead of a + b.",
                "confidence": 0.9,
            }
        ],
    }
)


class FakeAPIError(openai.APIError):
    """Stands in for any API failure (e.g. 503 "model overloaded").

    The real openai exceptions need an HTTP request object from the library's
    internal HTTP client, which differs between openai versions. A subclass
    that skips that constructor keeps the tests independent of those details,
    while `except openai.APIError` in the agent still catches it.
    """

    def __init__(self, message: str) -> None:
        Exception.__init__(self, message)


class FakeMessage:
    """Mimics the message object of the openai library (only what we use)."""

    def __init__(self, content: str | None = None, tool_calls: list[Any] | None = None) -> None:
        self.content = content
        self.tool_calls = tool_calls

    def model_dump(self, exclude_none: bool = True) -> dict[str, Any]:
        data: dict[str, Any] = {"role": "assistant", "content": self.content}
        if self.tool_calls:
            data["tool_calls"] = [
                {
                    "id": c.id,
                    "type": "function",
                    "function": {"name": c.function.name, "arguments": c.function.arguments},
                }
                for c in self.tool_calls
            ]
        return {k: v for k, v in data.items() if v is not None}


def tool_call(name: str, arguments: str, call_id: str = "call_1") -> SimpleNamespace:
    """Build a tool call like the model would send it (arguments are a JSON string)."""
    return SimpleNamespace(id=call_id, function=SimpleNamespace(name=name, arguments=arguments))


def answer(content: str) -> FakeMessage:
    """A text answer from the model."""
    return FakeMessage(content=content)


def wants_tool(name: str, arguments: str = "{}") -> FakeMessage:
    """A model answer that requests one tool call."""
    return FakeMessage(tool_calls=[tool_call(name, arguments)])


class FakeClient:
    """Replays prepared answers and records the requests it receives.

    An answer can also be an exception, which is raised instead (to simulate
    API failures). Each recorded request holds a *copy* of the message list,
    because the agent keeps appending to the same list after the call.
    """

    def __init__(self, answers: list[FakeMessage | Exception]) -> None:
        self._answers = list(answers)
        self.requests: list[dict[str, Any]] = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def _create(self, **kwargs: Any) -> SimpleNamespace:
        self.requests.append({**kwargs, "messages": list(kwargs["messages"])})
        if not self._answers:
            raise AssertionError("agent made more requests than the test prepared")
        next_answer = self._answers.pop(0)
        if isinstance(next_answer, Exception):
            raise next_answer
        return SimpleNamespace(choices=[SimpleNamespace(message=next_answer)])


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A tiny repository for the tools to work on."""
    (tmp_path / "calc.py").write_text("def add(a, b):\n    return a - b\n")
    (tmp_path / ".env").write_text("GEMINI_API_KEY=sk-SECRET\n")
    return tmp_path


def run_review(repo: Path, answers: list[Any], **config: Any) -> tuple[Any, FakeClient]:
    """Run the agent with prepared answers; return the result and the client."""
    client = FakeClient(answers)
    result = review("fake diff", repo, BACKEND, AgentConfig(**config), client=client)
    return result, client


# -------------------------------------------------------------- happy paths


def test_direct_answer_returns_review(repo: Path) -> None:
    result, client = run_review(repo, [answer(VALID_REVIEW)])

    assert result.steps == 1
    assert result.model == "fake-model"
    assert result.count(Category.BUG) == 1
    assert len(client.requests) == 1


def test_tool_result_is_sent_back_to_model(repo: Path) -> None:
    result, client = run_review(
        repo, [wants_tool("read_file", '{"path": "calc.py"}'), answer(VALID_REVIEW)]
    )

    # The second request must contain the tool result, linked by its id.
    tool_messages = [m for m in client.requests[1]["messages"] if m["role"] == "tool"]
    assert len(tool_messages) == 1
    assert tool_messages[0]["tool_call_id"] == "call_1"
    assert "return a - b" in tool_messages[0]["content"]
    assert result.steps == 2


@pytest.mark.parametrize("use_tools", [True, False])
def test_syntax_preflight_corrects_model_misdiagnosis(repo: Path, use_tools: bool) -> None:
    (repo / "loop.py").write_text(
        "def review(message):\n    if not message.tool_calls:\n        \n"
    )
    diff = (
        "diff --git a/loop.py b/loop.py\n"
        "--- a/loop.py\n"
        "+++ b/loop.py\n"
        "@@ -1,3 +1,3 @@\n"
        " def review(message):\n"
        "     if not message.tool_calls:\n"
        "-        return 1\n"
        "+        \n"
    )
    wrong_reason = json.dumps(
        {
            "summary": "The loop may continue until it reaches its step limit.",
            "findings": [
                {
                    "file": "loop.py",
                    "line": 2,
                    "category": "bug",
                    "severity": "medium",
                    "message": "The loop may continue until it reaches its step limit.",
                    "confidence": 1.0,
                }
            ],
        }
    )
    client = FakeClient([answer(wrong_reason)])

    result = review(diff, repo, BACKEND, AgentConfig(use_tools=use_tools), client=client)

    [finding] = result.review.findings
    assert finding.file == "loop.py"
    assert finding.line == 3
    assert "IndentationError" in finding.message
    assert "indented block" in finding.message
    assert "step limit" not in result.review.summary
    assert "confirmed parser errors" in client.requests[0]["messages"][-1]["content"]


# ------------------------------------------------- verification and confidence


def review_with(finding: dict[str, Any]) -> str:
    """A model answer holding one finding, based on VALID_REVIEW's finding."""
    base = json.loads(VALID_REVIEW)["findings"][0]
    return json.dumps(
        {"summary": "One bug found.", "findings": [{**base, **finding}]}, ensure_ascii=False
    )


FAILING_CHECK = json.dumps(
    {"test_code": "from calc import add\n\ndef test_add():\n    assert add(1, 2) == 3\n"}
)
PASSING_CHECK = json.dumps(
    {"test_code": "from calc import add\n\ndef test_add():\n    assert add(3, 1) == 2\n"}
)


def test_unchecked_finding_confidence_is_capped(repo: Path) -> None:
    result, _ = run_review(repo, [answer(review_with({"confidence": 1.0}))])

    [finding] = result.review.findings
    assert finding.confidence == prompts.MAX_UNVERIFIED_CONFIDENCE
    assert finding.verified is False


def test_low_confidence_is_not_raised_by_the_cap(repo: Path) -> None:
    result, _ = run_review(repo, [answer(review_with({"confidence": 0.3}))])

    assert result.review.findings[0].confidence == 0.3


def test_failing_check_marks_finding_verified(repo: Path) -> None:
    result, _ = run_review(
        repo,
        [
            wants_tool("run_check", FAILING_CHECK),
            answer(review_with({"confidence": 1.0, "check_id": "check_1"})),
        ],
    )

    [finding] = result.review.findings
    assert finding.verified is True
    assert finding.confidence == 1.0
    assert finding.evidence is not None
    assert "assert add(1, 2) == 3" in finding.evidence.test_code


@pytest.mark.parametrize(
    "answers",
    [
        # The model names a check that never ran and claims it is verified.
        [answer(review_with({"confidence": 1.0, "check_id": "check_9", "verified": True}))],
        # The check ran but passed, so it does not prove the bug.
        [
            wants_tool("run_check", PASSING_CHECK),
            answer(review_with({"confidence": 1.0, "check_id": "check_1"})),
        ],
    ],
    ids=["unknown-check", "passing-check"],
)
def test_finding_without_failing_check_is_not_verified(repo: Path, answers: list[Any]) -> None:
    result, _ = run_review(repo, answers)

    [finding] = result.review.findings
    assert finding.verified is False
    assert finding.evidence is None
    assert finding.confidence == prompts.MAX_UNVERIFIED_CONFIDENCE


def test_system_prompt_describes_every_tool(repo: Path) -> None:
    _, client = run_review(repo, [answer(VALID_REVIEW)])

    system = client.requests[0]["messages"][0]["content"]
    for tool in client.requests[0]["tools"]:
        assert tool["function"]["name"] in system


def test_syntax_preflight_keeps_unrelated_findings_and_summary() -> None:
    # A risk next to the syntax error is still a real problem; only a bug
    # explanation of the same lines conflicts with the parser.
    model_review = Review(
        summary="Adds an admin password.",
        findings=[
            Finding(
                file="a.py",
                line=5,
                category="risk",
                severity="high",
                message="Hardcoded password",
                confidence=0.7,
            ),
        ],
    )
    issue = SyntaxIssue("a.py", 7, "Python syntax error (IndentationError): x")

    result = _apply_syntax_issues(model_review, [issue])

    assert [f.message for f in result.findings] == ["Hardcoded password", issue.message]
    assert result.summary == "Confirmed Python syntax error(s): a.py:7. Adds an admin password."


def test_clean_pr_with_no_findings_is_valid(repo: Path) -> None:
    result, _ = run_review(repo, [answer('{"summary": "Looks good.", "findings": []}')])

    assert result.review.findings == []


def test_finding_without_line_number_is_valid() -> None:
    # The prompt allows "line": null when the model cannot tell the line.
    # If models.py rejected null, real reviews would fail at random.
    review_json = VALID_REVIEW.replace('"line": 2', '"line": null')

    assert parse_review(review_json).findings[0].line is None


@pytest.mark.parametrize(
    "text",
    [
        VALID_REVIEW,
        f"```json\n{VALID_REVIEW}\n```",
        f"Here is my review:\n{VALID_REVIEW}\nHope this helps!",
    ],
    ids=["plain", "markdown-fence", "surrounding-text"],
)
def test_parse_review_extracts_json(text: str) -> None:
    # Models often wrap JSON in Markdown or add sentences, even when told not to.
    assert parse_review(text).findings[0].file == "calc.py"


# ------------------------------------------------------------- edge cases


def test_step_budget_forces_final_answer(repo: Path) -> None:
    # The model keeps asking for tools; after 3 steps the agent must stop it.
    endless = [wants_tool("read_file", '{"path": "calc.py"}') for _ in range(3)]
    result, client = run_review(repo, [*endless, answer(VALID_REVIEW)], max_steps=3)

    assert result.steps == 3
    assert len(client.requests) == 4  # 3 steps + 1 forced final answer
    assert client.requests[-1]["tool_choice"] == "none"


def test_invalid_json_is_corrected_once(repo: Path) -> None:
    invalid = VALID_REVIEW.replace('"bug"', '"typo"')  # not an allowed category
    result, client = run_review(repo, [answer(invalid), answer(VALID_REVIEW)])

    fix_request = client.requests[1]["messages"][-1]["content"]
    assert "not valid" in fix_request
    assert "category" in fix_request  # the exact validation error is passed on
    assert result.count(Category.BUG) == 1


def test_repeated_invalid_answers_raise_review_error(repo: Path) -> None:
    with pytest.raises(ReviewError, match="no valid review"):
        run_review(repo, [answer("not json"), answer("still not json")])


def test_broken_tool_arguments_are_reported_to_model(repo: Path) -> None:
    _, client = run_review(repo, [wants_tool("read_file", "{broken"), answer(VALID_REVIEW)])

    tool_message = client.requests[1]["messages"][-1]
    assert tool_message["role"] == "tool"
    assert tool_message["content"].startswith("Error: arguments are not valid JSON")


def test_model_cannot_read_env_file(repo: Path) -> None:
    _, client = run_review(
        repo, [wants_tool("read_file", '{"path": ".env"}'), answer(VALID_REVIEW)]
    )

    tool_message = client.requests[1]["messages"][-1]
    assert "not allowed" in tool_message["content"]
    assert "sk-SECRET" not in tool_message["content"]


def test_api_error_becomes_review_error(repo: Path) -> None:
    with pytest.raises(ReviewError, match="LLM API call failed"):
        run_review(repo, [FakeAPIError("503 model overloaded")])


def test_no_tools_mode_sends_no_tool_schemas(repo: Path) -> None:
    _, client = run_review(repo, [answer(VALID_REVIEW)], use_tools=False)

    assert "tools" not in client.requests[0]


# ----------------------------------------------------------------- traces


def test_trace_is_saved_without_api_key(repo: Path, tmp_path: Path) -> None:
    trace_dir = tmp_path / "traces"
    run_review(repo, [answer(VALID_REVIEW)], trace_dir=trace_dir)

    [trace_file] = trace_dir.iterdir()
    trace = json.loads(trace_file.read_text())
    assert trace["model"] == "fake-model"
    assert trace["requests"] == 1
    assert "sk-SECRET" not in trace_file.read_text()


def test_trace_is_saved_as_utf8(repo: Path, tmp_path: Path) -> None:
    # Windows' default encoding cannot write "→"; the trace must not depend on it.
    trace_dir = tmp_path / "traces"
    run_review(repo, [answer(review_with({"message": "a → b is wrong"}))], trace_dir=trace_dir)

    [trace_file] = trace_dir.iterdir()
    assert "a → b" in trace_file.read_text(encoding="utf-8")


def test_trace_is_saved_when_review_fails(repo: Path, tmp_path: Path) -> None:
    # Failed runs are the ones we most need to debug.
    trace_dir = tmp_path / "traces"
    with pytest.raises(ReviewError):
        run_review(repo, [answer("not json"), answer("not json")], trace_dir=trace_dir)

    assert len(list(trace_dir.iterdir())) == 1
