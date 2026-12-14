"""Tests for the agent's tools (pr_reviewer/backend/tools.py).

Unlike test_agent.py, these tests run real commands (pytest in a temporary
repository), because what we want to know is how the tools behave on real
code: which tests count as evidence, what is cleaned up, what is hidden.
"""

from pathlib import Path

import pytest

from pr_reviewer.backend import tools
from pr_reviewer.backend.tools import CHECKS_DIR, CheckStatus, Toolbox

# A tiny repository with one planted bug: add() subtracts.
CALC = "def add(a, b):\n    return a - b\n\n\ndef double(x):\n    return x * 2\n"


@pytest.fixture
def toolbox(tmp_path: Path) -> Toolbox:
    (tmp_path / "calc.py").write_text(CALC)
    (tmp_path / ".env").write_text("GEMINI_API_KEY=sk-SECRET\n")
    return Toolbox(tmp_path)


# ------------------------------------------------------------- read_file


def test_read_file_adds_line_numbers(toolbox: Toolbox) -> None:
    assert "   2 |     return a - b" in toolbox.run("read_file", {"path": "calc.py"})


@pytest.mark.parametrize(
    ("path", "error"),
    [
        ("../../etc/passwd", "outside the repository"),
        ("sub/../../secret.txt", "outside the repository"),
        (".env", "not allowed"),
        ("missing.py", "does not exist"),
    ],
)
def test_read_file_refuses_unsafe_or_missing_paths(toolbox: Toolbox, path: str, error: str) -> None:
    assert error in toolbox.run("read_file", {"path": path})


def test_unknown_tool_and_bad_arguments_become_error_texts(toolbox: Toolbox) -> None:
    assert toolbox.run("delete_all", {}).startswith("Error: unknown tool")
    assert toolbox.run("read_file", {}).startswith("Error: invalid arguments")


# ------------------------------------------------------------- run_check


def check(toolbox: Toolbox, test_code: str) -> CheckStatus:
    """Run a verification test and return the recorded outcome."""
    report = toolbox.run("run_check", {"test_code": test_code})
    check_id = report.split(":", 1)[0]
    return toolbox.checks[check_id].status


def test_failing_test_demonstrates_bug(toolbox: Toolbox) -> None:
    code = "from calc import add\n\ndef test_add():\n    assert add(2, 2) == 4\n"

    assert check(toolbox, code) == CheckStatus.FAILED


def test_passing_test_refutes_suspicion(toolbox: Toolbox) -> None:
    code = "from calc import double\n\ndef test_double():\n    assert double(3) == 6\n"

    assert check(toolbox, code) == CheckStatus.PASSED


def test_exception_in_code_under_test_counts_as_failure(toolbox: Toolbox) -> None:
    # A crash in the code under test is a demonstrated bug, not a broken test.
    code = "from calc import double\n\ndef test_none():\n    assert double(None) is None\n"

    assert check(toolbox, code) == CheckStatus.FAILED


@pytest.mark.parametrize(
    "code",
    [
        "def test_typo():\n    assert ad(2, 2) == 4\n",  # NameError in the test
        "from calc import nope\n\ndef test_x():\n    assert nope()\n",  # import fails
        "def test_x(:\n    pass\n",  # syntax error
        "x = 1\n",  # no test function at all
        "def test_x(missing_fixture):\n    assert True\n",  # setup error
    ],
    ids=["name-error", "import-error", "syntax-error", "no-tests", "unknown-fixture"],
)
def test_broken_test_is_not_evidence(toolbox: Toolbox, code: str) -> None:
    assert check(toolbox, code) == CheckStatus.BROKEN


def test_checks_get_increasing_ids_and_keep_evidence(toolbox: Toolbox) -> None:
    code = "from calc import add\n\ndef test_add():\n    assert add(2, 2) == 4\n"
    first = toolbox.run("run_check", {"test_code": code})
    second = toolbox.run("run_check", {"test_code": code})

    assert first.startswith("check_1: FAILED")
    assert second.startswith("check_2: FAILED")
    assert toolbox.checks["check_1"].test_code == code
    assert "assert 0 == 4" in toolbox.checks["check_1"].output  # add(2, 2) returns 2 - 2


def test_repository_is_left_unchanged(toolbox: Toolbox) -> None:
    before = sorted(p.name for p in toolbox.repo.iterdir())
    check(toolbox, "from calc import add\n\ndef test_add():\n    assert add(1, 1) == 2\n")

    assert not (toolbox.repo / CHECKS_DIR).exists()
    assert sorted(p.name for p in toolbox.repo.iterdir()) == before  # no __pycache__ either


def test_secrets_are_hidden_from_test_code(
    toolbox: Toolbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "sk-SECRET")
    code = "import os\n\ndef test_env():\n    assert os.environ.get('GEMINI_API_KEY') is None\n"

    assert check(toolbox, code) == CheckStatus.PASSED


def test_endless_test_is_stopped(toolbox: Toolbox, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tools, "CHECK_TIMEOUT_S", 1)
    code = "def test_forever():\n    while True:\n        pass\n"

    assert check(toolbox, code) == CheckStatus.BROKEN


def test_empty_and_oversized_test_code_are_refused(toolbox: Toolbox) -> None:
    assert toolbox.run("run_check", {"test_code": "  "}).startswith("Error: test_code is empty")
    huge = "x = 1\n" * 2_000
    assert "too long" in toolbox.run("run_check", {"test_code": huge})
    assert toolbox.checks == {}  # refused tests are not recorded


# ----------------------------------------------------------- find_usages


def test_find_usages_lists_callers_in_other_files(toolbox: Toolbox, tmp_path: Path) -> None:
    (tmp_path / "report.py").write_text("from calc import add\n\n\ntotal = add(1, 2)\n")

    result = toolbox.run("find_usages", {"name": "add"})

    assert result.splitlines() == [
        "calc.py:1: def add(a, b):",
        "report.py:1: from calc import add",
        "report.py:4: total = add(1, 2)",
    ]


def test_find_usages_matches_whole_names_only(toolbox: Toolbox, tmp_path: Path) -> None:
    (tmp_path / "other.py").write_text("adder = 1\nmadd = 2\n")

    assert "other.py" not in toolbox.run("find_usages", {"name": "add"})


def test_find_usages_skips_hidden_folders_and_blocked_files(
    toolbox: Toolbox, tmp_path: Path
) -> None:
    (tmp_path / ".venv").mkdir()
    (tmp_path / ".venv" / "lib.py").write_text("add = None\n")
    (tmp_path / "__pycache__").mkdir()
    (tmp_path / "__pycache__" / "calc.py").write_text("add\n")

    result = toolbox.run("find_usages", {"name": "add"})

    assert ".venv" not in result and "__pycache__" not in result
    assert "sk-SECRET" not in toolbox.run("find_usages", {"name": "GEMINI_API_KEY"})


@pytest.mark.parametrize("name", ["", "add(", "a b", "../calc", ".*"])
def test_find_usages_rejects_anything_but_a_name(toolbox: Toolbox, name: str) -> None:
    assert "is not a Python name" in toolbox.run("find_usages", {"name": name})


def test_find_usages_reports_no_match_and_caps_long_results(
    toolbox: Toolbox, tmp_path: Path
) -> None:
    assert "No usages" in toolbox.run("find_usages", {"name": "missing_name"})

    (tmp_path / "many.py").write_text("counter = 1\n" * (tools.MAX_USAGES + 5))
    result = toolbox.run("find_usages", {"name": "counter"})
    assert "... [5 more matches not shown]" in result
