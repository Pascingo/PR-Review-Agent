"""Review a GitHub pull request with the agent and show the review.

Nothing is posted unless --post is given. Run from the repository root (needs Docker):
    python -X utf8 -m scripts.review_pr 8          # only show the review
    python -X utf8 -m scripts.review_pr 8 --post   # show it, then post it

Every run asks the model again, so --post may post a different text than an
earlier run without --post showed.

Security: unless --no-tools is given, the agent may run the PR's tests and tests
written by the model. Only use it on PRs you trust.
"""

import argparse
import asyncio
import io
import os
import subprocess
import sys
import tarfile
import tempfile
import time
import traceback
from dataclasses import replace
from pathlib import Path
from typing import NoReturn

from dotenv import load_dotenv

from pr_reviewer.backend.agent import AgentConfig, ReviewError, is_temporary, review
from pr_reviewer.backend.llm_backend import LLMBackend, backend_from_env
from pr_reviewer.backend.models import ReviewResult
from pr_reviewer.github.comments import ReviewDraft, build_review
from pr_reviewer.github.mcp_client import fetch_diff, post_review
from scripts.telegram_notify import notify_failure, notify_review

# Minutes to wait before trying again when the LLM is overloaded.
RETRY_WAITS_MIN = (1, 2, 4)


def checkout_pr(pr: int, target: Path) -> None:
    """Copy the PR's files into `target`.

    The copy holds only committed files, so a local .env is not part of it.
    """
    subprocess.run(
        ["git", "fetch", "--quiet", "origin", f"pull/{pr}/head"],
        check=True,
        capture_output=True,
        text=True,
    )
    archive = subprocess.run(
        ["git", "archive", "--format=tar", "FETCH_HEAD"], check=True, capture_output=True
    ).stdout
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        tar.extractall(target, filter="data")


def utf8_mode() -> bool:
    return bool(sys.flags.utf8_mode)


def show(draft: ReviewDraft) -> None:
    """Print exactly the texts that would be posted."""
    for comment in draft.comments:
        print(f"--- Comment on {comment.path}, line {comment.line} ---\n{comment.body}\n")
    print(f"--- Summary ---\n{draft.summary}\n")


def error_details(error: ReviewError) -> str:
    """The error plus the provider's own message.

    Gemini sends its errors inside a list, which the openai package leaves out
    of the error text.
    """
    body = getattr(error.__cause__, "body", None)
    if isinstance(body, list) and body:
        body = body[0]
    if isinstance(body, dict):
        body = body.get("error", body)
    if isinstance(body, dict):
        body = body.get("message")
    text = str(error)
    if isinstance(body, str) and body and body not in text:
        text += f" - {body[:1000]}"
    return text


def review_with_waits(
    diff: str, repo: Path, backend: LLMBackend, config: AgentConfig
) -> ReviewResult:
    """Run the review; wait and start over if the LLM is temporarily unavailable.

    Only the review is repeated, never the posting.
    """
    # Fewer quick retries inside the client, as they count towards the rate limit.
    backend = replace(backend, max_retries=1)
    for minutes in RETRY_WAITS_MIN:
        try:
            return review(diff, repo, backend, config)
        except ReviewError as e:
            if not is_temporary(e):
                raise
            print(f"{error_details(e)}\nTrying again in {minutes} min.", flush=True)
        time.sleep(minutes * 60)
    return review(diff, repo, backend, config)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Review a GitHub pull request.")
    parser.add_argument("pr", type=int, help="pull request number")
    parser.add_argument("--owner", default="HSLU-DLM03-DevOps-LLMs")
    parser.add_argument("--repo", default="DLM03-H26-Project-1")
    parser.add_argument("--no-tools", action="store_true", help="review without tools")
    parser.add_argument("--post", action="store_true", help="post the review on GitHub")
    parser.add_argument("--trace-dir", type=Path, default=Path("traces"))
    args = parser.parse_args(argv)

    load_dotenv()
    # Saving the trace needs UTF-8; without it the review is lost on Windows.
    if not utf8_mode():
        sys.exit("Please run with: python -X utf8 -m scripts.review_pr <number>")

    try:
        diff = asyncio.run(fetch_diff(args.owner, args.repo, args.pr))
    except Exception as e:  # noqa: BLE001 - any failure must be reported, see fail()
        fail(args, "could not fetch the diff", e)
    if not diff.strip():
        sys.exit(f"PR #{args.pr} has no changes to review.")

    config = AgentConfig(use_tools=not args.no_tools, trace_dir=args.trace_dir)
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        try:
            checkout_pr(args.pr, Path(tmp))
            result = review_with_waits(diff, Path(tmp), backend_from_env(), config)
        except subprocess.CalledProcessError as e:
            fail(args, "could not get the PR's files", e.stderr)
        except ReviewError as e:
            fail(args, "review failed", error_details(e))

    draft = build_review(result, diff)
    show(draft)  # before posting, so the review is not lost if posting fails
    if not args.post:
        print("Nothing was posted. Add --post to post a review.")
        return
    try:
        asyncio.run(post_review(args.owner, args.repo, args.pr, draft))
    except Exception as e:  # noqa: BLE001 - any failure must be reported, see fail()
        fail(args, "posting on GitHub failed", e)
    print(f"Review posted on PR #{args.pr}.")
    notify_review(args.pr, result, f"https://github.com/{args.owner}/{args.repo}/pull/{args.pr}")


def fail(args: argparse.Namespace, reason: str, error: BaseException | str) -> NoReturn:
    """Stop with an error that is visible outside the log.

    The workflow step has continue-on-error, so the check stays green even
    when no review was posted. An error annotation shows on the run's page,
    and with --post the team also gets a Telegram message.
    """
    if isinstance(error, BaseException):
        traceback.print_exception(error)  # full details stay in the log
        error = describe(error)
    message = f"{reason[0].upper()}{reason[1:]}: {error}"
    if os.environ.get("GITHUB_ACTIONS") == "true":
        print(f"::error title=AI review not posted::{annotation_text(message)}", flush=True)
    if args.post:
        notify_failure(args.pr, reason)
    sys.exit(message)


def describe(error: BaseException) -> str:
    """The innermost error's text and notes.

    The MCP client wraps errors in exception groups whose own text is only
    "unhandled errors in a TaskGroup".
    """
    while isinstance(error, BaseExceptionGroup) and error.exceptions:
        error = error.exceptions[0]
    return " ".join([str(error) or type(error).__name__, *getattr(error, "__notes__", [])])


def annotation_text(message: str) -> str:
    """Escape a message for a GitHub Actions workflow command (one line, max. 1000 chars)."""
    message = message[:1000]
    return message.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


if __name__ == "__main__":
    main()
