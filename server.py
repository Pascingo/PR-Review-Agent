from app import create_app


def main() -> None:
    """Entry point of the Docker image (see Dockerfile: EXPOSE 8080).

    Inside the container, 127.0.0.1 is not reachable from the host, so the
    server listens on all of the container's interfaces.
    """
    create_app().run(host="0.0.0.0", port=8080)
