# Image for the agent's tools (run_linter, run_tests, run_check).
# See pr_reviewer/backend/sandbox.py for how containers are started.
#
#   docker build -t pr-review-sandbox sandbox
#
# The container runs without network, so everything the reviewed code needs
# must be installed here. This list covers this project; a repository with
# other dependencies gets ImportErrors, which run_check reports as BROKEN
# (no evidence), never as a demonstrated bug.
FROM python:3.12-slim

RUN pip install --no-cache-dir \
        pytest==9.2.0 \
        ruff==0.17.6 \
        bandit==1.9.4 \
        pydantic==2.14.4 \
        openai==3.57.0 \
        requests==2.34.2 \
        python-dotenv==1.2.4 \
        mcp==2.3.0 \
    && useradd --create-home --uid 10001 sandbox

# Never run reviewed code as root.
USER sandbox
WORKDIR /repo
