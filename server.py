from app import create_app


def main() -> None:
    """Entry point of the Docker image (see Dockerfile: EXPOSE 8080)."""
    create_app().run(host="127.0.0.1", port=8080)
