import subprocess


def disk_report() -> str:
    """Free disk space for the admin health page."""
    result = subprocess.run("df -h /", shell=True, capture_output=True, text=True, check=True)
    return result.stdout
