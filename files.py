def read(path):
    try:
        open(path).read()
    except Exception:
        return ""
