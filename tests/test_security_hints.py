"""Tests for the bandit security hints and for showing where the tools ran.

The bandit tests run the real scanner on small files, because what matters is
which hits reach the model: only hits on added lines, of medium or high
severity, never asserts.
"""

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from pr_reviewer.backend import agent, tools
from pr_reviewer.backend.agent import AgentConfig, _added_lines, review
from pr_reviewer.backend.llm_backend import LLMBackend
from pr_reviewer.backend.models import Review, ReviewResult
from pr_reviewer.backend.sandbox import DockerSandbox, SandboxError
from pr_reviewer.backend.tools import Toolbox
from pr_reviewer.github.comments import build_review

UNSAFE = "import subprocess\n\n\ndef run(cmd):\n    return subprocess.call(cmd, shell=True)\n"

# The PR adds line 5 (shell=True); lines 1-4 are unchanged.
DIFF = (
    "diff --git a/runner.py b/runner.py\n"
    "--- a/runner.py\n"
    "+++ b/runner.py\n"
    "@@ -1,5 +1,5 @@\n"
    " import subprocess\n"
    " \n"
    " \n"
    " def run(cmd):\n"
    "-    return subprocess.call(cmd)\n"
    "+    return subprocess.call(cmd, shell=True)\n"
)

BACKEND = LLMBackend(name="fake", base_url="http://fake", model_name="fake-model", api_key="k")
NO_FINDINGS = json.dumps({"summary": "Looks fine.", "findings": []})


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    (tmp_path / "runner.py").write_text(UNSAFE)
    return tmp_path


class FakeClient:
    """Answers every request with an empty review and records the prompts."""

    def __init__(self) -> None:
        self.prompts: list[str] = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def _create(self, **kwargs: Any) -> SimpleNamespace:
        self.prompts.append(kwargs["messages"][-1]["content"])
        message = SimpleNamespace(
            content=NO_FINDINGS,
            tool_calls=None,
            model_dump=lambda exclude_none=True: {"role": "assistant", "content": NO_FINDINGS},
        )
        return SimpleNamespace(choices=[SimpleNamespace(message=message)])


def run(repo: Path, diff: str = DIFF, **config: Any) -> tuple[ReviewResult, FakeClient]:
    client = FakeClient()
    return review(diff, repo, BACKEND, AgentConfig(**config), client=client), client


# --------------------------------------------------------------- added lines


def test_added_lines_counts_only_plus_lines() -> None:
    assert _added_lines(DIFF) == {"runner.py": {5}}


def test_added_lines_of_a_new_file_and_several_hunks() -> None:
    diff = (
        "--- /dev/null\n+++ b/new.py\n@@ -0,0 +1,2 @@\n+a = 1\n+b = 2\n"
        "--- a/old.py\n+++ b/old.py\n@@ -1,2 +1,2 @@\n x = 1\n-y = 2\n+y = 3\n"
        "@@ -10,1 +10,2 @@\n z = 1\n+w = 2\n"
    )
    assert _added_lines(diff) == {"new.py": {1, 2}, "old.py": {2, 11}}


# ----------------------------------------------------------- bandit results


def test_hint_on_an_added_line(repo: Path) -> None:
    [hint] = Toolbox(repo).security_hints(["runner.py"], {"runner.py": {5}})
    assert (hint.path, hint.line, hint.test_id, hint.severity) == ("runner.py", 5, "B602", "HIGH")
    assert "shell=True" in hint.message


def test_unchanged_lines_give_no_hints(repo: Path) -> None:
    assert Toolbox(repo).security_hints(["runner.py"], {"runner.py": {1}}) == []


def test_asserts_and_low_severity_give_no_hints(tmp_path: Path) -> None:
    # B101 (assert) and B404 (import subprocess) are low severity.
    (tmp_path / "test_x.py").write_text("import subprocess\n\n\ndef test_x():\n    assert 1\n")
    lines = {"test_x.py": {1, 2, 3, 4, 5}}
    assert Toolbox(tmp_path).security_hints(["test_x.py"], lines) == []


def test_blocked_and_missing_files_are_not_scanned(repo: Path) -> None:
    (repo / ".env").write_text("PASSWORD = 'x'\n")
    assert Toolbox(repo).security_hints([".env", "missing.py", "../x.py"], {}) == []


@pytest.mark.parametrize(
    ("exit_code", "output"),
    [(-1, "Error: command timed out"), (2, "bandit: error"), (0, "not json"), (0, "{ broken")],
)
def test_bandit_failure_gives_no_hints(
    repo: Path, monkeypatch: pytest.MonkeyPatch, exit_code: int, output: str
) -> None:
    monkeypatch.setattr(Toolbox, "_run", lambda self, args, timeout_s=0: (exit_code, output))
    assert Toolbox(repo).security_hints(["runner.py"], {"runner.py": {5}}) == []


REPORT = json.dumps(
    {
        "results": [
            {
                "filename": "./runner.py",
                "line_number": 5,
                "test_id": "B602",
                "issue_severity": "HIGH",
                "issue_text": "shell=True",
            }
        ]
    },
    indent=2,
)


@pytest.mark.parametrize(
    "output",
    [
        REPORT,
        "[main] WARNING something\n" + REPORT,  # warning before the report
        REPORT + "\n[tester] WARNING nosec encountered",  # stderr comes after stdout
    ],
)
def test_report_is_read_despite_warnings_and_leading_dot(
    repo: Path, monkeypatch: pytest.MonkeyPatch, output: str
) -> None:
    monkeypatch.setattr(Toolbox, "_run", lambda self, args, timeout_s=0: (0, output))
    [hint] = Toolbox(repo).security_hints(["runner.py"], {"runner.py": {5}})
    assert (hint.path, hint.line) == ("runner.py", 5)


# ------------------------------------------------------- hints in the review


def test_hints_go_into_the_prompt(repo: Path) -> None:
    result, client = run(repo)
    assert "runner.py:5: [B602, HIGH]" in client.prompts[0]
    assert "often false alarms" in client.prompts[0]
    assert result.security_hints == 1


def test_security_scan_can_be_switched_off(repo: Path) -> None:
    result, client = run(repo, security_scan=False)
    assert "Security scanner hints" not in client.prompts[0]
    assert result.security_hints == 0


def test_no_hints_leave_the_prompt_unchanged(tmp_path: Path) -> None:
    (tmp_path / "runner.py").write_text(UNSAFE.replace(", shell=True", ""))
    _, client = run(
        tmp_path, DIFF.replace("+    return subprocess.call(cmd, shell=True)", "+    x = 1")
    )
    assert "Security scanner hints" not in client.prompts[0]


# --------------------------------------------------- where the tools ran


def test_log_says_the_tools_run_on_the_host(repo: Path, capsys: pytest.CaptureFixture) -> None:
    result, _ = run(repo, diff="no python files")
    assert "Tool sandbox: off" in capsys.readouterr().err
    assert result.sandbox is None


def test_no_log_line_without_tools(repo: Path, capsys: pytest.CaptureFixture) -> None:
    run(repo, diff="no python files", use_tools=False)
    assert "Tool sandbox" not in capsys.readouterr().err


def test_log_and_result_name_the_sandbox(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    monkeypatch.setattr(agent, "sandbox_from_env", lambda: DockerSandbox("img:1"))
    result, _ = run(repo, diff="no python files")
    assert "Tool sandbox: docker (img:1)" in capsys.readouterr().err
    assert result.sandbox == "docker (img:1)"


def test_each_sandboxed_command_is_logged(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    monkeypatch.setattr(
        tools.subprocess,
        "run",
        lambda command, **kwargs: subprocess.CompletedProcess(command, 1, "1 failed", ""),
    )
    Toolbox(repo, sandbox=DockerSandbox()).run("run_tests", {})
    log = capsys.readouterr().err
    assert "sandbox: pytest -> exit 1 in" in log and "pr-review-check-" in log


@pytest.mark.parametrize(
    ("sandbox", "text"), [("docker (img)", "Tools ran: Docker sandbox"), (None, "on the host")]
)
def test_summary_says_where_the_tools_ran(sandbox: str | None, text: str) -> None:
    result = ReviewResult(
        review=Review(summary="ok", findings=[]),
        model="m",
        steps=1,
        duration_s=1.0,
        sandbox=sandbox,
    )
    assert text in build_review(result, "").summary


# ------------------------------------------------- bandit in a real container


def _sandbox_ready() -> bool:
    try:
        DockerSandbox().check_available()
    except SandboxError:
        return False
    return True


@pytest.mark.skipif(not _sandbox_ready(), reason="Docker or the sandbox image is missing")
def test_bandit_runs_in_the_sandbox(repo: Path) -> None:
    toolbox = Toolbox(repo, sandbox=DockerSandbox())
    [hint] = toolbox.security_hints(["runner.py"], {"runner.py": {5}})
    assert hint.test_id == "B602"
