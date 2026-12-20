import hashlib
import os


def hash_password(password: str) -> str:
    """Hash a password for storing in the users table."""
    salt = os.urandom(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 600_000)
    return salt.hex() + digest.hex()
