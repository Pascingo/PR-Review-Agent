"""Review a GitHub pull request with the agent and print the result.

Nothing is posted to GitHub. Run from the repository root (needs Docker):
    python -X utf8 -m scripts.review_pr 8

Security: unless --no-tools is given, the agent may run the PR's tests and tests
written by the model. Only use it on PRs you trust.
"""

import argparse
import asyncio
import io
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

from dotenv import load_dotenv

from pr_reviewer.backend.agent import AgentConfig, ReviewError, review
from pr_reviewer.backend.llm_backend import backend_from_env
from pr_reviewer.github.mcp_client import fetch_diff


def checkout_pr(pr: int, target: Path) -> None:
    """Copy the PR's files into `target`.

    The copy holds only committed files, so a local .env is not part of it.
    """
    subprocess.run(
        ["git", "fetch", "--quiet", "origin", f"pull/{pr}/head"],
        check=True, capture_output=True, text=True,
    )
    archive = subprocess.run(
        ["git", "archive", "--format=tar", "FETCH_HEAD"], check=True, capture_output=True
    ).stdout
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        tar.extractall(target, filter="data")


def main() -> None:
    parser = argparse.ArgumentParser(description="Review a GitHub pull request.")
    parser.add_argument("pr", type=int, help="pull request number")
    parser.add_argument("--owner", default="HSLU-DLM03-DevOps-LLMs")
    parser.add_argument("--repo", default="DLM03-H26-Project-1")
    parser.add_argument("--no-tools", action="store_true", help="review without tools")
    parser.add_argument("--trace-dir", type=Path, default=Path("traces"))
    args = parser.parse_args()

    load_dotenv()
    # Saving the trace needs UTF-8; without it the review is lost on Windows.
    if not sys.flags.utf8_mode:
        sys.exit("Please run with: python -X utf8 -m scripts.review_pr <number>")

    diff = asyncio.run(fetch_diff(args.owner, args.repo, args.pr))
    if not diff.strip():
        sys.exit(f"PR #{args.pr} has no changes to review.")

    config = AgentConfig(use_tools=not args.no_tools, trace_dir=args.trace_dir)
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        try:
            checkout_pr(args.pr, Path(tmp))
            result = review(diff, Path(tmp), backend_from_env(), config)
        except subprocess.CalledProcessError as e:
            sys.exit(f"Could not get the PR's files: {e.stderr}")
        except ReviewError as e:
            sys.exit(f"Review failed: {e}")
    print(result.model_dump_json(indent=2))


if __name__ == "__main__":
    main()
