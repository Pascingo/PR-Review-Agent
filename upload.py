def save(upload_dir, filename, data):
    path = upload_dir + "/" + filename
    open(path, "wb").write(data)
