import shutil


def disk_report() -> str:
    """Free disk space for the admin health page."""
    usage = shutil.disk_usage("/")
    return f"{usage.free // 2**30} GB free"
