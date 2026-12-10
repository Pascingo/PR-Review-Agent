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
import subprocess
import sys
import tarfile
import tempfile
import time
from dataclasses import replace
from pathlib import Path

import openai
from dotenv import load_dotenv

from pr_reviewer.backend.agent import AgentConfig, ReviewError, review
from pr_reviewer.backend.llm_backend import LLMBackend, backend_from_env
from pr_reviewer.backend.models import ReviewResult
from pr_reviewer.github.comments import ReviewDraft, build_review
from pr_reviewer.github.mcp_client import fetch_diff, post_review

#two new imports for sendind telegram messages
from pr_reviewer.github.mcp_client import fetch_diff, post_review
from scripts.telegram_notify import notify_review    # neu



# Minutes to wait before trying again when the LLM is overloaded.
RETRY_WAITS_MIN = (1, 2, 4)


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


def utf8_mode() -> bool:
    return bool(sys.flags.utf8_mode)


def show(draft: ReviewDraft) -> None:
    """Print exactly the texts that would be posted."""
    for comment in draft.comments:
        print(f"--- Comment on {comment.path}, line {comment.line} ---\n{comment.body}\n")
    print(f"--- Summary ---\n{draft.summary}\n")


def is_temporary(error: ReviewError) -> bool:
    """True if trying again later may help: busy (5xx), rate limit (429), no connection."""
    cause = error.__cause__
    if isinstance(cause, openai.APIStatusError):
        return cause.status_code == 429 or cause.status_code >= 500
    return isinstance(cause, openai.APIConnectionError)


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

    diff = asyncio.run(fetch_diff(args.owner, args.repo, args.pr))
    if not diff.strip():
        sys.exit(f"PR #{args.pr} has no changes to review.")

    config = AgentConfig(use_tools=not args.no_tools, trace_dir=args.trace_dir)
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        try:
            checkout_pr(args.pr, Path(tmp))
            result = review_with_waits(diff, Path(tmp), backend_from_env(), config)
        except subprocess.CalledProcessError as e:
            sys.exit(f"Could not get the PR's files: {e.stderr}")
        except ReviewError as e:
            sys.exit(f"Review failed: {error_details(e)}")

    draft = build_review(result, diff)
    show(draft)  # before posting, so the review is not lost if posting fails
    if not args.post:
        print("Nothing was posted. Add --post to post a review.")
        return
    asyncio.run(post_review(args.owner, args.repo, args.pr, draft))
    print(f"Review posted on PR #{args.pr}.")

    asyncio.run(post_review(args.owner, args.repo, args.pr, draft))
    print(f"Review posted on PR #{args.pr}.")
    notify_review(args.pr, result)                   # neu


if __name__ == "__main__":
    main()
