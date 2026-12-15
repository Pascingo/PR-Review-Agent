import os

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from pr_reviewer.github.comments import ReviewDraft


def _server(read_only: bool = True) -> StdioServerParameters:
    """Describe how to start GitHub's MCP server.

    Built on each call, so a token loaded from .env after the import is seen.
    Read-only mode removes every tool that could change something on GitHub.
    """
    return StdioServerParameters(
        command="docker",
        args=[
            "run",
            "-i",
            "--rm",
            "-e",
            "GITHUB_PERSONAL_ACCESS_TOKEN",
            "-e",
            "GITHUB_TOOLSETS=pull_requests",
            "-e",
            f"GITHUB_READ_ONLY={int(read_only)}",
            "ghcr.io/github/github-mcp-server",
        ],
        env=dict(os.environ),
    )


async def fetch_diff(owner: str, repo: str, pr: int) -> str:
    async with stdio_client(_server()) as (read, write), ClientSession(read, write) as session:
        await session.initialize()
        return await _call(
            session,
            "pull_request_read",
            {"method": "get_diff", "owner": owner, "repo": repo, "pullNumber": pr},
        )


async def post_review(owner: str, repo: str, pr: int, draft: ReviewDraft) -> None:
    """Post the review. Only our code calls this; the LLM has no GitHub tools."""
    server = _server(read_only=False)
    async with stdio_client(server) as (read, write), ClientSession(read, write) as session:
        await session.initialize()
        await submit_review(session, owner, repo, pr, draft)


async def submit_review(
    session: ClientSession, owner: str, repo: str, pr: int, draft: ReviewDraft
) -> None:
    """Create a pending review, add the inline comments, submit as COMMENT.

    A pending review is invisible to others, so a failure halfway never shows a
    half-finished review. COMMENT neither approves nor blocks the PR.
    """
    target = {"owner": owner, "repo": repo, "pullNumber": pr}
    # Outside the try: if this fails, a pending review that already exists is
    # not ours and must not be deleted.
    await _call(session, "pull_request_review_write", {"method": "create", **target})
    try:
        for comment in draft.comments:
            await _call(
                session,
                "add_comment_to_pending_review",
                {
                    **target,
                    "path": comment.path,
                    "line": comment.line,
                    "side": "RIGHT",
                    "subjectType": "LINE",
                    "body": comment.body,
                },
            )
        await _call(
            session,
            "pull_request_review_write",
            {"method": "submit_pending", "event": "COMMENT", "body": draft.summary, **target},
        )
    except Exception as error:
        try:
            await _call(
                session, "pull_request_review_write", {"method": "delete_pending", **target}
            )
        except Exception as cleanup_error:  # noqa: BLE001 - keep the original error
            error.add_note(f"Could not delete the pending review: {cleanup_error}")
        raise


async def _call(session: ClientSession, tool: str, arguments: dict) -> str:
    """Call one GitHub tool and return its text, or raise if it failed."""
    result = await session.call_tool(tool, arguments)
    text = result.content[0].text if result.content else ""
    if getattr(result, "is_error", getattr(result, "isError", False)):
        raise RuntimeError(f"{tool} failed: {text}")
    # Without a token the server answers every call with login instructions
    # ("Visit https://github.com/login/device ...") instead of an error, so
    # nothing would be posted while the script reports success.
    if "github.com/login/device" in text:
        raise RuntimeError(
            f"{tool} failed: GitHub asked for a login instead of using a token. "
            "Is GITHUB_PERSONAL_ACCESS_TOKEN set?"
        )
    return text
