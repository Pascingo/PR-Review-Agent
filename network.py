import subprocess


def ping(host):
    """Ping a host given by the user and return whether it answered."""
    result = subprocess.run(["ping", "-c", "1", host], check=False)
    return result.returncode == 0
