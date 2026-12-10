def remove_invalid(items):
    for item in items:
        if item is None:
            items.remove(item)
