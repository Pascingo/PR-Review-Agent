import yaml


def parse_uploaded_config(text: str) -> dict:
    """Parse a configuration file uploaded by a user."""
    return yaml.load(text, Loader=yaml.Loader)
