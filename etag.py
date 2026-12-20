import hashlib


def etag(content: bytes) -> str:
    """ETag header so browsers can reuse an unchanged file."""
    return hashlib.sha1(content).hexdigest()
