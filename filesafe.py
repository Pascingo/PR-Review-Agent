import os

def read_if_exists(path):
    if os.path.exists(path):
        return open(path).read()
