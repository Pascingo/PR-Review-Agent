"""Run the agent's commands in a Docker container instead of on the host.

Why a sandbox
-------------
`run_tests` executes code from the pull request and `run_check` executes a
test the model wrote, which a malicious PR can influence. Without a sandbox,
that code runs with the same rights as the reviewer: it can read files outside
the repository, open network connections or fill the disk. The minimal
environment in tools.py keeps our API keys away from it, but nothing else.

What the container allows
-------------------------
- no network (`--network none`): code cannot send anything anywhere
- the repository is mounted read-only; the rest of the file system is
  read-only too, except a small /tmp
- no Linux capabilities, no privilege escalation, a non-root user
- limits for memory, CPU and the number of processes, so a fork bomb or an
  endless allocation stops the container, not the machine
- only the variables set here, so no secret from the host gets in, and
  files like .env in the repository appear empty

The sandbox is switched on with the environment variable TOOL_SANDBOX=docker.
The image is built from sandbox/Dockerfile (see the README). Without the
variable, commands run directly on the host, as before.
"""

import os
import subprocess
import uuid
from dataclasses import dataclass
from pathlib import Path

# Environment variable that switches the sandbox on, and the image it uses.
SANDBOX_VAR = "TOOL_SANDBOX"
IMAGE_VAR = "TOOL_SANDBOX_IMAGE"
DEFAULT_IMAGE = "pr-review-sandbox:latest"

# Where the repository appears inside the container.
CONTAINER_REPO = "/repo"

# Limits per command. pytest on a small project needs far less; the limits
# only stop runaway code.
MEMORY_LIMIT = "1g"
CPU_LIMIT = "1"
PIDS_LIMIT = "128"
TMP_SIZE = "64m"

# Variables the docker client itself may need to reach the daemon. They stay
# with the client; the container only gets what `command()` sets with -e.
DOCKER_CLIENT_VARS = ("DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CONFIG", "DOCKER_CERT_PATH")


class SandboxError(Exception):
    """The sandbox was requested but cannot be used."""


@dataclass(frozen=True)
class DockerSandbox:
    """Builds and runs `docker run` commands for one image."""

    image: str = DEFAULT_IMAGE

    def command(
        self, python_args: list[str], repo: Path, name: str, hidden: tuple[str, ...] = ()
    ) -> list[str]:
        """The full `docker run` command for `python <python_args>` in `repo`.

        `hidden` are files in the repository (e.g. '.env') that the container
        sees as empty: /dev/null is mounted over them.
        """
        masks = [
            arg for path in hidden for arg in ("--volume", f"/dev/null:{CONTAINER_REPO}/{path}:ro")
        ]
        return [
            "docker",
            "run",
            "--rm",
            "--name",
            name,
            "--network",
            "none",
            "--read-only",
            "--tmpfs",
            f"/tmp:rw,size={TMP_SIZE}",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--pids-limit",
            PIDS_LIMIT,
            "--memory",
            MEMORY_LIMIT,
            "--cpus",
            CPU_LIMIT,
            "--env",
            "HOME=/tmp",
            "--env",
            "PYTHONDONTWRITEBYTECODE=1",
            "--volume",
            f"{repo}:{CONTAINER_REPO}:ro",
            *masks,
            "--workdir",
            CONTAINER_REPO,
            self.image,
            "python",
            *python_args,
        ]

    @staticmethod
    def new_name() -> str:
        """A unique container name, so a timed-out container can be removed."""
        return f"pr-review-check-{uuid.uuid4().hex[:12]}"

    @staticmethod
    def remove(name: str) -> None:
        """Stop and remove a container (after a timeout). Never raises."""
        try:
            subprocess.run(
                ["docker", "rm", "--force", name],
                env=client_env(),
                capture_output=True,
                timeout=30,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            pass

    def check_available(self) -> None:
        """Raise SandboxError if docker or the image is missing."""
        try:
            result = subprocess.run(
                ["docker", "image", "inspect", self.image],
                env=client_env(),
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as e:
            raise SandboxError(f"docker is not available: {e}") from e
        if result.returncode != 0:
            raise SandboxError(
                f"sandbox image {self.image!r} not found (is Docker running? "
                f"build it with: docker build -t {self.image} sandbox): "
                f"{result.stderr.strip()}"
            )


def client_env() -> dict[str, str]:
    """Environment for the docker client: PATH, HOME and docker's own settings."""
    names = ("PATH", "HOME", *DOCKER_CLIENT_VARS)
    return {name: os.environ[name] for name in names if name in os.environ}


def sandbox_from_env() -> DockerSandbox | None:
    """The sandbox configured by TOOL_SANDBOX, checked once before a review.

    Raises SandboxError if the sandbox is requested but cannot be used, so a
    review never falls back to running untrusted code on the host.
    """
    mode = os.environ.get(SANDBOX_VAR, "").strip().lower()
    if mode in ("", "none", "off"):
        return None
    if mode != "docker":
        raise SandboxError(f"{SANDBOX_VAR} must be 'docker' or 'none', not {mode!r}")
    sandbox = DockerSandbox(os.environ.get(IMAGE_VAR) or DEFAULT_IMAGE)
    sandbox.check_available()
    return sandbox
