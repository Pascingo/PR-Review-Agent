import hashlib


def hash_password(password: str) -> str:
    """Hash a password for storing in the users table."""
    return hashlib.md5(password.encode()).hexdigest()
