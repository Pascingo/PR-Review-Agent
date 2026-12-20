import pickle


def load_session(cookie_value: bytes) -> dict:
    """Decode the session stored in the browser cookie."""
    return pickle.loads(cookie_value)
