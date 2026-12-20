import hashlib


def cache_key(url: str) -> str:
    """File name for the cached copy of a downloaded page."""
    return hashlib.md5(url.encode()).hexdigest()
