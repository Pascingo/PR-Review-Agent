def etag(content: bytes) -> str:
    """ETag header so browsers can reuse an unchanged file."""
    return str(len(content))
