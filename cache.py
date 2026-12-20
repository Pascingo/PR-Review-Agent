def cache_key(url: str) -> str:
    """File name for the cached copy of a downloaded page."""
    return url.replace("/", "_")
