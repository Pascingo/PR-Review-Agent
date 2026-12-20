"""Tests for the Docker sandbox (pr_reviewer/backend/sandbox.py).

Two kinds of tests:
- without Docker: the `docker run` command has every restriction, the tools
  use it, and a missing sandbox stops the review instead of running on the host
- with Docker (skipped if Docker or the image is missing): the restrictions
  really hold inside a container. Build the image first:
  docker build -t pr-review-sandbox sandbox
"""

import subprocess
from pathlib import Path

import pytest

from pr_reviewer.backend import agent, sandbox, tools
from pr_reviewer.backend.agent import ReviewError
from pr_reviewer.backend.sandbox import DEFAULT_IMAGE, DockerSandbox, SandboxError
from pr_reviewer.backend.tools import CheckStatus, Toolbox

CALC = "def add(a, b):\n    return a - b\n"


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "calc.py").write_text(CALC)
    (repo / ".env").write_text("GEMINI_API_KEY=sk-SECRET\n")
    return repo


# ------------------------------------------------------ the docker command


def test_command_has_every_restriction(repo: Path) -> None:
    command = DockerSandbox().command(["-m", "pytest"], repo, "c1", hidden=(".env",))
    joined = " ".join(command)
    for flag in (
        "--rm",
        "--network none",
        "--read-only",
        "--cap-drop ALL",
        "--security-opt no-new-privileges",
        "--pids-limit",
        "--memory",
        "--cpus",
        f"{repo}:/repo:ro",
        "/dev/null:/repo/.env:ro",
    ):
        assert flag in joined
    assert command[-4:] == [DEFAULT_IMAGE, "python", "-m", "pytest"]


def test_container_gets_no_host_variables(repo: Path) -> None:
    command = DockerSandbox().command(["-m", "pytest"], repo, "c1")
    values = [command[i + 1] for i, arg in enumerate(command) if arg == "--env"]
    assert values == ["HOME=/tmp", "PYTHONDONTWRITEBYTECODE=1"]


def test_docker_client_gets_no_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "sk-SECRET")
    monkeypatch.setenv("GITHUB_PERSONAL_ACCESS_TOKEN", "ghp-SECRET")
    assert "sk-SECRET" not in sandbox.client_env().values()
    assert "ghp-SECRET" not in sandbox.client_env().values()


# ------------------------------------------------- the tools use the sandbox


class FakeRun:
    """Records subprocess.run calls instead of starting Docker."""

    def __init__(self, timeout: bool = False) -> None:
        self.commands: list[list[str]] = []
        self.timeout = timeout

    def __call__(self, command: list[str], **kwargs: object) -> subprocess.CompletedProcess:
        self.commands.append(command)
        if self.timeout and command[:2] == ["docker", "run"]:
            raise subprocess.TimeoutExpired(command, 1)
        return subprocess.CompletedProcess(command, 0, "1 passed", "")


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("run_tests", {}),
        ("run_linter", {"path": "calc.py"}),
        ("run_check", {"test_code": "def test_x():\n    assert True\n"}),
    ],
)
def test_commands_run_in_the_container(
    repo: Path, monkeypatch: pytest.MonkeyPatch, tool: str, arguments: dict
) -> None:
    fake = FakeRun()
    monkeypatch.setattr(tools.subprocess, "run", fake)
    Toolbox(repo, sandbox=DockerSandbox()).run(tool, arguments)
    command = fake.commands[0]
    assert command[:2] == ["docker", "run"]
    # Paths are relative, so they mean the same inside the container.
    assert not any(str(repo) in arg for arg in command if not arg.startswith(str(repo) + ":"))


def test_timeout_removes_the_container(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeRun(timeout=True)
    monkeypatch.setattr(tools.subprocess, "run", fake)
    monkeypatch.setattr(sandbox.subprocess, "run", fake)
    result = Toolbox(repo, sandbox=DockerSandbox()).run("run_tests", {})
    assert "timed out" in result
    name = fake.commands[0][fake.commands[0].index("--name") + 1]
    assert fake.commands[1] == ["docker", "rm", "--force", name]


# --------------------------------------------- configuration and failures


def test_no_sandbox_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(sandbox.SANDBOX_VAR, raising=False)
    assert sandbox.sandbox_from_env() is None


def test_unknown_sandbox_value_is_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(sandbox.SANDBOX_VAR, "podman")
    with pytest.raises(SandboxError, match="must be 'docker'"):
        sandbox.sandbox_from_env()


def test_missing_image_stops_the_review(monkeypatch: pytest.MonkeyPatch) -> None:
    """Never fall back to running PR code on the host."""
    monkeypatch.setenv(sandbox.SANDBOX_VAR, "docker")
    monkeypatch.setattr(
        sandbox.subprocess,
        "run",
        lambda command, **kwargs: subprocess.CompletedProcess(command, 1, "", "No such image"),
    )
    with pytest.raises(ReviewError, match="sandbox unavailable"):
        agent._sandbox(use_tools=True)


def test_review_without_tools_needs_no_sandbox(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(sandbox.SANDBOX_VAR, "docker")
    monkeypatch.setattr(sandbox, "sandbox_from_env", lambda: pytest.fail("checked"))
    assert agent._sandbox(use_tools=False) is None


# ------------------------------------------------ inside a real container


def _sandbox_ready() -> bool:
    try:
        DockerSandbox().check_available()
    except SandboxError:
        return False
    return True


docker = pytest.mark.skipif(not _sandbox_ready(), reason="Docker or the sandbox image is missing")


def _check(repo: Path, code: str) -> tools.Check:
    toolbox = Toolbox(repo, sandbox=DockerSandbox())
    toolbox.run("run_check", {"test_code": code})
    return toolbox.checks["check_1"]


@docker
def test_container_finds_the_bug(repo: Path) -> None:
    code = "from calc import add\n\ndef test_add():\n    assert add(2, 3) == 5\n"
    assert _check(repo, code).status is CheckStatus.FAILED


@docker
def test_container_has_no_network(repo: Path) -> None:
    code = (
        "import socket\n\n"
        "def test_net():\n"
        "    socket.create_connection(('1.1.1.1', 53), timeout=3)\n"
    )
    check = _check(repo, code)
    assert check.status is not CheckStatus.PASSED
    assert "unreachable" in check.output.lower() or "OSError" in check.output


@docker
def test_container_cannot_change_the_repository(repo: Path) -> None:
    code = "def test_write():\n    open('calc.py', 'w').write('x = 1')\n"
    assert _check(repo, code).status is not CheckStatus.PASSED
    assert (repo / "calc.py").read_text() == CALC


@docker
def test_container_cannot_see_outside_the_repository(repo: Path) -> None:
    (repo.parent / "secret.txt").write_text("sk-OUTSIDE")
    code = "def test_read():\n    assert open('../secret.txt').read() == 'sk-OUTSIDE'\n"
    assert _check(repo, code).status is not CheckStatus.PASSED


@docker
def test_container_sees_env_file_as_empty(repo: Path) -> None:
    code = "def test_env():\n    assert open('.env').read() == ''\n"
    assert _check(repo, code).status is CheckStatus.PASSED


@docker
def test_container_gets_no_secrets(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "sk-SECRET")
    code = "import os\n\ndef test_env():\n    assert 'GEMINI_API_KEY' not in os.environ\n"
    assert _check(repo, code).status is CheckStatus.PASSED


@docker
def test_container_runs_as_non_root(repo: Path) -> None:
    code = "import os\n\ndef test_user():\n    assert os.getuid() != 0\n"
    assert _check(repo, code).status is CheckStatus.PASSED


@docker
def test_linter_and_tests_run_in_the_container(repo: Path) -> None:
    toolbox = Toolbox(repo, sandbox=DockerSandbox())
    assert "All checks passed" in toolbox.run("run_linter", {"path": "calc.py"})
    (repo / "test_calc.py").write_text("import calc\n\n\ndef test_import():\n    assert calc.add\n")
    assert "exit code 0" in toolbox.run("run_tests", {})
