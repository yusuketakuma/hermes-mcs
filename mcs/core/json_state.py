"""Read a JSON state file that may be missing, unreadable or the wrong shape."""
import json


def read_dict(path):
    """The JSON object stored at ``path``, or ``{}`` when it is missing, unreadable, invalid or not an object."""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}
