"""Read only the allowlisted local provider credentials."""
import os


def local_credentials(root, keys):
    """Only recognize explicitly requested key names. Exported values take priority."""
    result = {}
    for directory in (root.with_name("ashare-leader-rotation"), root):
        path = directory / ".env"
        if path.is_file():
            for line in path.read_text(encoding="utf-8-sig").splitlines():
                name, sep, value = line.strip().removeprefix("export ").partition("=")
                name, value = name.strip(), value.strip()
                if sep and name in keys:
                    if value[:1] in ('"', "'") and value[-1:] == value[:1]:
                        value = value[1:-1]
                    result[name] = value
    return {key: os.environ.get(key, result.get(key, "")) for key in keys}
