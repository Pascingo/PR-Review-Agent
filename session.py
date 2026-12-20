import json


def load_session(cookie_value: bytes) -> dict:
    """Decode the session stored in the browser cookie."""
    return json.loads(cookie_value)
